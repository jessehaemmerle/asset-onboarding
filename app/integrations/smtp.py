"""SMTP transport for the internal relay (SPEC §6.4, fallback for the hybrid environment)."""

from __future__ import annotations

import asyncio
import smtplib
import ssl
from collections.abc import Callable
from email.message import EmailMessage
from email.utils import make_msgid

from app.integrations.mail import MailError, MailMessage


def _header(value: str) -> str:
    return " ".join(value.replace("\r", " ").replace("\n", " ").split())


def build_mime(message: MailMessage, sender: str) -> EmailMessage:
    mime = EmailMessage()
    mime["Subject"] = _header(message.subject)
    mime["From"] = _header(sender)
    mime["To"] = ", ".join(_header(a) for a in message.to)
    if message.cc:
        mime["Cc"] = ", ".join(_header(a) for a in message.cc)
    mime["Message-ID"] = make_msgid(domain=sender.rpartition("@")[2] or None)
    mime.set_content("Diese Nachricht ist im HTML-Format. Das Protokoll liegt als PDF bei.")
    mime.add_alternative(message.html, subtype="html")
    for attachment in message.attachments:
        maintype, _, subtype = attachment.mime_type.partition("/")
        mime.add_attachment(
            attachment.content, maintype=maintype, subtype=subtype, filename=attachment.filename
        )
    return mime


class SmtpMailTransport:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        sender: str,
        starttls: bool = False,
        username: str | None = None,
        password: str | None = None,
        timeout: float = 30.0,
        smtp_factory: Callable[..., smtplib.SMTP] = smtplib.SMTP,
    ) -> None:
        self._host = host
        self._port = port
        self._sender = sender
        self._starttls = starttls
        self._username = username
        self._password = password
        self._timeout = timeout
        self._factory = smtp_factory

    def _send_blocking(self, message: MailMessage) -> None:
        mime = build_mime(message, self._sender)
        with self._factory(self._host, self._port, timeout=self._timeout) as smtp:
            if self._starttls:
                smtp.starttls(context=ssl.create_default_context())
            if self._username and self._password:
                smtp.login(self._username, self._password)
            smtp.send_message(mime, from_addr=self._sender, to_addrs=[*message.to, *message.cc])

    async def send(self, message: MailMessage) -> None:
        try:
            await asyncio.to_thread(self._send_blocking, message)
        except smtplib.SMTPResponseException as exc:
            raise MailError(f"SMTP failed: {type(exc).__name__}", exc.smtp_code) from exc
        except (smtplib.SMTPException, OSError) as exc:
            raise MailError(f"SMTP failed: {type(exc).__name__}") from exc
