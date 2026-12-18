"""Outbox (SPEC §7): PDF, SharePoint upload and mail as resumable, idempotent steps.

Each step reads what it needs in a short transaction, does its I/O without holding the database,
and records the outcome in a second transaction. A crash between two steps is picked up by
``run_due``; a crash after sending a mail but before recording it is the one window in which a
mail could go out twice (SMTP and ``sendMail`` have no idempotency key).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import timedelta
from pathlib import Path
from typing import Protocol as TypingProtocol

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.clock import Clock
from app.db.models import Protocol
from app.db.session import SessionFactory, session_scope
from app.integrations.assetit import AssetITError
from app.integrations.graph import GraphError
from app.integrations.mail import MailError, MailMessage, MailTransport
from app.logging_setup import log_event
from app.services.audit import SYSTEM, write_audit
from app.services.notifications import build_alert_mail, build_protocol_mail
from app.services.pdf import local_pdf_path, render_and_store_pdf, transliterate
from app.services.people import protocol_name_parts
from app.services.protocols import Status, transition
from app.settings import AppConfig, Texts

log = logging.getLogger(__name__)

_IN_PROGRESS = (Status.SIGNED, Status.PDF_CREATED, Status.UPLOADED, Status.MAILED)
_FAILED = (Status.FAILED_UPLOAD, Status.FAILED_MAIL)
# States that can carry a retry schedule: the failed ones, plus the two steps that have no
# failed status of their own (PDF creation and the final MAILED -> DONE).
_RETRYABLE = (*_FAILED, Status.SIGNED, Status.MAILED)
_FAILURE_STATUS = {
    Status.PDF_CREATED: Status.FAILED_UPLOAD,
    Status.FAILED_UPLOAD: Status.FAILED_UPLOAD,
    Status.UPLOADED: Status.FAILED_MAIL,
    Status.FAILED_MAIL: Status.FAILED_MAIL,
}
_SAFE_ERRORS = (GraphError, MailError, AssetITError)  # messages built by us, without payloads


class Uploader(TypingProtocol):
    async def upload(self, folder: str, filename: str, content: bytes) -> str:
        """Store the file and return its web URL."""
        ...


class DryRunUploader:
    """Dev only (``SHAREPOINT_DRY_RUN=true``): pretends the upload worked."""

    async def upload(self, folder: str, filename: str, content: bytes) -> str:
        log_event(log, "sharepoint.dry_run", size=len(content))
        return f"https://sharepoint.invalid/dry-run/{folder}/{filename}"


class _LocalPdfProblem(Exception):
    pass


def employee_folder(protocol: Protocol) -> str:
    """``{Nachname}_{Vorname}``, restricted to the same characters as the file name."""
    first, last = protocol_name_parts(protocol)
    parts = (transliterate(last)[:60] or "Person", transliterate(first)[:60])
    return "_".join(part for part in parts if part)


def _summary(exc: BaseException) -> str:
    name = type(exc).__name__
    return f"{name}: {exc}"[:500] if isinstance(exc, _SAFE_ERRORS) else name


class Outbox:
    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        uploader: Uploader,
        mailer: MailTransport,
        clock: Clock,
        config: AppConfig,
        texts: Texts,
        pdf_dir: Path,
        admin_url: str,
        config_dir: Path | None = None,
    ) -> None:
        self._sessions = session_factory
        self._uploader = uploader
        self._mailer = mailer
        self._clock = clock
        self._config = config
        self._texts = texts
        self._pdf_dir = pdf_dir
        self._admin_url = admin_url
        self._config_dir = config_dir
        self._lock = asyncio.Lock()  # one protocol step at a time, process-wide
        self._tasks: set[asyncio.Task[Status]] = set()

    # -- public --------------------------------------------------------------------------------

    async def process(self, protocol_id: int) -> Status:
        """Run every remaining step of one protocol; stops at the first failure."""
        async with self._lock:
            return await self._advance(protocol_id)

    def kick(self, protocol_id: int) -> None:
        """Start processing in the background (right after signing)."""
        task = asyncio.get_running_loop().create_task(self._guarded(protocol_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def wait_idle(self) -> None:
        """Wait for background processing started by ``kick`` (shutdown, tests)."""
        while self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def run_due(self) -> int:
        """Retry job: everything that is in progress or whose retry time has come."""
        now = self._clock.now()
        with session_scope(self._sessions) as session:
            due = session.scalars(
                select(Protocol.id)
                .where(
                    or_(
                        # Fresh or interrupted work. A failed status without a schedule should
                        # not exist; if it ever does, it must not be stuck.
                        Protocol.status.in_((*_IN_PROGRESS, *_FAILED))
                        & Protocol.failed_since.is_(None),
                        Protocol.status.in_(_RETRYABLE)
                        & Protocol.next_retry_at.is_not(None)
                        & (Protocol.next_retry_at <= now),
                    )
                )
                .order_by(Protocol.id)
            ).all()
            unalerted = session.scalars(
                select(Protocol.id).where(
                    Protocol.failed_since.is_not(None),
                    Protocol.next_retry_at.is_(None),
                    Protocol.alert_sent_at.is_(None),
                    Protocol.status.in_(_RETRYABLE),
                )
            ).all()
        for protocol_id in due:
            try:
                await self.process(protocol_id)
            except Exception as exc:  # one broken protocol must not stop the others
                log_event(
                    log,
                    "outbox.unexpected",
                    logging.ERROR,
                    protocol_id=protocol_id,
                    error=_summary(exc),
                )
        for protocol_id in unalerted:
            async with self._lock:
                await self._alert(protocol_id)
        return len(due)

    async def retry_now(self, protocol_id: int, actor: str = SYSTEM) -> Status:
        """Admin button "Erneut versuchen": start a fresh retry cycle immediately."""
        async with self._lock:
            with session_scope(self._sessions) as session:
                protocol = session.get(Protocol, protocol_id)
                if protocol is None or protocol.status in (Status.DRAFT, Status.DONE):
                    return Status(protocol.status) if protocol else Status.DRAFT
                protocol.retry_count = 0
                protocol.alert_sent_at = None
                if protocol.failed_since is not None or protocol.status in _FAILED:
                    # A new 24 h window that is due right now: if this attempt dies half-way,
                    # the retry job still picks the protocol up and the admin page still lists it.
                    protocol.failed_since = self._clock.now()
                    protocol.next_retry_at = self._clock.now()
                write_audit(session, self._clock, actor, "retry_requested", protocol_id)
            return await self._advance(protocol_id)

    # -- steps ---------------------------------------------------------------------------------

    async def _guarded(self, protocol_id: int) -> Status:
        try:
            return await self.process(protocol_id)
        except Exception:
            log.exception("outbox.unexpected", extra={"event": "outbox.unexpected"})
            return Status.SIGNED

    async def _advance(self, protocol_id: int) -> Status:
        while True:
            status = self._status(protocol_id)
            try:
                if status == Status.SIGNED:
                    ok = await self._create_pdf(protocol_id)
                elif status in (Status.PDF_CREATED, Status.FAILED_UPLOAD):
                    ok = await self._upload(protocol_id)
                elif status in (Status.UPLOADED, Status.FAILED_MAIL):
                    ok = await self._mail(protocol_id)
                elif status == Status.MAILED:
                    with session_scope(self._sessions) as session:
                        transition(self._get(session, protocol_id), Status.DONE)
                    ok = True
                else:
                    return status
            except Exception as exc:
                # Anything the steps did not expect (unreadable file, full disk, ...): record it
                # like any other failure so that it is retried, listed and eventually alerted.
                await self._fail(protocol_id, _FAILURE_STATUS.get(status), exc)
                ok = False
            if not ok:
                return self._status(protocol_id)

    def _status(self, protocol_id: int) -> Status:
        with session_scope(self._sessions) as session:
            protocol = session.get(Protocol, protocol_id)
            return Status(protocol.status) if protocol else Status.DRAFT

    @staticmethod
    def _get(session: Session, protocol_id: int) -> Protocol:
        protocol = session.get(Protocol, protocol_id)
        if protocol is None:
            raise LookupError(f"protocol {protocol_id} not found")
        return protocol

    def _create_pdf_blocking(self, protocol_id: int) -> None:
        def stored(session: Session, protocol: Protocol) -> None:
            self._clear_failure(protocol)
            write_audit(session, self._clock, SYSTEM, "pdf_created", protocol_id)

        render_and_store_pdf(
            self._sessions,
            protocol_id,
            pdf_dir=self._pdf_dir,
            config=self._config,
            texts=self._texts,
            config_dir=self._config_dir,
            on_stored=stored,
        )

    async def _create_pdf(self, protocol_id: int) -> bool:
        try:
            await asyncio.to_thread(self._create_pdf_blocking, protocol_id)
        except Exception as exc:
            await self._fail(protocol_id, None, exc)
            return False
        log_event(log, "protocol.pdf_created", protocol_id=protocol_id)
        return True

    def _read_pdf(self, protocol: Protocol) -> bytes:
        path = local_pdf_path(self._pdf_dir, protocol)
        if path is None:
            raise _LocalPdfProblem("Lokales PDF fehlt")
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != protocol.pdf_sha256:
            raise _LocalPdfProblem("Lokales PDF stimmt nicht mit dem gespeicherten Hash überein")
        return content

    async def _upload(self, protocol_id: int) -> bool:
        with session_scope(self._sessions) as session:
            protocol = self._get(session, protocol_id)
            folder = employee_folder(protocol)
            filename = protocol.pdf_path or ""
            try:
                content = self._read_pdf(protocol)
            except _LocalPdfProblem as problem:
                content, local_problem = b"", str(problem)
            else:
                local_problem = ""
        if local_problem:
            await self._fail(protocol_id, Status.FAILED_UPLOAD, None, local_problem, permanent=True)
            return False
        try:
            web_url = await self._uploader.upload(folder, filename, content)
        except Exception as exc:
            await self._fail(protocol_id, Status.FAILED_UPLOAD, exc)
            return False
        with session_scope(self._sessions) as session:
            protocol = self._get(session, protocol_id)
            transition(protocol, Status.UPLOADED)
            protocol.sharepoint_url = web_url
            protocol.uploaded_at = self._clock.now()
            self._clear_failure(protocol)
            write_audit(session, self._clock, SYSTEM, "uploaded", protocol_id)
        log_event(log, "protocol.uploaded", protocol_id=protocol_id)
        return True

    async def _mail(self, protocol_id: int) -> bool:
        message: MailMessage | None = None
        local_problem = ""
        with session_scope(self._sessions) as session:
            protocol = self._get(session, protocol_id)
            if protocol.mail_sent_at is None:  # idempotency: never send twice
                try:
                    content = self._read_pdf(protocol)
                except _LocalPdfProblem as problem:
                    local_problem = str(problem)
                else:
                    message = build_protocol_mail(
                        protocol, content, protocol.pdf_path or "protokoll.pdf", self._config
                    )
        if local_problem:
            await self._fail(protocol_id, Status.FAILED_MAIL, None, local_problem, permanent=True)
            return False
        if message is not None:
            try:
                await self._mailer.send(message)
            except Exception as exc:
                await self._fail(protocol_id, Status.FAILED_MAIL, exc)
                return False
        with session_scope(self._sessions) as session:
            protocol = self._get(session, protocol_id)
            if protocol.mail_sent_at is None:
                protocol.mail_sent_at = self._clock.now()
                write_audit(session, self._clock, SYSTEM, "mailed", protocol_id)
            transition(protocol, Status.MAILED)
            self._clear_failure(protocol)
        log_event(log, "protocol.mailed", protocol_id=protocol_id)
        return True

    # -- failure handling ----------------------------------------------------------------------

    @staticmethod
    def _clear_failure(protocol: Protocol) -> None:
        protocol.retry_count = 0
        protocol.last_error = None
        protocol.next_retry_at = None
        protocol.failed_since = None
        protocol.alert_sent_at = None

    def _backoff(self, retry_count: int) -> timedelta:
        outbox = self._config.outbox
        minutes = min(
            outbox.retry_interval_minutes * 2 ** max(retry_count - 1, 0), outbox.max_backoff_minutes
        )
        return timedelta(minutes=minutes)

    async def _fail(
        self,
        protocol_id: int,
        target: Status | None,
        exc: BaseException | None,
        message: str = "",
        *,
        permanent: bool = False,
    ) -> None:
        now = self._clock.now()
        error = message or (_summary(exc) if exc else "Fehler")
        with session_scope(self._sessions) as session:
            protocol = self._get(session, protocol_id)
            if target is not None:
                transition(protocol, target)
            protocol.retry_count += 1
            protocol.last_error = error
            protocol.failed_since = protocol.failed_since or now
            give_up_after = timedelta(hours=self._config.outbox.give_up_after_hours)
            gave_up = permanent or now - protocol.failed_since >= give_up_after
            protocol.next_retry_at = None if gave_up else now + self._backoff(protocol.retry_count)
            if gave_up:
                write_audit(session, self._clock, SYSTEM, "gave_up", protocol_id, error=error)
            number, status, attempt = protocol.number, protocol.status, protocol.retry_count
        log_event(
            log,
            "outbox.step_failed",
            logging.ERROR if gave_up else logging.WARNING,
            protocol_id=protocol_id,
            number=number,
            status=status,
            attempt=attempt,
            error=error,
            gave_up=gave_up,
        )
        if gave_up:
            await self._alert(protocol_id)

    async def _alert(self, protocol_id: int) -> None:
        with session_scope(self._sessions) as session:
            protocol = self._get(session, protocol_id)
            if protocol.alert_sent_at is not None:
                return
            message = build_alert_mail(protocol, self._config, self._admin_url)
        try:
            await self._mailer.send(message)
        except Exception as exc:
            log_event(
                log,
                "outbox.alert_failed",
                logging.ERROR,
                protocol_id=protocol_id,
                error=_summary(exc),
            )
            return
        with session_scope(self._sessions) as session:
            self._get(session, protocol_id).alert_sent_at = self._clock.now()
        log_event(log, "outbox.alert_sent", logging.ERROR, protocol_id=protocol_id)
