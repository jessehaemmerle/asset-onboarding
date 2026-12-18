"""Manual sync: ``python -m app.sync --full`` or ``--incremental``.

Shares the rate-limit budget with a running server through the lock file in DATA_DIR.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict

import httpx

from app.clock import SystemClock
from app.db.migrate import upgrade_to_head
from app.db.session import create_db_engine, create_session_factory
from app.integrations.assetit import AssetITClient, AssetITError, RateLimiter
from app.logging_setup import configure_logging
from app.services.sync import SyncResult, SyncService
from app.settings import Settings, load_app_config


def build_assetit_client(
    settings: Settings, http: httpx.AsyncClient, interval: float
) -> AssetITClient:
    clock = SystemClock()
    return AssetITClient(
        client_id=settings.secret("assetit_client_id"),
        client_secret=settings.secret("assetit_client_secret"),
        http=http,
        limiter=RateLimiter(interval, clock, lock_path=settings.data_dir / "assetit.lock"),
        clock=clock,
    )


def assetit_http(settings: Settings) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=settings.assetit_base_url, timeout=30.0)


async def run(settings: Settings, *, full: bool) -> SyncResult:
    config = load_app_config(settings.config_dir)
    upgrade_to_head(settings.database_url)
    engine = create_db_engine(settings.database_url)
    try:
        async with assetit_http(settings) as http:
            client = build_assetit_client(settings, http, config.sync.request_interval_seconds)
            service = SyncService(
                client, create_session_factory(engine), SystemClock(), config.sync
            )
            return await (service.full_sync() if full else service.incremental_sync())
    finally:
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.sync", description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--full", action="store_true", help="fetch all assets page by page")
    mode.add_argument(
        "--incremental",
        action="store_true",
        help="only changed assets (needs sync.incremental_enabled, otherwise full)",
    )
    args = parser.parse_args(argv)
    settings = Settings()
    configure_logging(settings.log_level)
    try:
        result = asyncio.run(run(settings, full=args.full))
    except (AssetITError, httpx.HTTPError, RuntimeError) as exc:
        print(f"Sync fehlgeschlagen: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(asdict(result)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
