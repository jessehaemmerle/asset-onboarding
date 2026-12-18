from __future__ import annotations

from pathlib import Path

from app.db.models import AuditLog, Protocol
from app.db.session import SessionFactory, session_scope
from app.services.cleanup import run_cleanup
from app.services.protocols import ProtocolType, Status
from app.settings import CleanupConfig
from tests.conftest import FakeClock
from tests.factories import make_draft, make_signed

CONFIG = CleanupConfig(local_pdf_retention_days=30, draft_max_age_hours=24)


def finished(
    session_factory: SessionFactory, clock: FakeClock, pdf_dir: Path, status: Status
) -> int:
    pdf_dir.mkdir(exist_ok=True)
    with session_scope(session_factory) as session:
        protocol = make_signed(session, clock, ProtocolType.ADD)
        (pdf_dir / "protokoll.pdf").write_bytes(b"%PDF")
        protocol.status = status
        protocol.pdf_path = "protokoll.pdf"
        protocol.pdf_sha256 = "abc"
        protocol.signature_png = None
        protocol.uploaded_at = clock.now()
        return protocol.id


def test_local_pdf_is_deleted_30_days_after_upload(
    session_factory: SessionFactory, clock: FakeClock, tmp_path: Path
) -> None:
    protocol_id = finished(session_factory, clock, tmp_path, Status.DONE)

    clock.advance(days=29, hours=23)
    assert run_cleanup(session_factory, clock, CONFIG, tmp_path).pdfs_deleted == 0
    assert (tmp_path / "protokoll.pdf").exists()

    clock.advance(hours=1)
    assert run_cleanup(session_factory, clock, CONFIG, tmp_path).pdfs_deleted == 1

    assert not (tmp_path / "protokoll.pdf").exists()
    with session_scope(session_factory) as session:
        protocol = session.get(Protocol, protocol_id)
        assert protocol is not None
        assert protocol.pdf_path is None
        assert protocol.pdf_sha256 == "abc"
        assert [a.action for a in session.query(AuditLog)] == ["local_pdf_deleted"]
    assert run_cleanup(session_factory, clock, CONFIG, tmp_path).pdfs_deleted == 0


def test_pdf_of_a_protocol_that_is_not_done_is_kept(
    session_factory: SessionFactory, clock: FakeClock, tmp_path: Path
) -> None:
    finished(session_factory, clock, tmp_path, Status.FAILED_MAIL)
    clock.advance(days=90)

    assert run_cleanup(session_factory, clock, CONFIG, tmp_path).pdfs_deleted == 0
    assert (tmp_path / "protokoll.pdf").exists()


def test_leftover_signatures_are_removed_but_not_before_the_pdf_exists(
    session_factory: SessionFactory, clock: FakeClock, tmp_path: Path
) -> None:
    with session_scope(session_factory) as session:
        waiting = make_signed(session, clock, ProtocolType.ADD).id
    with session_scope(session_factory) as session:
        leftover = make_signed(session, clock, ProtocolType.ONBOARDING)
        leftover.status = Status.UPLOADED
        leftover_id = leftover.id

    result = run_cleanup(session_factory, clock, CONFIG, tmp_path)

    assert result.signatures_deleted == 1
    with session_scope(session_factory) as session:
        assert session.get(Protocol, waiting).signature_png is not None  # type: ignore[union-attr]
        assert session.get(Protocol, leftover_id).signature_png is None  # type: ignore[union-attr]


def test_abandoned_drafts_are_deleted_after_a_day(
    session_factory: SessionFactory, clock: FakeClock, tmp_path: Path
) -> None:
    with session_scope(session_factory) as session:
        draft_id = make_draft(session, clock, ProtocolType.ADD).id

    clock.advance(hours=23)
    assert run_cleanup(session_factory, clock, CONFIG, tmp_path).drafts_deleted == 0
    clock.advance(hours=2)
    assert run_cleanup(session_factory, clock, CONFIG, tmp_path).drafts_deleted == 1

    with session_scope(session_factory) as session:
        assert session.get(Protocol, draft_id) is None
