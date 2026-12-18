"""Read-only AssetIT client with the process-wide rate limiter.

Hard rules (CLAUDE.md):
- Read-only: this module issues GET requests plus the one POST to ``authenticate``. Nothing else.
- 1 request per 4 seconds per API key: every request, including ``authenticate``, passes through
  ``RateLimiter.slot()``. Requests never overlap.

Schemas follow the Swagger documentation read on 2026-12-18; real responses may differ, so the
parsers ignore unknown fields and accept ``null`` anywhere.
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.clock import Clock
from app.logging_setup import log_event

log = logging.getLogger(__name__)

API_MIN_INTERVAL_SECONDS = 4.0
_AUTH_PATH = "/ast-forge/v1/apikeys/authenticate"


class AssetITError(Exception):
    """Request failed. Carries the status code only, never the response body."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class AssetITAuthError(AssetITError):
    pass


class AssetITRateLimitError(AssetITError):
    pass


class RateLimiter:
    """One request at a time, at least ``interval`` seconds after the previous one finished.

    This is a token bucket with capacity 1. The gap is measured from the *end* of the previous
    request, so network jitter cannot push two requests closer than the limit on the server side.

    With ``lock_path`` the budget is shared between processes on the same host (the server and
    ``python -m app.sync`` use the same API key): an exclusive file lock is held for the duration
    of the request and the completion time is stored in the file.
    """

    def __init__(self, interval: float, clock: Clock, lock_path: Path | None = None) -> None:
        if interval < API_MIN_INTERVAL_SECONDS:
            raise ValueError(f"interval must be at least {API_MIN_INTERVAL_SECONDS} seconds")
        self._interval = interval
        self._clock = clock
        self._lock_path = lock_path
        self._lock = asyncio.Lock()
        self._last_done: float | None = None  # monotonic

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        async with self._lock:
            fd = await self._lock_file()
            try:
                wait = self._local_wait()
                if fd is not None:
                    wait = max(wait, self._shared_wait(fd))
                if wait > 0:
                    await self._clock.sleep(wait)
                try:
                    yield
                finally:
                    self._last_done = self._clock.monotonic()
                    if fd is not None:
                        self._store_shared(fd)
            finally:
                if fd is not None:
                    os.close(fd)  # closing releases the flock

    def _local_wait(self) -> float:
        if self._last_done is None:
            return 0.0
        return max(0.0, self._last_done + self._interval - self._clock.monotonic())

    async def _lock_file(self) -> int | None:
        if self._lock_path is None:
            return None
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_EX)
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _shared_wait(self, fd: int) -> float:
        try:
            last_done = float(os.pread(fd, 64, 0).decode("ascii").strip())
        except ValueError:
            return 0.0
        wait = last_done + self._interval - self._clock.now().timestamp()
        # A wall clock that jumped must not stall us for longer than one interval.
        return min(max(0.0, wait), self._interval)

    def _store_shared(self, fd: int) -> None:
        os.ftruncate(fd, 0)
        os.pwrite(fd, f"{self._clock.now().timestamp():.3f}".encode("ascii"), 0)


class _Tolerant(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


def _to_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value)
    return None


def _to_text(value: Any) -> str | None:
    if value is None or isinstance(value, (dict, list, bool)):
        return None
    text = str(value).strip()
    return text or None


def _to_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


class NamedRef(_Tolerant):
    id: int | None = None
    name: str | None = None

    _int = field_validator("id", mode="before")(_to_int)
    _text = field_validator("name", mode="before")(_to_text)


def _to_ref(value: Any) -> Any:
    return value if isinstance(value, dict) else None


