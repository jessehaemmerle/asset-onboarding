"""Application factory. Run with a single worker: the scheduler lives in this process."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app import __version__
from app.db.migrate import upgrade_to_head
from app.db.session import create_db_engine, create_session_factory
from app.logging_setup import configure_logging
from app.settings import Settings


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level)
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        upgrade_to_head(settings.database_url)
        engine = create_db_engine(settings.database_url)
        app.state.sessions = create_session_factory(engine)
        yield
        engine.dispose()

    app = FastAPI(
        title="Geräteübergabe",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> JSONResponse:
        try:
            with app.state.sessions() as session:
                session.execute(text("SELECT 1"))
        except Exception:
            return JSONResponse({"status": "error"}, status_code=503)
        return JSONResponse({"status": "ok"})

    return app


def app_factory() -> FastAPI:
    """Entry point for ``uvicorn app.main:app_factory --factory``."""
    return create_app()


def __getattr__(name: str) -> FastAPI:
    # `uvicorn app.main:app` (CLAUDE.md) without building the app at import time in tests.
    if name == "app":
        return create_app()
    raise AttributeError(name)
