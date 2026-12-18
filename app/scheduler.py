"""Background jobs (APScheduler, in-process). The app must run with exactly one worker."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app.context import AppContext
from app.logging_setup import log_event
from app.services.cleanup import run_cleanup
from app.services.people import enrich_from_directory, resolve_missing_persons

log = logging.getLogger(__name__)


def _safe(name: str, job: Callable[[], Awaitable[object]]) -> Callable[[], Awaitable[None]]:
    async def run() -> None:
        try:
            await job()
        except Exception as exc:
            # Details were logged where the error happened; never let a job kill the scheduler.
            log_event(log, "job.failed", logging.ERROR, job=name, error=type(exc).__name__)

    return run


def build_scheduler(ctx: AppContext) -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone="UTC")
    options = {"max_instances": 1, "coalesce": True, "misfire_grace_time": 60}
    sync_config = ctx.config.sync

    if ctx.sync is not None:
        sync = ctx.sync

        async def full_sync() -> None:
            await sync.full_sync()
            await resolve_missing_persons(ctx.sessions, ctx.resolver, ctx.clock)

        async def incremental_sync() -> None:
            await sync.incremental_sync()
            await resolve_missing_persons(ctx.sessions, ctx.resolver, ctx.clock)

        scheduler.add_job(
            _safe("sync.full", full_sync),
            IntervalTrigger(minutes=sync_config.full_interval_minutes),
            id="sync.full",
            next_run_time=datetime.now(UTC),  # first sync right after start-up
            **options,
        )
        if sync_config.incremental_enabled:
            scheduler.add_job(
                _safe("sync.incremental", incremental_sync),
                IntervalTrigger(minutes=sync_config.incremental_interval_minutes),
                id="sync.incremental",
                **options,
            )

    scheduler.add_job(
        _safe("outbox", ctx.outbox.run_due),
        IntervalTrigger(minutes=ctx.config.outbox.retry_interval_minutes),
        id="outbox",
        next_run_time=datetime.now(UTC),  # pick up work that was interrupted by a restart
        **options,
    )

    if ctx.directory is not None:
        directory = ctx.directory

        async def reconcile_persons() -> None:
            await enrich_from_directory(ctx.sessions, directory, ctx.clock)

        scheduler.add_job(
            _safe("persons.entra", reconcile_persons),
            IntervalTrigger(hours=24),
            id="persons.entra",
            next_run_time=datetime.now(UTC),
            **options,
        )

    async def cleanup() -> None:
        await asyncio.to_thread(
            run_cleanup, ctx.sessions, ctx.clock, ctx.config.cleanup, ctx.settings.pdf_dir
        )

    scheduler.add_job(_safe("cleanup", cleanup), IntervalTrigger(hours=1), id="cleanup", **options)
    return scheduler
