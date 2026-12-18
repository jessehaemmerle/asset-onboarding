"""Microsoft Graph, app-only: SharePoint upload (``Sites.Selected``), ``sendMail`` (``Mail.Send``).

Plus, if the Entra reconciliation is switched on, a read-only user lookup (``User.Read.All`` or
``User.ReadBasic.All``). Nothing here needs, or should be given, more than that (CLAUDE.md rule 5).
"""

from __future__ import annotations

import asyncio
import base64
import logging
import threading
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from app.integrations.mail import MailError, MailMessage
from app.integrations.persons import DirectoryUser, PersonLookupError, is_valid_upn
from app.logging_setup import log_event

log = logging.getLogger(__name__)

GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
MAX_ATTACHMENT_BYTES = 3 * 1024 * 1024  # fileAttachment in a single sendMail request


class GraphError(Exception):
    """Carries the status and Graph's error *code* only, never the message or body."""

    def __init__(self, operation: str, status_code: int | None, code: str | None = None) -> None:
        detail = f"HTTP {status_code}" if status_code else "no response"
        super().__init__(f"Graph {operation} failed: {detail}" + (f" ({code})" if code else ""))
        self.status_code = status_code
        self.code = code


class TokenProvider(Protocol):
    async def token(self) -> str: ...


class MsalTokenProvider:
    """Client-credentials token through MSAL (which caches it until shortly before expiry).

    The MSAL application is created on first use: constructing it contacts the tenant's
    discovery endpoint, and the app must be able to start while Entra ID is unreachable.
    """

    def __init__(
        self,
        *,
        tenant_id: str,
        client_id: str,
        client_secret: str | None = None,
        certificate_path: Path | None = None,
        certificate_thumbprint: str | None = None,
    ) -> None:
        if not ((certificate_path and certificate_thumbprint) or client_secret):
            raise ValueError("Graph needs a certificate or a client secret")
        self._tenant_id = tenant_id
        self._client_id = client_id
        self._client_secret = client_secret
        self._certificate_path = certificate_path
        self._certificate_thumbprint = certificate_thumbprint
        self._app: Any = None
        self._lock = threading.Lock()

    def _acquire(self) -> dict[str, Any]:
        with self._lock:
            if self._app is None:
                import msal

                credential: Any = self._client_secret
                if self._certificate_path and self._certificate_thumbprint:
                    # Preferred over a secret (SPEC §6.3).
                    credential = {
                        "private_key": self._certificate_path.read_text(encoding="ascii"),
                        "thumbprint": self._certificate_thumbprint,
                    }
                self._app = msal.ConfidentialClientApplication(
                    self._client_id,
                    authority=f"https://login.microsoftonline.com/{self._tenant_id}",
                    client_credential=credential,
                )
            result: dict[str, Any] = self._app.acquire_token_for_client(scopes=[GRAPH_SCOPE])
            return result

    async def token(self) -> str:
        try:
            result = await asyncio.to_thread(self._acquire)
        except Exception as exc:  # discovery or network failure inside MSAL
            raise GraphError("token", None, type(exc).__name__) from exc
        access_token = result.get("access_token")
        if not isinstance(access_token, str):
            raise GraphError("token", None, str(result.get("error") or "no_token"))
        return access_token


def _error_code(response: httpx.Response) -> str | None:
    try:
        code = response.json()["error"]["code"]
    except (ValueError, KeyError, TypeError):
        return None
    return code if isinstance(code, str) else None


def _encode_path(path: str) -> str:
    segments = [s for s in path.split("/") if s]
    if not segments or any(s in (".", "..") for s in segments):
        raise ValueError("invalid drive path")
    return "/".join(quote(s, safe="") for s in segments)


