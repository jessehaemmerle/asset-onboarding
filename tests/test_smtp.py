from __future__ import annotations

import smtplib
from email.message import EmailMessage
from typing import Any, ClassVar

import pytest

from app.integrations.mail import Attachment, MailError, MailMessage
from app.integrations.smtp import SmtpMailTransport, build_mime

MESSAGE = MailMessage(
    subject="[Geräteübergabe] Offboarding – Jürgen Österreicher – UEB-2026-0001",
    html="<p>Protokoll</p>",
    to=("it@example.test",),
    cc=("juergen@example.test",),
    attachments=(Attachment("protokoll.pdf", b"%PDF-1.7"),),
)


class FakeSmtp:
    instances: ClassVar[list[FakeSmtp]] = []
    fail_with: Exception | None = None

    def __init__(self, host: str, port: int, timeout: float) -> None:
        self.host, self.port = host, port
        self.calls: list[str] = []
        self.sent: list[tuple[EmailMessage, str, list[str]]] = []
        FakeSmtp.instances.append(self)

    def __enter__(self) -> FakeSmtp:
        return self

    def __exit__(self, *args: Any) -> None:
        self.calls.append("quit")

    def starttls(self, context: Any) -> None:
        self.calls.append("starttls")

    def login(self, username: str, password: str) -> None:
        self.calls.append(f"login:{username}")

    def send_message(self, mime: EmailMessage, from_addr: str, to_addrs: list[str]) -> None:
        if FakeSmtp.fail_with:
            raise FakeSmtp.fail_with
        self.sent.append((mime, from_addr, to_addrs))


@pytest.fixture(autouse=True)
def reset() -> None:
    FakeSmtp.instances = []
    FakeSmtp.fail_with = None


def test_mime_has_html_body_headers_and_pdf_attachment() -> None:
    mime = build_mime(MESSAGE, "it-uebergabe@example.test")

    assert mime["Subject"] == MESSAGE.subject
    assert mime["From"] == "it-uebergabe@example.test"
    assert mime["To"] == "it@example.test"
    assert mime["Cc"] == "juergen@example.test"
    html = mime.get_body(preferencelist=("html",))
    assert html is not None
    assert "<p>Protokoll</p>" in html.get_content()
    attachments = list(mime.iter_attachments())
    assert [(a.get_filename(), a.get_content_type()) for a in attachments] == [
        ("protokoll.pdf", "application/pdf")
    ]
    assert attachments[0].get_content() == b"%PDF-1.7"


def test_header_injection_is_neutralised() -> None:
    message = MailMessage("Betreff\r\nBcc: evil@example.test", "<p>x</p>", ("it@example.test",))

    mime = build_mime(message, "it-uebergabe@example.test")

    assert mime["Bcc"] is None
    assert "\n" not in mime["Subject"]


async def test_plain_relay_sends_to_all_recipients() -> None:
    transport = SmtpMailTransport(
        host="relay.example.test",
        port=25,
        sender="it-uebergabe@example.test",
        smtp_factory=FakeSmtp,  # type: ignore[arg-type]
    )

    await transport.send(MESSAGE)

    smtp = FakeSmtp.instances[0]
    assert (smtp.host, smtp.port) == ("relay.example.test", 25)
    assert smtp.calls == ["quit"]
    _, sender, recipients = smtp.sent[0]
    assert sender == "it-uebergabe@example.test"
    assert recipients == ["it@example.test", "juergen@example.test"]


async def test_starttls_and_login_when_configured() -> None:
    transport = SmtpMailTransport(
        host="relay.example.test",
        port=587,
        sender="it-uebergabe@example.test",
        starttls=True,
        username="svc",
        password="pw",
        smtp_factory=FakeSmtp,  # type: ignore[arg-type]
    )

    await transport.send(MESSAGE)

    assert FakeSmtp.instances[0].calls == ["starttls", "login:svc", "quit"]


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (smtplib.SMTPRecipientsRefused({"x@example.test": (550, b"no such user")}), None),
        (smtplib.SMTPDataError(552, b"quota exceeded for user"), 552),
        (ConnectionRefusedError("relay down"), None),
    ],
)
async def test_smtp_failures_become_mail_errors_without_details(
    error: Exception, status: int | None
) -> None:
    FakeSmtp.fail_with = error
    transport = SmtpMailTransport(
        host="relay.example.test",
        port=25,
        sender="it-uebergabe@example.test",
        smtp_factory=FakeSmtp,  # type: ignore[arg-type]
    )

    with pytest.raises(MailError) as excinfo:
        await transport.send(MESSAGE)

    assert excinfo.value.status_code == status
    assert "user" not in str(excinfo.value)
    assert "example.test" not in str(excinfo.value)
