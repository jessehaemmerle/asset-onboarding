from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from app.db.models import AuditLog, Protocol
from app.db.session import SessionFactory, session_scope
from app.integrations.graph import GraphClient, GraphError, SharePointUploader
from app.integrations.mail import MailError, MailMessage
from app.services.outbox import Outbox
from app.services.pdf import pdf_filename
from app.services.protocols import ProtocolType, Status
from tests.conftest import FakeClock
from tests.factories import CONFIG, TEXTS, make_signed

WEB_URL = "https://contoso.sharepoint.com/sites/it/protokoll.pdf"


class FakeUploader:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, bytes]] = []
        self.failures: list[Exception] = []

    async def upload(self, folder: str, filename: str, content: bytes) -> str:
        self.calls.append((folder, filename, content))
        await asyncio.sleep(0)
        if self.failures:
            raise self.failures.pop(0)
        return WEB_URL


class FakeMailer:
    def __init__(self) -> None:
        self.sent: list[MailMessage] = []
        self.failures: list[Exception] = []
        self.always_fail = False

    async def send(self, message: MailMessage) -> None:
        await asyncio.sleep(0)
        if self.always_fail:
            raise MailError("SMTP failed: ConnectionRefusedError")
        if self.failures:
            raise self.failures.pop(0)
        self.sent.append(message)

    @property
    def protocol_mails(self) -> list[MailMessage]:
        return [m for m in self.sent if "ALARM" not in m.subject]

    @property
    def alerts(self) -> list[MailMessage]:
        return [m for m in self.sent if "ALARM" in m.subject]


class Env:
    def __init__(self, session_factory: SessionFactory, clock: FakeClock, tmp_path: Path) -> None:
        self.sessions = session_factory
        self.clock = clock
        self.pdf_dir = tmp_path / "pdf"
        self.uploader = FakeUploader()
        self.mailer = FakeMailer()
        self.outbox = self.build()

    def build(self, uploader: Any = None) -> Outbox:
        return Outbox(
            self.sessions,
            uploader=uploader or self.uploader,
            mailer=self.mailer,
            clock=self.clock,
            config=CONFIG,
            texts=TEXTS,
            pdf_dir=self.pdf_dir,
            admin_url="https://uebergabe.example.test/admin",
        )

    def signed(self, ptype: ProtocolType = ProtocolType.SWAP) -> int:
        with session_scope(self.sessions) as session:
            return make_signed(session, self.clock, ptype).id

    def with_pdf(self, ptype: ProtocolType = ProtocolType.SWAP) -> int:
        """A protocol in PDF_CREATED with a small stand-in file (skips the slow rendering)."""
        with session_scope(self.sessions) as session:
            protocol = make_signed(session, self.clock, ptype)
            self.pdf_dir.mkdir(parents=True, exist_ok=True)
            name = pdf_filename(protocol)
            (self.pdf_dir / name).write_bytes(b"%PDF-stand-in")
            protocol.status = Status.PDF_CREATED
            protocol.pdf_path = name
            protocol.pdf_sha256 = hashlib.sha256(b"%PDF-stand-in").hexdigest()
            protocol.signature_png = None
            return protocol.id

    def get(self, protocol_id: int) -> Protocol:
        with session_scope(self.sessions) as session:
            protocol = session.get(Protocol, protocol_id)
            assert protocol is not None
            return protocol

    def audit_actions(self, protocol_id: int) -> list[str]:
        with session_scope(self.sessions) as session:
            rows = session.query(AuditLog).filter_by(protocol_id=protocol_id).order_by(AuditLog.id)
            return [row.action for row in rows]


@pytest.fixture
def env(session_factory: SessionFactory, clock: FakeClock, tmp_path: Path) -> Env:
    return Env(session_factory, clock, tmp_path)