class Asset(_Tolerant):
    id: int
    name: str | None = None
    asset_tag: str | None = Field(default=None, alias="assetTag")
    serial: str | None = None
    model_id: int | None = Field(default=None, alias="modelId")
    status_id: int | None = Field(default=None, alias="statusId")
    assigned_to: str | None = Field(default=None, alias="assignedTo")
    updated_at: datetime | None = Field(default=None, alias="updatedAt")
    asset_model: NamedRef | None = Field(default=None, alias="assetModel")
    status_label: NamedRef | None = Field(default=None, alias="statusLabel")
    raw: dict[str, Any] = Field(default_factory=dict, exclude=True)

    _ints = field_validator("model_id", "status_id", mode="before")(_to_int)
    _texts = field_validator("name", "asset_tag", "serial", mode="before")(_to_text)
    _date = field_validator("updated_at", mode="before")(_to_datetime)
    _refs = field_validator("asset_model", "status_label", mode="before")(_to_ref)

    @field_validator("assigned_to", mode="before")
    @classmethod
    def _person_only(cls, value: Any) -> str | None:
        # A person is an Atlassian accountId (string). The schema also allows integers
        # (assignment to a location or another asset); those are not people.
        return value.strip() or None if isinstance(value, str) else None

    @property
    def model_name(self) -> str | None:
        return self.asset_model.name if self.asset_model else None

    @property
    def status_name(self) -> str | None:
        return self.status_label.name if self.status_label else None


class AssetModel(_Tolerant):
    id: int
    name: str | None = None
    category_id: int | None = Field(default=None, alias="categoryId")
    category: NamedRef | None = None

    _int = field_validator("category_id", mode="before")(_to_int)
    _text = field_validator("name", mode="before")(_to_text)
    _ref = field_validator("category", mode="before")(_to_ref)

    @property
    def category_name(self) -> str | None:
        return self.category.name if self.category else None


class Lookup(_Tolerant):
    """Category or status label."""

    id: int
    name: str | None = None

    _text = field_validator("name", mode="before")(_to_text)


class AssetPage(BaseModel):
    values: list[Asset]
    offset: int
    limit: int
    total: int | None
    received: int  # items in the response, including ones that could not be parsed
    skipped: int


def _parse_list[T: BaseModel](items: Any, model: type[T]) -> tuple[list[T], int]:
    parsed: list[T] = []
    skipped = 0
    for item in items if isinstance(items, list) else []:
        try:
            parsed.append(model.model_validate(item))
        except ValidationError:
            skipped += 1
    return parsed, skipped


def _parse_assets(items: Any) -> tuple[list[Asset], int]:
    assets, skipped = _parse_list(items, Asset)
    raw_by_id = {
        item["id"]: item
        for item in (items if isinstance(items, list) else [])
        if isinstance(item, dict) and "id" in item
    }
    for asset in assets:
        asset.raw = raw_by_id.get(asset.id, {})
    return assets, skipped


