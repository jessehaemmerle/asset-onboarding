from __future__ import annotations

from app.db.session import SessionFactory, session_scope
from app.services.notifications import build_alert_mail, build_protocol_mail
from app.services.protocols import ProtocolType, Status
from tests.conftest import FakeClock
from tests.factories import CONFIG, make_signed


def mail(session_factory: SessionFactory, clock: FakeClock, ptype: ProtocolType, **config: object):
    with session_scope(session_factory) as session:
        protocol = make_signed(session, clock, ptype)
        protocol.sharepoint_url = "https://contoso.sharepoint.com/sites/it/x.pdf"
        return build_protocol_mail(
            protocol, b"%PDF-1.7", "protokoll.pdf", CONFIG.model_copy(update=config)
        )


def test_subject_and_recipients_follow_the_protocol_type(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    message = mail(session_factory, clock, ProtocolType.SWAP)

    assert message.subject == "[Geräteübergabe] Gerätetausch – Jürgen Österreicher – UEB-2026-0001"
    assert message.to == tuple(CONFIG.mail_recipients["SWAP"])
    assert message.cc == ()
    assert [(a.filename, a.content) for a in message.attachments] == [
        ("protokoll.pdf", b"%PDF-1.7")
    ]


def test_employee_gets_a_copy_only_when_enabled(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    message = mail(session_factory, clock, ProtocolType.ADD, send_copy_to_employee=True)

    assert message.cc == ("juergen.oesterreicher@example.test",)


def test_swap_body_lists_both_directions_link_and_checkin_reminder(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    html = mail(session_factory, clock, ProtocolType.SWAP).html

    assert html.index("Ausgegeben") < html.index("MB-00001") < html.index("Zurückgenommen")
    assert "Ida IT" in html
    assert 'href="https://contoso.sharepoint.com/sites/it/x.pdf"' in html
    reminder = html[html.index("noch in AssetIT einchecken") :]
    assert "MB-00004" in reminder
    assert "MB-00001" not in reminder  # issued assets are checked out before the protocol
    assert "FEHLT" not in html


def test_offboarding_body_highlights_missing_assets(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    html = mail(session_factory, clock, ProtocolType.OFFBOARDING).html

    block = html[html.index("border:2px solid #a3261e") : html.index("Zubehör")]
    assert "FEHLT" in block
    assert "MB-00003" in block
    reminder = html[html.index("noch in AssetIT einchecken") :]
    assert "MB-00001" in reminder
    assert "MB-00002" in reminder
    assert "MB-00003" not in reminder  # missing devices cannot be checked in


def test_checkin_reminder_can_be_switched_off(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    html = mail(session_factory, clock, ProtocolType.SWAP, checkin_reminder_enabled=False).html

    assert "einchecken" not in html


def test_user_text_is_escaped_in_the_body(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    from app.services.protocols import Direction, DraftInput, ItemInput

    with session_scope(session_factory) as session:
        data = DraftInput([ItemInput(1, Direction.OUT, note="<script>x</script>")], [], "a\nb")
        protocol = make_signed(
            session, clock, ProtocolType.ONBOARDING, data=data, name="A <b>B</b>"
        )
        message = build_protocol_mail(protocol, b"x", "p.pdf", CONFIG)

    assert "<script>" not in message.html
    assert "&lt;script&gt;" in message.html
    assert "\n" not in message.subject


def test_oversized_pdf_is_linked_instead_of_attached(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    with session_scope(session_factory) as session:
        protocol = make_signed(session, clock, ProtocolType.ADD)
        message = build_protocol_mail(protocol, b"x" * (3 * 1024 * 1024 + 1), "p.pdf", CONFIG)

    assert message.attachments == ()
    assert "zu groß" in message.html


def test_alert_names_the_failing_step_and_links_to_admin(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    with session_scope(session_factory) as session:
        protocol = make_signed(session, clock, ProtocolType.ADD)
        protocol.status = Status.FAILED_UPLOAD
        protocol.last_error = "GraphError: HTTP 503"
        protocol.retry_count = 9
        message = build_alert_mail(protocol, CONFIG, "https://uebergabe.example.test/admin")

    assert message.to == tuple(CONFIG.alert_recipients)
    assert "ALARM" in message.subject
    assert "UEB-2026-0001" in message.subject
    assert "SharePoint-Upload" in message.html
    assert "GraphError: HTTP 503" in message.html
    assert 'href="https://uebergabe.example.test/admin"' in message.html
    assert "Jürgen" not in message.html  # the alarm needs no personal data


def test_alert_for_a_failing_pdf_does_not_claim_the_pdf_exists(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    with session_scope(session_factory) as session:
        protocol = make_signed(session, clock, ProtocolType.ADD)
        message = build_alert_mail(protocol, CONFIG, "https://uebergabe.example.test/admin")

    assert "PDF-Erzeugung" in message.subject
    assert "liegt lokal" not in message.html
    assert "Unterschrift ist in der Datenbank gesichert" in message.html


def test_subject_uses_the_stored_first_and_last_name(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    with session_scope(session_factory) as session:
        protocol = make_signed(session, clock, ProtocolType.ADD, name="Berg, Max van der")
        protocol.employee_given_name, protocol.employee_surname = "Max", "van der Berg"
        message = build_protocol_mail(protocol, b"x", "p.pdf", CONFIG)

    assert message.subject == "[Geräteübergabe] Gerät hinzufügen – Max van der Berg – UEB-2026-0001"
