"""Route dependencies: who is logged in, and is the tablet in signature mode."""

from __future__ import annotations

from fastapi import Depends, Request

from app.auth.session import (
    ItUser,
    NotAuthenticated,
    SignatureLocked,
    current_user,
    end_session,
    session_expired,
    start_session,
)
from app.context import get_ctx
from app.db.session import session_scope
from app.services.protocols import locked_protocol


def require_user(request: Request) -> ItUser:
    """A logged-in IT user. Signature mode does not matter here."""
    ctx = get_ctx(request)
    user = current_user(request)
    if user and session_expired(request, ctx.clock, ctx.config.session.max_lifetime_hours):
        end_session(request)
        user = None
    if user is None and ctx.settings.is_dev and ctx.settings.auth_dev_user:
        upn = ctx.settings.auth_dev_user  # dev bypass, impossible outside ENV=dev (settings check)
        user = ItUser(upn, f"Dev ({upn})")
        start_session(request, user, ctx.clock)
    if user is None:
        raise NotAuthenticated
    return user


def require_unlocked(request: Request, user: ItUser = Depends(require_user)) -> ItUser:  # noqa: B008
    """A logged-in IT user outside signature mode. Used by everything except the signing pages."""
    ctx = get_ctx(request)
    with session_scope(ctx.sessions) as session:
        locked = locked_protocol(session, user.upn) is not None
    if locked:
        raise SignatureLocked
    return user
