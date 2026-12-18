"""Transport-independent mail message and the transport interface (SPEC §6.4)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol

from app.logging_setup import log_event

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Attachment:
    filename: str
    content: bytes
    mime_type: str = "application/pdf"


@dataclass(frozen=True)
class MailMessage:
    subject: str
    html: str
    to: tuple[str, ...]
    cc: tuple[str, ...] = ()
    attachments: tuple[Attachment, ...] = ()


class MailError(Exception):
    """Sending failed. Carries a status code at most, never addresses or bodies."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class MailTransport(Protocol):
    async def send(self, message: MailMessage) -> None: ...


class ConsoleMailTransport:
    """Dev only (``MAIL_TRANSPORT=console``): logs that a mail would be sent, without content."""

    def __init__(self) -> None:
        self.sent: list[MailMessage] = []

    async def send(self, message: MailMessage) -> None:
        self.sent.append(message)
        log_event(
            log,
            "mail.console",
            recipients=len(message.to) + len(message.cc),
            attachments=len(message.attachments),
        )