async def test_signed_protocol_runs_through_to_done(env: Env) -> None:
    protocol_id = env.signed()

    status = await env.outbox.process(protocol_id)

    protocol = env.get(protocol_id)
    assert status == Status.DONE
    assert protocol.status == Status.DONE
    assert protocol.signature_png is None
    assert protocol.sharepoint_url == WEB_URL
    assert protocol.uploaded_at == env.clock.now()
    assert protocol.mail_sent_at == env.clock.now()
    assert (protocol.retry_count, protocol.last_error, protocol.next_retry_at) == (0, None, None)
    folder, filename, content = env.uploader.calls[0]
    assert folder == "Oesterreicher_Juergen"
    assert filename == "2026-12-18_Tausch_Oesterreicher_Juergen_UEB-2026-0001.pdf"
    assert content.startswith(b"%PDF")
    assert hashlib.sha256(content).hexdigest() == protocol.pdf_sha256
    mail = env.mailer.protocol_mails[0]
    assert mail.attachments[0].content == content
    assert WEB_URL in mail.html
    assert env.audit_actions(protocol_id) == ["pdf_created", "uploaded", "mailed"]


async def test_upload_failure_schedules_a_retry_and_sends_no_mail(env: Env) -> None:
    protocol_id = env.with_pdf()
    env.uploader.failures = [GraphError("upload", 503, "serviceNotAvailable")]

    status = await env.outbox.process(protocol_id)

    protocol = env.get(protocol_id)
    assert status == Status.FAILED_UPLOAD
    assert protocol.retry_count == 1
    assert protocol.last_error == "GraphError: Graph upload failed: HTTP 503 (serviceNotAvailable)"
    assert protocol.next_retry_at is not None
    assert (protocol.next_retry_at - env.clock.now()).total_seconds() == 5 * 60
    assert protocol.failed_since == env.clock.now()
    assert env.mailer.sent == []


async def test_retry_job_waits_for_the_due_time_then_succeeds(env: Env) -> None:
    protocol_id = env.with_pdf()
    env.uploader.failures = [GraphError("upload", 503)]
    await env.outbox.process(protocol_id)

    env.clock.advance(minutes=4)
    assert await env.outbox.run_due() == 0
    assert len(env.uploader.calls) == 1

    env.clock.advance(minutes=1)
    assert await env.outbox.run_due() == 1

    protocol = env.get(protocol_id)
    assert protocol.status == Status.DONE
    assert (protocol.retry_count, protocol.failed_since, protocol.last_error) == (0, None, None)
    assert len(env.uploader.calls) == 2
    assert len(env.mailer.protocol_mails) == 1


async def test_backoff_doubles_up_to_the_cap(env: Env) -> None:
    protocol_id = env.with_pdf()
    env.uploader.failures = [GraphError("upload", 503) for _ in range(7)]
    delays = []

    for _ in range(7):
        await env.outbox.retry_now(protocol_id) if not delays else await env.outbox.run_due()
        protocol = env.get(protocol_id)
        assert protocol.next_retry_at is not None
        delay = (protocol.next_retry_at - env.clock.now()).total_seconds() / 60
        delays.append(delay)
        env.clock.advance(minutes=delay)

    assert delays == [5, 10, 20, 40, 60, 60, 60]


async def test_mail_failure_does_not_repeat_the_upload(env: Env) -> None:
    protocol_id = env.with_pdf()
    env.mailer.failures = [MailError("SMTP failed: SMTPDataError", 552)]

    assert await env.outbox.process(protocol_id) == Status.FAILED_MAIL
    protocol = env.get(protocol_id)
    assert protocol.sharepoint_url == WEB_URL
    assert protocol.last_error == "MailError: SMTP failed: SMTPDataError"

    env.clock.advance(minutes=5)
    await env.outbox.run_due()

    assert env.get(protocol_id).status == Status.DONE
    assert len(env.uploader.calls) == 1
    assert len(env.mailer.protocol_mails) == 1


async def test_no_second_mail_after_a_restart_between_send_and_status_change(env: Env) -> None:
    protocol_id = env.with_pdf()
    await env.outbox.process(protocol_id)
    with session_scope(env.sessions) as session:  # crash right after the mail went out
        protocol = session.get(Protocol, protocol_id)
        assert protocol is not None
        protocol.status = Status.UPLOADED

    restarted = env.build()
    assert await restarted.run_due() == 1

    assert env.get(protocol_id).status == Status.DONE
    assert len(env.mailer.protocol_mails) == 1
    assert len(env.uploader.calls) == 1


async def test_restart_picks_up_protocols_stuck_in_progress(env: Env) -> None:
    signed, with_pdf = env.signed(ProtocolType.ADD), env.with_pdf(ProtocolType.OFFBOARDING)

    assert await env.build().run_due() == 2

    assert env.get(signed).status == Status.DONE
    assert env.get(with_pdf).status == Status.DONE


