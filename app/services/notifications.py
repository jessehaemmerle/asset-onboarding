"""Mail content (SPEC §6.4): the info mail per protocol and the alert after failed retries."""

from __future__ import annotations

from functools import lru_cache

from jinja2 import Environment

from app.db.models import Protocol
from app.integrations.graph import MAX_ATTACHMENT_BYTES
from app.integrations.mail import Attachment, MailMessage
from app.services.people import protocol_name_parts
from app.services.protocols import (
    TYPE_LABELS,
    Direction,
    ProtocolType,
    ReturnStatus,
    Status,
    accessories_of,
)
from app.settings import AppConfig
from app.templating import build_environment


@lru_cache(maxsize=4)
def _environment(timezone: str) -> Environment:
    return build_environment(timezone)


def _one_line(text: str) -> str:
    return " ".join(text.split())


def build_protocol_mail(
    protocol: Protocol, pdf: bytes, filename: str, config: AppConfig
) -> MailMessage:
    ptype = ProtocolType(protocol.type)
    items = list(protocol.items)
    returned = [i for i in items if i.return_status == ReturnStatus.RETURNED]
    attached = len(pdf) <= MAX_ATTACHMENT_BYTES
    first, last = protocol_name_parts(protocol)
    html = (
        _environment(config.timezone)
        .get_template("mail/protocol.html")
        .render(
            protocol=protocol,
            issued=[i for i in items if i.direction == Direction.OUT],
            returned=returned,
            missing=[i for i in items if i.return_status == ReturnStatus.MISSING],
            accessories=accessories_of(protocol),
            # The app documents, AssetIT is changed by hand afterwards (SPEC §3, rule 4).
            checkin=returned if config.checkin_reminder_enabled else [],
            attached=attached,
        )
    )
    cc: tuple[str, ...] = ()
    if config.send_copy_to_employee and protocol.employee_email:
        cc = (protocol.employee_email,)
    return MailMessage(
        subject=_one_line(
            f"[Geräteübergabe] {TYPE_LABELS[ptype]} – {first} {last} – {protocol.number}"
        ),
        html=html,
        to=tuple(config.mail_recipients.get(ptype.value, [])),
        cc=cc,
        attachments=(Attachment(filename, pdf),) if attached else (),
    )


def build_alert_mail(protocol: Protocol, config: AppConfig, admin_url: str) -> MailMessage:
    step = {
        Status.SIGNED: "Die PDF-Erzeugung",
        Status.FAILED_UPLOAD: "Der SharePoint-Upload",
    }.get(Status(protocol.status), "Der Mailversand")
    html = (
        _environment(config.timezone)
        .get_template("mail/alert.html")
        .render(
            protocol=protocol,
            step=step,
            hours=config.outbox.give_up_after_hours,
            admin_url=admin_url,
        )
    )
    return MailMessage(
        subject=_one_line(f"[Geräteübergabe] ALARM – {protocol.number}: {step} schlägt fehl"),
        html=html,
        to=tuple(config.alert_recipients),
    )
