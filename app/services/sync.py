"""Asset cache synchronisation (SPEC §3): full sync, incremental sync and the id lookups.

Every AssetIT call goes through ``AssetITClient`` and therefore through the rate limiter.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Any, Literal

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.clock import Clock
from app.db.models import AssetCache, SyncState
from app.db.session import SessionFactory, session_scope
from app.integrations.assetit import Asset, AssetITClient, AssetITError
from app.logging_setup import log_event
from app.settings import SyncConfig

log = logging.getLogger(__name__)

LAST_FULL = "last_full_sync"
LAST_INCREMENTAL = "last_incremental_sync"
LAST_ERROR = "last_sync_error"
WATERMARK = "asset_watermark"  # newest updatedAt seen, in AssetIT's own time base
LOOKUPS = "lookups"
LOOKUPS_AT = "lookups_synced_at"


class _SortNotHonoured(Exception):
    """The API ignored ``sort=-updatedAt``; incremental sync is not usable."""


@dataclass(frozen=True)
class SyncResult:
    mode: Literal["full", "incremental"]
    assets: int
    removed: int
    skipped: int
    duration_seconds: float


@dataclass(frozen=True)
class SyncStatus:
    running: bool
    last_full: datetime | None
    last_incremental: datetime | None
    last_error: str | None
    asset_count: int

    @property
    def last_sync(self) -> datetime | None:
        stamps = [s for s in (self.last_full, self.last_incremental) if s]
        return max(stamps) if stamps else None

    def age_minutes(self, now: datetime) -> int | None:
        return None if self.last_sync is None else int((now - self.last_sync).total_seconds() // 60)


@dataclass
class _Lookups:
    models: dict[int, dict[str, str]]
    statuses: dict[int, str]

    @classmethod
    def empty(cls) -> _Lookups:
        return cls({}, {})

    @classmethod
    def from_json(cls, raw: str | None) -> _Lookups:
        if not raw:
            return cls.empty()
        data = json.loads(raw)
        return cls(
            {int(k): v for k, v in data.get("models", {}).items()},
            {int(k): v for k, v in data.get("statuses", {}).items()},
        )

    def to_json(self) -> str:
        return json.dumps({"models": self.models, "statuses": self.statuses}, ensure_ascii=False)


def get_state(session: Session, key: str) -> str | None:
    row = session.get(SyncState, key)
    return row.value if row else None


def set_state(session: Session, key: str, value: str | None) -> None:
    row = session.get(SyncState, key)
    if value is None:
        if row:
            session.delete(row)
    elif row:
        row.value = value
    else:
        session.add(SyncState(key=key, value=value))


def _parse_time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


class SyncService:
    def __init__(
        self,
        client: AssetITClient,
        session_factory: SessionFactory,
        clock: Clock,
        config: SyncConfig,
    ) -> None:
        self._client = client
        self._sessions = session_factory
        self._clock = clock
        self._config = config
        self._lock = asyncio.Lock()
        self._current: asyncio.Future[SyncResult] | None = None

    # -- public --------------------------------------------------------------------------------

    async def full_sync(self) -> SyncResult:
        return await self._run(self._full)

    async def incremental_sync(self) -> SyncResult:
        """Incremental if enabled and possible, otherwise a full sync."""
        return await self._run(self._incremental_or_full)

    async def refresh(self) -> SyncResult:
        """What the "Aktualisieren" button triggers. Joins a sync that is already running."""
        if self._current is not None and not self._current.done():
            return await asyncio.shield(self._current)
        return await self.incremental_sync()

    async def lookup(self, query: str) -> list[int]:
        """Live search (name, tag, serial, model) for assets the cache does not know yet.

        One rate-limited request; the hits are stored in the cache. Returns their ids.
        """
        with session_scope(self._sessions) as session:
            lookups = _Lookups.from_json(get_state(session, LOOKUPS))
        page = await self._client.list_assets(query=query, limit=10)
        self._store(page.values, lookups, None)
        return [asset.id for asset in page.values]

    @property
    def running(self) -> bool:
        return self._lock.locked()

    def status(self) -> SyncStatus:
        with session_scope(self._sessions) as session:
            return SyncStatus(
                running=self.running,
                last_full=_parse_time(get_state(session, LAST_FULL)),
                last_incremental=_parse_time(get_state(session, LAST_INCREMENTAL)),
                last_error=get_state(session, LAST_ERROR),
                asset_count=session.scalar(select(func.count()).select_from(AssetCache)) or 0,
            )

    # -- orchestration -------------------------------------------------------------------------

    async def _run(self, job: Any) -> SyncResult:
        async with self._lock:
            future: asyncio.Future[SyncResult] = asyncio.get_running_loop().create_future()
            self._current = future
            started = self._clock.monotonic()
            try:
                result: SyncResult = await job(started)
            except Exception as exc:
                status = getattr(exc, "status_code", None)
                error = type(exc).__name__ + (f" (HTTP {status})" if status else "")
                with session_scope(self._sessions) as session:
                    set_state(session, LAST_ERROR, f"{self._clock.now().isoformat()} {error}")
                log_event(log, "sync.failed", logging.ERROR, error=error)
                future.set_exception(exc)
                future.exception()  # mark as retrieved; joiners still get it through shield()
                raise
            future.set_result(result)
            log_event(
                log,
                "sync.done",
                mode=result.mode,
                assets=result.assets,
                removed=result.removed,
                skipped=result.skipped,
                duration=round(result.duration_seconds, 1),
            )
            return result

    async def _incremental_or_full(self, started: float) -> SyncResult:
        if self._config.incremental_enabled:
            with session_scope(self._sessions) as session:
                watermark = _parse_time(get_state(session, WATERMARK))
            if watermark is not None:
                try:
                    return await self._incremental(started, watermark)
                except _SortNotHonoured:
                    log_event(log, "sync.incremental_unsorted", logging.WARNING)
        return await self._full(started)

    # -- full ------------------------------------------------------------------------------------

    async def _full(self, started: float) -> SyncResult:
        begun_at = self._clock.now()
        lookups = await self._lookups()
        seen: set[int] = set()
        skipped = 0
        received = 0
        total: int | None = None
        newest: datetime | None = None
        async for page in self._client.iter_asset_pages(limit=self._config.page_size):
            total = page.total if page.total is not None else total
            received += page.received
            skipped += page.skipped
            newest = self._store(page.values, lookups, newest)
            seen.update(asset.id for asset in page.values)

        complete = total is None or received >= total
        removed = 0
        with session_scope(self._sessions) as session:
            if not seen and session.scalar(select(func.count()).select_from(AssetCache)):
                # An empty answer is far more likely a glitch than "all assets deleted": keep the
                # cache and report the sync as failed, so that the UI does not claim a fresh state.
                raise AssetITError("AssetIT returned no assets; the cache was kept")
            if complete and seen:
                stale = set(session.scalars(select(AssetCache.asset_id))) - seen
                for chunk in _chunks(sorted(stale), 500):
                    session.execute(delete(AssetCache).where(AssetCache.asset_id.in_(chunk)))
                removed = len(stale)
            set_state(session, LAST_FULL, begun_at.isoformat())
            set_state(session, LAST_ERROR, None)
            if newest is not None:
                set_state(session, WATERMARK, newest.isoformat())
        return SyncResult("full", len(seen), removed, skipped, self._clock.monotonic() - started)

    # -- incremental -----------------------------------------------------------------------------

    async def _incremental(self, started: float, watermark: datetime) -> SyncResult:
        begun_at = self._clock.now()
        lookups = await self._lookups()
        changed = 0
        skipped = 0
        newest: datetime | None = watermark
        async for page in self._client.iter_asset_pages(
            limit=self._config.page_size, sort="-updatedAt"
        ):
            stamps = [a.updated_at for a in page.values if a.updated_at is not None]
            if any(later > earlier for earlier, later in pairwise(stamps)):
                raise _SortNotHonoured
            # ">=": assets sharing the watermark's timestamp are applied again; they may have
            # changed once more within the same second after the previous fetch.
            fresh = [a for a in page.values if a.updated_at is None or a.updated_at >= watermark]
            skipped += page.skipped
            newest = self._store(fresh, lookups, newest)
            changed += len(fresh)
            if len(fresh) < len(page.values):
                break
        with session_scope(self._sessions) as session:
            set_state(session, LAST_INCREMENTAL, begun_at.isoformat())
            set_state(session, LAST_ERROR, None)
            if newest is not None:
                set_state(session, WATERMARK, newest.isoformat())
        return SyncResult("incremental", changed, 0, skipped, self._clock.monotonic() - started)

    # -- helpers ---------------------------------------------------------------------------------

    def _store(
        self, assets: list[Asset], lookups: _Lookups, newest: datetime | None
    ) -> datetime | None:
        now = self._clock.now()
        with session_scope(self._sessions) as session:
            for asset in assets:
                model = lookups.models.get(asset.model_id or -1, {})
                row = session.get(AssetCache, asset.id)
                if row is None:
                    row = AssetCache(asset_id=asset.id, synced_at=now)
                    session.add(row)
                row.asset_tag = asset.asset_tag or ""
                row.name = asset.name or ""
                row.model_id = asset.model_id
                row.model_name = asset.model_name or model.get("name", "")
                row.category_name = model.get("category", "")
                row.serial = asset.serial or ""
                row.status_name = asset.status_name or lookups.statuses.get(
                    asset.status_id or -1, ""
                )
                row.assigned_to = asset.assigned_to
                row.updated_at = asset.updated_at
                row.raw_json = json.dumps(asset.raw, ensure_ascii=False)
                row.synced_at = now
                if asset.updated_at and (newest is None or asset.updated_at > newest):
                    newest = asset.updated_at
        return newest

    async def _lookups(self) -> _Lookups:
        """Models (with category) and status labels, refreshed once a day."""
        with session_scope(self._sessions) as session:
            cached = _Lookups.from_json(get_state(session, LOOKUPS))
            synced_at = _parse_time(get_state(session, LOOKUPS_AT))
        max_age = timedelta(hours=self._config.lookup_max_age_hours)
        if synced_at is not None and self._clock.now() - synced_at < max_age:
            return cached
        try:
            categories = {c.id: c.name or "" for c in await self._client.list_categories()}
            models = {
                m.id: {
                    "name": m.name or "",
                    "category": m.category_name or categories.get(m.category_id or -1, ""),
                }
                for m in await self._client.list_models()
            }
            statuses = {s.id: s.name or "" for s in await self._client.list_statuses()}
        except AssetITError as exc:
            # Assets embed model and status names; stale lookups only cost the category.
            log_event(log, "sync.lookups_failed", logging.WARNING, error=type(exc).__name__)
            return cached
        fresh = _Lookups(models, statuses)
        with session_scope(self._sessions) as session:
            set_state(session, LOOKUPS, fresh.to_json())
            set_state(session, LOOKUPS_AT, self._clock.now().isoformat())
        return fresh


def _chunks(items: list[int], size: int) -> list[list[int]]:
    return [items[i : i + size] for i in range(0, len(items), size)]
