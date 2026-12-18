"""Entra ID login: OIDC authorization code flow with PKCE, restricted to one group (SPEC §4.1).

No Graph permission is involved: membership comes from the ``groups`` claim of the ID token.
Configure the app registration to emit "Groups assigned to the application" so that the claim
never overflows; an overflowing claim is treated as "no access".
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from authlib.integrations.starlette_client import OAuth, OAuthError
from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response

from app.auth.session import ItUser, current_user, end_session, start_session
from app.logging_setup import log_event
from app.settings import Settings

log = logging.getLogger(__name__)
_NEXT = "next"


class AccessDenied(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def user_from_claims(claims: Mapping[str, Any], allowed_group: str) -> ItUser:
    """Validated ID token claims -> IT user, or ``AccessDenied``."""
    upn = claims.get("preferred_username") or claims.get("upn") or claims.get("email")
    if not isinstance(upn, str) or not upn.strip():
        raise AccessDenied("no_identity")
    groups = claims.get("groups")
    if not isinstance(groups, list):
        names = claims.get("_claim_names")
        overage = claims.get("hasgroups") or (isinstance(names, dict) and "groups" in names)
        raise AccessDenied("groups_overage" if overage else "not_in_group")
    if not allowed_group or allowed_group not in groups:
        raise AccessDenied("not_in_group")
    name = claims.get("name")
    return ItUser(
        upn.strip(), name.strip() if isinstance(name, str) and name.strip() else upn.strip()
    )


def safe_next_path(target: str | None) -> str:
    """Only local pages are valid redirect targets after login."""
    if (
        not target
        or not target.startswith("/")
        or target.startswith("//")
        or "\\" in target
        or target.startswith(("/login", "/auth/", "/logout"))
    ):
        return "/"
    return target


def remember_next(request: Request) -> None:
    if request.method == "GET" and "hx-request" not in request.headers:
        path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        request.session[_NEXT] = safe_next_path(path)


def build_oauth(settings: Settings) -> OAuth | None:
    if not (settings.oidc_tenant_id and settings.oidc_client_id and settings.oidc_client_secret):
        return None
    oauth = OAuth()
    oauth.register(
        name="entra",
        server_metadata_url=(
            f"https://login.microsoftonline.com/{settings.oidc_tenant_id}"
            "/v2.0/.well-known/openid-configuration"
        ),
        client_id=settings.oidc_client_id,
        client_secret=settings.oidc_client_secret.get_secret_value(),
        client_kwargs={"scope": "openid profile email", "code_challenge_method": "S256"},
    )
    return oauth


router = APIRouter()


@router.get("/login", include_in_schema=False)
async def login_page(request: Request) -> Response:
    from app.context import get_ctx  # local import: context builds on this module

    ctx = get_ctx(request)
    if current_user(request):
        return RedirectResponse("/", status_code=303)
    return ctx.render(
        request,
        "login.html",
        reason=request.query_params.get("reason", ""),
        sso_available=ctx.oauth is not None,
        dev_user=ctx.settings.auth_dev_user if ctx.settings.is_dev else None,
    )


@router.get("/auth/start", include_in_schema=False)
async def auth_start(request: Request) -> Response:
    from app.context import get_ctx

    ctx = get_ctx(request)
    if ctx.settings.is_dev and ctx.settings.auth_dev_user:
        upn = ctx.settings.auth_dev_user
        target = safe_next_path(request.session.get(_NEXT))
        start_session(request, ItUser(upn, f"Dev ({upn})"), ctx.clock)
        log_event(log, "auth.dev_login")
        return RedirectResponse(target, status_code=303)
    if ctx.oauth is None:
        return RedirectResponse("/login?reason=not_configured", status_code=303)
    redirect_uri = ctx.settings.app_base_url.rstrip("/") + "/auth/callback"
    response: Response = await ctx.oauth.entra.authorize_redirect(request, redirect_uri)
    return response


@router.get("/auth/callback", include_in_schema=False)
async def auth_callback(request: Request) -> Response:
    from app.context import get_ctx

    ctx = get_ctx(request)
    if ctx.oauth is None:
        return RedirectResponse("/login?reason=not_configured", status_code=303)
    try:
        token = await ctx.oauth.entra.authorize_access_token(request)
        claims = token.get("userinfo") or {}
        user = user_from_claims(claims, ctx.settings.auth_allowed_group_id or "")
    except OAuthError as exc:
        log_event(log, "auth.failed", logging.WARNING, error=exc.error)
        return RedirectResponse("/login?reason=failed", status_code=303)
    except AccessDenied as exc:
        log_event(log, "auth.denied", logging.WARNING, reason=exc.reason)
        end_session(request)
        return RedirectResponse(f"/login?reason={exc.reason}", status_code=303)
    target = safe_next_path(request.session.get(_NEXT))
    start_session(request, user, ctx.clock)
    ctx.audit(user.upn, "login")
    log_event(log, "auth.login")
    return RedirectResponse(target, status_code=303)


@router.post("/logout", include_in_schema=False)
async def logout(request: Request) -> Response:
    from app.context import get_ctx
    from app.db.session import session_scope
    from app.services.protocols import locked_protocol

    user = current_user(request)
    if user is not None:
        with session_scope(get_ctx(request).sessions) as session:
            if locked_protocol(session, user.upn) is not None:
                # The employee must not log the IT out of signature mode.
                return RedirectResponse("/sign", status_code=303)
    end_session(request)
    return RedirectResponse("/login?reason=logged_out", status_code=303)
