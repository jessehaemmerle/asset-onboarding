"""Everything a request handler needs, built once at start-up."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx
from authlib.integrations.starlette_client import OAuth
from fastapi import Request
from fastapi.responses import Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import Engine

from app.auth.oidc import build_oauth
from app.auth.pin import PinGuard, hash_pin
from app.auth.session import csrf_token, current_user
from app.clock import Clock, SystemClock
from app.db.session import SessionFactory, create_db_engine, create_session_factory, session_scope
from app.integrations.assetit import AssetITClient, RateLimiter
from app.integrations.graph import (
    GRAPH_BASE_URL,
    EntraDirectory,
    GraphClient,
    GraphMailTransport,
    MsalTokenProvider,
    SharePointUploader,
)
from app.integrations.mail import ConsoleMailTransport, MailTransport
from app.integrations.persons import (
    Directory,
    JiraPersonResolver,
    MappingPersonResolver,
    PersonResolver,
)
from app.integrations.smtp import SmtpMailTransport
from app.services.audit import write_audit
from app.services.outbox import DryRunUploader, Outbox, Uploader
from app.services.people import enrich_from_directory
from app.services.sync import SyncService
from app.settings import AppConfig, Settings, Texts, load_app_config, load_texts
from app.templating import build_environment

DEV_PIN = "000000"


@dataclass
class AppContext:
    settings: Settings
    config: AppConfig
    texts: Texts
    clock: Clock
    engine: Engine
    sessions: SessionFactory
    templates: Jinja2Templates
    resolver: PersonResolver
    outbox: Outbox
    pin_guard: PinGuard
    pin_hash: str
    sync: SyncService | None = None
    oauth: OAuth | None = None
    directory: Directory | None = None  # Entra reconciliation, if switched on
    closers: list[Callable[[], Awaitable[None]]] = field(default_factory=list)
    _tasks: set[asyncio.Task[object]] = field(default_factory=set)
    _directory_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def render(
        self, request: Request, name: str, status_code: int = 200, **context: Any
    ) -> Response:
        user = current_user(request)
        base = {
            "user": user,
            "csrf_token": csrf_token(request) if user else "",
            "dev_mode": self.settings.is_dev,
            "organization": self.config.organization,
            "step": 0,
        }
        return self.templates.TemplateResponse(
            request, name, {**base, **context}, status_code=status_code
        )

    def audit(
        self, actor: str, action: str, protocol_id: int | None = None, **details: Any
    ) -> None:
        with session_scope(self.sessions) as session:
            write_audit(session, self.clock, actor, action, protocol_id, **details)

    def spawn(self, work: Coroutine[Any, Any, object]) -> None:
        """Run something in the background and keep it alive until it is done."""
        task = asyncio.get_running_loop().create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def wait_background(self, grace_seconds: float | None = None) -> None:
        """Wait for background work; with a grace period, cancel what still runs after it."""
        if not self._tasks:
            return
        _, pending = await asyncio.wait(set(self._tasks), timeout=grace_seconds)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def reconcile_persons(
        self, account_ids: Sequence[str] | None = None, *, force: bool = False
    ) -> int:
        """Entra reconciliation (daily job, after saving, after an import).

        Bulk runs do not overlap. A single entry is looked up right away, so that saving a
        person never waits for an import that is still being completed.
        """
        if self.directory is None:
            return 0
        if account_ids is not None and len(account_ids) <= 1:
            return await enrich_from_directory(
                self.sessions, self.directory, self.clock, account_ids, force=force
            )
        async with self._directory_lock:
            return await enrich_from_directory(
                self.sessions, self.directory, self.clock, account_ids, force=force
            )

    async def aclose(self) -> None:
        await self.wait_background(grace_seconds=10)  # shutdown must not hang on a slow directory
        await self.outbox.wait_idle()  # let an upload or mail in flight finish
        for closer in self.closers:
            await closer()
        self.engine.dispose()


def get_ctx(request: Request) -> AppContext:
    ctx: AppContext = request.app.state.ctx
    return ctx


def _graph_client(settings: Settings, closers: list[Callable[[], Awaitable[None]]]) -> GraphClient:
    http = httpx.AsyncClient(base_url=GRAPH_BASE_URL, timeout=60.0)
    closers.append(http.aclose)
    tokens = MsalTokenProvider(
        tenant_id=settings.secret("graph_tenant_id"),
        client_id=settings.secret("graph_client_id"),
        client_secret=(
            settings.graph_client_secret.get_secret_value()
            if settings.graph_client_secret
            else None
        ),
        certificate_path=settings.graph_client_cert_path,
        certificate_thumbprint=settings.graph_client_cert_thumbprint,
    )
    return GraphClient(http, tokens)


def build_context(
    settings: Settings,
    *,
    clock: Clock | None = None,
    config: AppConfig | None = None,
    texts: Texts | None = None,
    uploader: Uploader | None = None,
    mailer: MailTransport | None = None,
    sync: SyncService | None = None,
    resolver: PersonResolver | None = None,
    directory: Directory | None = None,
) -> AppContext:
    """Wire the application. The keyword arguments let tests replace the outside world."""
    clock = clock or SystemClock()
    config = config or load_app_config(settings.config_dir)
    texts = texts or load_texts(settings.config_dir)
    engine = create_db_engine(settings.database_url)
    sessions = create_session_factory(engine)
    closers: list[Callable[[], Awaitable[None]]] = []
    graph: GraphClient | None = None

    def graph_client() -> GraphClient:
        nonlocal graph
        graph = graph or _graph_client(settings, closers)
        return graph

    if sync is None and settings.assetit_client_id and settings.assetit_client_secret:
        http = httpx.AsyncClient(base_url=settings.assetit_base_url, timeout=30.0)
        closers.append(http.aclose)
        client = AssetITClient(
            client_id=settings.assetit_client_id,
            client_secret=settings.assetit_client_secret.get_secret_value(),
            http=http,
            limiter=RateLimiter(
                config.sync.request_interval_seconds,
                clock,
                lock_path=settings.data_dir / "assetit.lock",
            ),
            clock=clock,
        )
        sync = SyncService(client, sessions, clock, config.sync)

    if resolver is None:
        if settings.person_resolver == "jira":
            jira = httpx.AsyncClient(
                base_url=settings.secret("jira_base_url"),
                auth=(settings.secret("jira_user_email"), settings.secret("jira_api_token")),
                timeout=30.0,
            )
            closers.append(jira.aclose)
            resolver = JiraPersonResolver(jira)
        else:
            resolver = MappingPersonResolver(sessions)

    if uploader is None:
        if settings.sharepoint_dry_run:
            uploader = DryRunUploader()
        else:
            uploader = SharePointUploader(
                graph_client(),
                settings.secret("sharepoint_site_id"),
                settings.secret("sharepoint_drive_id"),
                config.sharepoint.base_folder,
            )

    if mailer is None:
        if settings.mail_transport == "graph":
            mailer = GraphMailTransport(graph_client(), settings.secret("mail_sender"))
        elif settings.mail_transport == "smtp":
            mailer = SmtpMailTransport(
                host=settings.secret("smtp_host"),
                port=settings.smtp_port,
                sender=settings.secret("mail_sender"),
                starttls=bool(settings.smtp_starttls),
                username=settings.smtp_username,
                password=settings.smtp_password.get_secret_value()
                if settings.smtp_password
                else None,
            )
        else:
            mailer = ConsoleMailTransport()

    mode = config.persons.entra_enrichment
    if directory is None and mode != "off" and settings.graph_configured:
        directory = EntraDirectory(graph_client(), include_department=mode == "full")

    outbox = Outbox(
        sessions,
        uploader=uploader,
        mailer=mailer,
        clock=clock,
        config=config,
        texts=texts,
        pdf_dir=settings.pdf_dir,
        admin_url=settings.app_base_url.rstrip("/") + "/admin",
        config_dir=settings.config_dir,
    )
    if settings.it_pin_hash:
        pin_hash = settings.it_pin_hash.get_secret_value()
    else:  # only reachable with ENV=dev (prod requires IT_PIN_HASH)
        pin_hash = hash_pin(DEV_PIN)

    return AppContext(
        settings=settings,
        config=config,
        texts=texts,
        clock=clock,
        engine=engine,
        sessions=sessions,
        templates=Jinja2Templates(env=build_environment(config.timezone)),
        resolver=resolver,
        outbox=outbox,
        pin_guard=PinGuard(clock),
        pin_hash=pin_hash,
        sync=sync,
        oauth=build_oauth(settings),
        directory=directory,
        closers=closers,
    )