class GraphClient:
    def __init__(self, http: httpx.AsyncClient, tokens: TokenProvider) -> None:
        self._http = http
        self._tokens = tokens

    async def _headers(self, **extra: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {await self._tokens.token()}", **extra}

    async def _send(self, operation: str, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            return await self._http.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            log_event(log, "graph.transport_error", logging.WARNING, operation=operation)
            raise GraphError(operation, None, type(exc).__name__) from exc

    async def ensure_folder(self, site_id: str, drive_id: str, folder_path: str) -> None:
        """Create every missing segment of ``folder_path``. Existing folders are fine (409)."""
        drive = f"/sites/{quote(site_id, safe=',')}/drives/{quote(drive_id, safe='')}"
        parent = ""
        for segment in [s for s in folder_path.split("/") if s]:
            url = (
                f"{drive}/root:/{_encode_path(parent)}:/children"
                if parent
                else f"{drive}/root/children"
            )
            response = await self._send(
                "create folder",
                "POST",
                url,
                headers=await self._headers(),
                json={
                    "name": segment,
                    "folder": {},
                    "@microsoft.graph.conflictBehavior": "fail",
                },
            )
            if response.status_code not in (200, 201, 409):
                raise GraphError("create folder", response.status_code, _error_code(response))
            parent = f"{parent}/{segment}" if parent else segment

    async def upload_file(
        self,
        site_id: str,
        drive_id: str,
        folder_path: str,
        filename: str,
        content: bytes,
        content_type: str = "application/pdf",
    ) -> str:
        """Upload (< 250 MB) and return the item's ``webUrl``.

        ``conflictBehavior=replace`` is deliberate: a retry after an unknown outcome overwrites
        the same file instead of creating a second one (SPEC §7).
        """
        drive = f"/sites/{quote(site_id, safe=',')}/drives/{quote(drive_id, safe='')}"
        path = _encode_path(f"{folder_path}/{filename}")
        response = await self._send(
            "upload",
            "PUT",
            f"{drive}/root:/{path}:/content",
            params={"@microsoft.graph.conflictBehavior": "replace"},
            headers=await self._headers(**{"Content-Type": content_type}),
            content=content,
        )
        if response.status_code not in (200, 201):
            raise GraphError("upload", response.status_code, _error_code(response))
        try:
            web_url = response.json().get("webUrl")
        except ValueError:
            web_url = None
        if not isinstance(web_url, str) or not web_url.startswith("https://"):
            raise GraphError("upload", response.status_code, "no_web_url")
        return web_url

    async def get_user(self, upn: str, select: list[str]) -> dict[str, Any] | None:
        """``GET /users/{upn}`` with the given properties; ``None`` if there is no such user."""
        response = await self._send(
            "get user",
            "GET",
            f"/users/{quote(upn, safe='@')}",
            params={"$select": ",".join(select)},
            headers=await self._headers(),
        )
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise GraphError("get user", response.status_code, _error_code(response))
        try:
            data = response.json()
        except ValueError as exc:
            raise GraphError("get user", response.status_code, "invalid_json") from exc
        return data if isinstance(data, dict) else None

    async def send_mail(self, sender: str, message: MailMessage) -> None:
        def recipients(addresses: tuple[str, ...]) -> list[dict[str, Any]]:
            return [{"emailAddress": {"address": address}} for address in addresses]

        payload = {
            "message": {
                "subject": message.subject,
                "body": {"contentType": "HTML", "content": message.html},
                "toRecipients": recipients(message.to),
                "ccRecipients": recipients(message.cc),
                "attachments": [
                    {
                        "@odata.type": "#microsoft.graph.fileAttachment",
                        "name": a.filename,
                        "contentType": a.mime_type,
                        "contentBytes": base64.b64encode(a.content).decode("ascii"),
                    }
                    for a in message.attachments
                ],
            },
            "saveToSentItems": True,
        }
        response = await self._send(
            "sendMail",
            "POST",
            f"/users/{quote(sender, safe='@')}/sendMail",
            headers=await self._headers(),
            json=payload,
        )
        if response.status_code != 202:
            raise GraphError("sendMail", response.status_code, _error_code(response))


class EntraDirectory:
    """Name, mail and department for a UPN (SPEC §6.2, variant B).

    Needs one more application permission, approved by the owner on 2026-12-18:
    ``User.Read.All`` for name, mail and department, or ``User.ReadBasic.All`` without the
    department (``include_department=False``). Read-only, one user per request.
    """

    def __init__(self, graph: GraphClient, *, include_department: bool) -> None:
        self._graph = graph
        self._select = ["displayName", "givenName", "surname", "mail", "userPrincipalName"]
        if include_department:
            self._select.append("department")

    async def lookup(self, upn: str) -> DirectoryUser | None:
        if not is_valid_upn(upn):
            # "." or ".." would be normalised to /users (the whole tenant) or beyond.
            raise PersonLookupError("not a valid UPN")
        try:
            data = await self._graph.get_user(upn, self._select)
        except GraphError as exc:
            raise PersonLookupError(
                f"directory lookup failed with HTTP {exc.status_code}"
                if exc.status_code
                else "directory lookup failed",
                exc.status_code,
            ) from exc
        if data is None:
            return None

        def text(key: str) -> str | None:
            value = data.get(key)
            return value.strip() if isinstance(value, str) and value.strip() else None

        return DirectoryUser(
            text("displayName"),
            text("mail"),
            text("department"),
            text("givenName"),
            text("surname"),
        )


class GraphMailTransport:
    def __init__(self, graph: GraphClient, sender: str) -> None:
        self._graph = graph
        self._sender = sender

    async def send(self, message: MailMessage) -> None:
        try:
            await self._graph.send_mail(self._sender, message)
        except GraphError as exc:
            raise MailError(str(exc), exc.status_code) from exc


class SharePointUploader:
    """Stores a file below ``/{base_folder}/{folder}/`` of the one permitted site."""

    def __init__(self, graph: GraphClient, site_id: str, drive_id: str, base_folder: str) -> None:
        self._graph = graph
        self._site_id = site_id
        self._drive_id = drive_id
        self._base = base_folder.strip("/")

    async def upload(self, folder: str, filename: str, content: bytes) -> str:
        path = f"{self._base}/{folder}"
        await self._graph.ensure_folder(self._site_id, self._drive_id, path)
        return await self._graph.upload_file(self._site_id, self._drive_id, path, filename, content)
