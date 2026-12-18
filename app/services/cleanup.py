"""Housekeeping (SPEC §9, data minimisation): signatures, local PDFs, abandoned drafts."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select

from app.clock import Clock
from app.db.models import Protocol
from app.db.session import SessionFactory, session_scope
from app.logging_setup import log_event
from app.services.audit import SYSTEM, write_audit
from app.services.pdf import local_pdf_path
from app.services.protocols import Status, delete_stale_drafts
from app.settings import CleanupConfig

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class CleanupResult:
    pdfs_deleted: int
    signatures_deleted: int
    drafts_deleted: int


def run_cleanup(
    session_factory: SessionFactory, clock: Clock, config: CleanupConfig, pdf_dir: Path
) -> CleanupResult:
    now = clock.now()
    pdfs = signatures = 0
    with session_scope(session_factory) as session:
        # Local PDFs: only once the protocol is completely done (uploaded and mailed) and the
        # retention period after the upload has passed.
        cutoff = now - timedelta(days=config.local_pdf_retention_days)
        expired = session.scalars(
            select(Protocol).where(
                Protocol.status == Status.DONE,
                Protocol.pdf_path.is_not(None),
                Protocol.uploaded_at.is_not(None),
                Protocol.uploaded_at <= cutoff,
            )
        ).all()
        for protocol in expired:
            path = local_pdf_path(pdf_dir, protocol)
            if path is not None:
                path.unlink()
            protocol.pdf_path = None  # the SHA-256 stays as proof
            write_audit(session, clock, SYSTEM, "local_pdf_deleted", protocol.id)
            pdfs += 1

        # Signatures normally vanish when the PDF is created; this is the safety net.
        leftover = session.scalars(
            select(Protocol).where(
                Protocol.signature_png.is_not(None), Protocol.status != Status.SIGNED
            )
        ).all()
        for protocol in leftover:
            protocol.signature_png = None
            signatures += 1

        drafts = delete_stale_drafts(session, clock, config.draft_max_age_hours)

    # Temp files of interrupted PDF writes.
    if pdf_dir.is_dir():
        for temp in pdf_dir.glob("*.tmp"):
            if time.time() - temp.stat().st_mtime > 3600:
                temp.unlink(missing_ok=True)

    result = CleanupResult(pdfs, signatures, drafts)
    if pdfs or signatures or drafts:
        log_event(log, "cleanup.done", pdfs=pdfs, signatures=signatures, drafts=drafts)
    return result
