"""Session, CSRF and the signature-mode lock.

The session lives in a signed cookie (Starlette ``SessionMiddleware``): ``HttpOnly``,
``SameSite=Lax``, ``Secure`` outside dev. The signature timestamp is renewed on every response
and checked on every request, which gives the 15-minute idle timeout.
"""

from __future__ import annotations

import hmac
import secrets
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request

from app.clock import Clock

_USER = "user"
_LOGIN_AT = "login_at"
_CSRF = "csrf"
_LOCK = "lock"
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


@dataclass(frozen=True)
class ItUser:
    upn: str
    name: str


class NotAuthenticated(Exception):
    pass


class SignatureLocked(Exception):
    """The tablet is in signature mode; only the signing pages are reachable."""


def current_user(request: Request) -> ItUser | None:
    data: Any = request.session.get(_USER)
    if isinstance(data, dict) and data.get("upn"):
        return ItUser(str(data["upn"]), str(data.get("name") or data["upn"]))
    return None


def start_session(request: Request, user: ItUser, clock: Clock) -> None:
    """Fresh session on login: nothing from before the login survives."""
    request.session.clear()
    request.session[_USER] = {"upn": user.upn, "name": user.name}
    request.session[_LOGIN_AT] = clock.now().timestamp()
    request.session[_CSRF] = secrets.token_urlsafe(32)


def end_session(request: Request) -> None:
    request.session.clear()


def session_expired(request: Request, clock: Clock, max_lifetime_hours: int) -> bool:
    login_at = request.session.get(_LOGIN_AT)
    if not isinstance(login_at, (int, float)):
        return True
    return clock.now().timestamp() - login_at > max_lifetime_hours * 3600


def csrf_token(request: Request) -> str:
    token = request.session.get(_CSRF)
    if not isinstance(token, str):
        token = secrets.token_urlsafe(32)
        request.session[_CSRF] = token
    return token


async def csrf_protect(request: Request) -> None:
    """App-wide dependency: every state-changing request needs the session's CSRF token."""
    if request.method in _SAFE_METHODS:
        return
    expected = request.session.get(_CSRF)
    supplied: Any = request.headers.get("x-csrf-token")
    if not supplied:
        content_type = request.headers.get("content-type", "")
        if content_type.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
            supplied = (await request.form()).get("csrf_token")
    if (
        not isinstance(expected, str)
        or not isinstance(supplied, str)
        or not hmac.compare_digest(expected.encode(), supplied.encode())
    ):
        raise HTTPException(status_code=403, detail="CSRF-Prüfung fehlgeschlagen")


def locked_protocol_id(request: Request) -> int | None:
    value = request.session.get(_LOCK)
    return value if isinstance(value, int) else None


def lock_for_signature(request: Request, protocol_id: int) -> None:
    request.session[_LOCK] = protocol_id


def unlock(request: Request) -> None:
    request.session.pop(_LOCK, None)