async def test_alarm_after_24_hours_then_no_more_automatic_retries(env: Env) -> None:
    protocol_id = env.with_pdf()
    env.uploader.failures = [GraphError("upload", 503) for _ in range(100)]
    await env.outbox.process(protocol_id)

    for _ in range(40):  # 40 hours of hourly retries at most
        env.clock.advance(minutes=60)
        await env.outbox.run_due()

    protocol = env.get(protocol_id)
    assert protocol.status == Status.FAILED_UPLOAD
    assert protocol.next_retry_at is None
    assert protocol.alert_sent_at is not None
    assert len(env.mailer.alerts) == 1
    assert "UEB-2026-0001" in env.mailer.alerts[0].subject
    assert env.mailer.alerts[0].to == tuple(CONFIG.alert_recipients)
    hours_tried = (protocol.alert_sent_at - protocol.failed_since).total_seconds() / 3600
    assert 24 <= hours_tried < 25.5
    attempts = len(env.uploader.calls)

    env.clock.advance(hours=48)
    assert await env.outbox.run_due() == 0
    assert len(env.uploader.calls) == attempts
    assert len(env.mailer.alerts) == 1


async def test_manual_retry_after_the_alarm_restarts_the_cycle(env: Env) -> None:
    protocol_id = env.with_pdf()
    env.uploader.failures = [GraphError("upload", 503) for _ in range(100)]
    await env.outbox.process(protocol_id)
    for _ in range(30):
        env.clock.advance(minutes=60)
        await env.outbox.run_due()
    env.uploader.failures = []

    status = await env.outbox.retry_now(protocol_id, actor="ida.it@example.test")

    protocol = env.get(protocol_id)
    assert status == Status.DONE
    assert (protocol.retry_count, protocol.failed_since, protocol.alert_sent_at) == (0, None, None)
    assert "retry_requested" in env.audit_actions(protocol_id)


async def test_alarm_is_retried_until_it_could_be_sent(env: Env) -> None:
    protocol_id = env.with_pdf()
    env.mailer.always_fail = True
    await env.outbox.process(protocol_id)
    for _ in range(30):
        env.clock.advance(minutes=60)
        await env.outbox.run_due()
    assert env.get(protocol_id).next_retry_at is None
    assert env.get(protocol_id).alert_sent_at is None

    env.mailer.always_fail = False
    env.clock.advance(minutes=5)
    await env.outbox.run_due()

    assert len(env.mailer.alerts) == 1
    assert env.get(protocol_id).alert_sent_at is not None
    assert (
        env.mailer.protocol_mails == []
    )  # the protocol mail itself still waits for a manual retry


async def test_missing_local_pdf_fails_and_alerts_immediately(env: Env) -> None:
    protocol_id = env.with_pdf()
    for file in env.pdf_dir.iterdir():
        file.unlink()

    status = await env.outbox.process(protocol_id)

    protocol = env.get(protocol_id)
    assert status == Status.FAILED_UPLOAD
    assert protocol.next_retry_at is None
    assert "PDF" in (protocol.last_error or "")
    assert len(env.mailer.alerts) == 1
    assert env.uploader.calls == []


async def test_concurrent_processing_uploads_and_mails_once(env: Env) -> None:
    protocol_id = env.with_pdf()

    await asyncio.gather(*(env.outbox.process(protocol_id) for _ in range(4)), env.outbox.run_due())

    assert len(env.uploader.calls) == 1
    assert len(env.mailer.protocol_mails) == 1
    assert env.get(protocol_id).status == Status.DONE


async def test_drafts_and_finished_protocols_are_left_alone(env: Env) -> None:
    from tests.factories import make_draft

    with session_scope(env.sessions) as session:
        draft_id = make_draft(session, env.clock, ProtocolType.ADD).id

    assert await env.outbox.process(draft_id) == Status.DRAFT
    assert await env.outbox.run_due() == 0
    assert env.uploader.calls == []


async def test_unexpected_errors_are_recorded_without_their_message(env: Env) -> None:
    protocol_id = env.with_pdf()
    env.uploader.failures = [RuntimeError("leaked detail: juergen@example.test")]

    await env.outbox.process(protocol_id)

    assert env.get(protocol_id).last_error == "RuntimeError"