class AssetITClient:
    """All public methods are reads. There is deliberately no generic ``request`` method."""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        http: httpx.AsyncClient,
        limiter: RateLimiter,
        clock: Clock,
        max_rate_limit_retries: int = 5,
        max_backoff_seconds: float = 300.0,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._http = http
        self._limiter = limiter
        self._clock = clock
        self._max_rate_limit_retries = max_rate_limit_retries
        self._max_backoff = max_backoff_seconds
        self._token: str | None = None

    # -- public, read-only API -------------------------------------------------------------

    async def list_assets(
        self,
        *,
        offset: int = 0,
        limit: int = 100,
        sort: str | None = None,
        query: str | None = None,
    ) -> AssetPage:
        params: dict[str, str | int] = {"offset": offset, "limit": limit}
        if sort:
            params["sort"] = sort
        if query:
            params["query"] = query
        data = await self._get("/ast-forge/assets", params)
        body = data if isinstance(data, dict) else {}
        raw_values = body.get("values")
        values, skipped = _parse_assets(raw_values)
        return AssetPage(
            values=values,
            offset=offset,
            limit=limit,
            total=_to_int(body.get("total")),
            received=len(raw_values) if isinstance(raw_values, list) else 0,
            skipped=skipped,
        )

    async def iter_asset_pages(
        self, *, limit: int = 100, sort: str | None = None
    ) -> AsyncIterator[AssetPage]:
        offset = 0
        while True:
            page = await self.list_assets(offset=offset, limit=limit, sort=sort)
            yield page
            offset += limit
            if page.received < limit or (page.total is not None and offset >= page.total > 0):
                return

    async def get_asset(self, asset_id: int) -> Asset | None:
        try:
            data = await self._get(f"/ast-forge/assets/{int(asset_id)}")
        except AssetITError as exc:
            if exc.status_code == 404:
                return None
            raise
        assets, _ = _parse_assets([data])
        return assets[0] if assets else None

    async def search_assets(self, query: str) -> list[Asset]:
        """Matches name and tag (server side)."""
        assets, _ = _parse_assets(await self._get("/ast-forge/assets/search", {"query": query}))
        return assets

    async def list_models(self) -> list[AssetModel]:
        return _parse_list(await self._get("/ast-forge/models"), AssetModel)[0]

    async def list_categories(self) -> list[Lookup]:
        return _parse_list(await self._get("/ast-forge/categories"), Lookup)[0]

    async def list_statuses(self) -> list[Lookup]:
        return _parse_list(await self._get("/ast-forge/status"), Lookup)[0]

    # -- internals -------------------------------------------------------------------------

    async def _authenticate(self) -> None:
        async with self._limiter.slot():
            response = await self._http.post(
                _AUTH_PATH,
                json={"clientId": self._client_id, "clientSecret": self._client_secret},
            )
        if response.status_code != 200:
            raise AssetITAuthError(
                f"AssetIT authentication failed with HTTP {response.status_code}",
                response.status_code,
            )
        token = self._extract_token(response)
        if not token:
            raise AssetITAuthError("AssetIT authentication returned no token")
        self._token = token
        log_event(log, "assetit.authenticated")

    @staticmethod
    def _extract_token(response: httpx.Response) -> str | None:
        try:
            data = response.json()
        except ValueError:
            return response.text.strip().strip('"') or None
        if isinstance(data, str):
            return data.strip() or None
        if isinstance(data, dict):
            for key in ("token", "accessToken", "access_token", "jwt"):
                if isinstance(data.get(key), str) and data[key]:
                    return str(data[key])
        return None

    async def _get(self, path: str, params: dict[str, str | int] | None = None) -> Any:
        reauthenticated = False
        rate_limited = 0
        while True:
            if self._token is None:
                await self._authenticate()
            async with self._limiter.slot():
                response = await self._http.get(
                    path, params=params, headers={"Authorization": f"JWT {self._token}"}
                )
            status = response.status_code
            if status == 401:
                if reauthenticated:
                    raise AssetITAuthError(
                        "AssetIT rejected the token after re-authentication", 401
                    )
                reauthenticated = True
                self._token = None
                log_event(log, "assetit.reauthenticate")
                continue
            if status == 429:
                rate_limited += 1
                if rate_limited > self._max_rate_limit_retries:
                    raise AssetITRateLimitError("AssetIT rate limit: giving up after retries", 429)
                delay = self._backoff(rate_limited, response.headers.get("Retry-After"))
                log_event(
                    log, "assetit.rate_limited", logging.WARNING, attempt=rate_limited, delay=delay
                )
                await self._clock.sleep(delay)
                continue
            if status >= 400:
                raise AssetITError(f"AssetIT request failed with HTTP {status}", status)
            try:
                return response.json()
            except ValueError as exc:
                raise AssetITError("AssetIT returned a non-JSON response", status) from exc

    def _backoff(self, attempt: int, retry_after: str | None) -> float:
        if retry_after and retry_after.strip().isdigit():
            return min(float(retry_after), self._max_backoff)
        return min(API_MIN_INTERVAL_SECONDS * 2.0**attempt, self._max_backoff)
