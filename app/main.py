"""Application factory. Run with a single worker: scheduler and rate limiter live in-process."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from typing import Any
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import __version__
from app.admin.routes import router as admin_router
from app.auth.oidc import remember_next
from app.auth.oidc import router as auth_router
from app.auth.session import NotAuthenticated, SignatureLocked, csrf_protect
from app.context import AppContext, build_context
from app.db.migrate import upgrade_to_head
from app.logging_setup import configure_logging, log_event
from app.scheduler import build_scheduler
from app.services.protocols import ProtocolError
from app.settings import Settings, load_app_config, production_problems
from app.templating import STATIC_DIR
from app.web.routes import router as web_router

log = logging.getLogger(__name__)

MAX_BODY_BYTES = 6 * 1024 * 1024

CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "font-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'; "
    "frame-ancestors 'none'"
)


class _BodyTooLarge(Exception):
    pass


class BodyLimitMiddleware:
    """Caps request bodies by counting the bytes actually received.

    A declared ``Content-Length`` is checked up front; chunked bodies without one are cut off as
    soon as they exceed the limit, so nothing can make the single worker buffer unbounded data.
    """

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self._app = app
        self._max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        declared = dict(scope["headers"]).get(b"content-length")
        too_large = PlainTextResponse("Anfrage zu groß", status_code=413)
        if declared is not None and (not declared.isdigit() or int(declared) > self._max_bytes):
            await too_large(scope, receive, send)
            return
        received = 0
        exceeded = False
        started = False

        async def counting_receive() -> Message:
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self._max_bytes:
                    exceeded = True
                    raise _BodyTooLarge
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if exceeded and not started:
                return  # whatever the app answers to the aborted read, the client gets a 413
            started = started or message["type"] == "http.response.start"
            await send(message)

        with suppress(_BodyTooLarge):
            await self._app(scope, counting_receive, tracking_send)
        if exceeded and not started:
            await too_large(scope, receive, send)


def _redirect(request: Request, target: str) -> Response:
    """Redirect that also works for HTMX requests (which would swap a 3xx body in place)."""
    if "hx-request" in request.headers:
        return Response(status_code=200, headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=303)


def create_app(settings: Settings | None = None, **overrides: Any) -> FastAPI:
    """``overrides`` are passed to ``build_context`` (tests swap out the outside world)."""
    settings = settings or Settings()
    config = overrides.pop("config", None) or load_app_config(settings.config_dir)
    idle_seconds = config.session.idle_timeout_minutes * 60

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level)
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        upgrade_to_head(settings.database_url)
        ctx: AppContext = build_context(settings, config=config, **overrides)
        problems = production_problems(settings, ctx.config)
        if problems:
            await ctx.aclose()
            raise RuntimeError("Refusing to start: " + "; ".join(problems))
        app.state.ctx = ctx
        scheduler = build_scheduler(ctx) if settings.scheduler_enabled else None
        if scheduler:
            scheduler.start()
        log_event(log, "app.started", version=__version__, env=settings.env)
        try:
            yield
        finally:
            if scheduler:
                scheduler.shutdown(wait=False)
            await ctx.aclose()

    app = FastAPI(
        title="Geräteübergabe",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        dependencies=[Depends(csrf_protect)],  # every POST, on every router
    )

    @app.middleware("http")
    async def security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        headers = response.headers
        headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
        headers["X-Content-Type-Options"] = "nosniff"
        headers["X-Frame-Options"] = "DENY"
        headers["Referrer-Policy"] = "no-referrer"
        headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        headers["Cross-Origin-Opener-Policy"] = "same-origin"
        if not settings.is_dev:
            headers["Strict-Transport-Security"] = "max-age=31536000"
        if not request.url.path.startswith("/static/"):
            headers["Cache-Control"] = "no-store"
        return response

    app.add_middleware(BodyLimitMiddleware, max_bytes=MAX_BODY_BYTES)  # innermost
    # The signed timestamp is refreshed on every response: max_age is the idle timeout.
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret("session_secret"),
        session_cookie="uebergabe_session",
        max_age=idle_seconds,
        same_site="lax",
        https_only=not settings.is_dev,
    )
    host = urlparse(settings.app_base_url).hostname or "localhost"
    allowed_hosts = {host, "localhost", "127.0.0.1"}  # loopback: container health check
    if settings.is_dev:
        allowed_hosts.add("testserver")
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=sorted(allowed_hosts))

    @app.exception_handler(NotAuthenticated)
    async def not_authenticated(request: Request, exc: NotAuthenticated) -> Response:
        remember_next(request)
        return _redirect(request, "/login")

    @app.exception_handler(SignatureLocked)
    async def signature_locked(request: Request, exc: SignatureLocked) -> Response:
        return _redirect(request, "/sign")

    @app.exception_handler(ProtocolError)
    async def protocol_error(request: Request, exc: ProtocolError) -> Response:
        ctx: AppContext = request.app.state.ctx
        return ctx.render(
            request, "error.html", status_code=422, title="Eingabe prüfen", message=str(exc)
        )

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> Response:
        titles = {403: "Kein Zugriff", 404: "Nicht gefunden"}
        ctx: AppContext | None = getattr(request.app.state, "ctx", None)
        if ctx is None or "hx-request" in request.headers:
            return Response(str(exc.detail), status_code=exc.status_code)
        return ctx.render(
            request,
            "error.html",
            status_code=exc.status_code,
            title=titles.get(exc.status_code, "Fehler"),
            message=str(exc.detail) if exc.status_code in (403, 404, 422) else "",
        )

    @app.get("/healthz", include_in_schema=False)
    def healthz(request: Request) -> JSONResponse:
        try:
            with request.app.state.ctx.sessions() as session:
                session.execute(text("SELECT 1"))
        except Exception:
            return JSONResponse({"status": "error"}, status_code=503)
        return JSONResponse({"status": "ok"})

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.include_router(auth_router)
    app.include_router(web_router)
    app.include_router(admin_router)
    return app


def app_factory() -> FastAPI:
    """Entry point for ``uvicorn app.main:app_factory --factory``."""
    return create_app()


def __getattr__(name: str) -> FastAPI:
    # `uvicorn app.main:app` (CLAUDE.md) without building the app at import time in tests.
    if name == "app":
        return create_app()
    raise AttributeError(name)