@respx.mock
async def test_graph_outage_then_recovery_end_to_end(env: Env) -> None:
    """M4 DoD: mocked Graph with a failure so that the retry kicks in."""
    drive = "https://graph.microsoft.com/v1.0/sites/site-id/drives/drive-id"
    respx.post(f"{drive}/root/children").respond(409, json={"error": {"code": "nameAlreadyExists"}})
    respx.post(f"{drive}/root:/Geraeteuebergabe:/children").respond(201, json={})
    put = respx.put(url__startswith=f"{drive}/root:/Geraeteuebergabe/Oesterreicher_Juergen/").mock(
        side_effect=[
            httpx.Response(503, json={"error": {"code": "serviceNotAvailable"}}),
            httpx.Response(201, json={"webUrl": WEB_URL}),
        ]
    )

    class Token:
        async def token(self) -> str:
            return "t"

    async with httpx.AsyncClient(base_url="https://graph.microsoft.com/v1.0") as http:
        uploader = SharePointUploader(
            GraphClient(http, Token()), "site-id", "drive-id", "Geraeteuebergabe"
        )
        outbox = env.build(uploader=uploader)
        protocol_id = env.with_pdf()

        assert await outbox.process(protocol_id) == Status.FAILED_UPLOAD
        env.clock.advance(minutes=5)
        assert await outbox.run_due() == 1

    assert put.call_count == 2
    assert env.get(protocol_id).status == Status.DONE
    assert env.get(protocol_id).sharepoint_url == WEB_URL
    assert len(env.mailer.protocol_mails) == 1


async def test_manual_retry_stays_recoverable_if_the_process_dies_mid_attempt(env: Env) -> None:
    protocol_id = env.with_pdf()
    env.uploader.failures = [GraphError("upload", 503)]
    await env.outbox.process(protocol_id)
    seen: dict[str, Any] = {}

    class Dying:
        async def upload(self, folder: str, filename: str, content: bytes) -> str:
            protocol = env.get(protocol_id)
            seen.update(failed_since=protocol.failed_since, next_retry_at=protocol.next_retry_at)
            raise asyncio.CancelledError  # the process is killed during the Graph call

    with pytest.raises(asyncio.CancelledError):
        await env.build(uploader=Dying()).retry_now(protocol_id)

    assert seen["failed_since"] is not None
    assert seen["next_retry_at"] is not None
    assert await env.build().run_due() == 1  # the restarted app picks it up again
    assert env.get(protocol_id).status == Status.DONE


async def test_failed_protocol_without_schedule_is_still_picked_up(env: Env) -> None:
    """Defence in depth: such a row should not exist, but it must never be stuck."""
    protocol_id = env.with_pdf()
    with session_scope(env.sessions) as session:
        protocol = session.get(Protocol, protocol_id)
        assert protocol is not None
        protocol.status = Status.FAILED_UPLOAD

    assert await env.outbox.run_due() == 1
    assert env.get(protocol_id).status == Status.DONE


async def test_one_broken_protocol_does_not_stop_the_others(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken, healthy = env.with_pdf(ProtocolType.ADD), env.with_pdf(ProtocolType.OFFBOARDING)
    real_read = Outbox._read_pdf

    def read(self: Outbox, protocol: Protocol) -> bytes:
        if protocol.id == broken:
            raise PermissionError("/data/pdf/secret-name.pdf")
        return real_read(self, protocol)

    monkeypatch.setattr(Outbox, "_read_pdf", read)

    assert await env.outbox.run_due() == 2

    assert env.get(healthy).status == Status.DONE
    failed = env.get(broken)
    assert failed.status == Status.FAILED_UPLOAD
    assert failed.last_error == "PermissionError"
    assert failed.next_retry_at is not None


async def test_failure_of_the_final_step_is_retried_too(env: Env) -> None:
    protocol_id = env.with_pdf()
    await env.outbox.process(protocol_id)
    with session_scope(env.sessions) as session:  # MAILED -> DONE could not be written
        protocol = session.get(Protocol, protocol_id)
        assert protocol is not None
        protocol.status = Status.MAILED
        protocol.failed_since = env.clock.now()
        protocol.next_retry_at = env.clock.now()
        protocol.retry_count = 1

    assert await env.outbox.run_due() == 1

    assert env.get(protocol_id).status == Status.DONE
    assert len(env.mailer.protocol_mails) == 1
