"""Audit trail (SPEC §8): who did what to which protocol. Ids and codes only, no personal data."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.orm import Session

from app.clock import Clock
from app.db.models import AuditLog

SYSTEM = "system"


def write_audit(
    session: Session,
    clock: Clock,
    actor_upn: str,
    action: str,
    protocol_id: int | None = None,
    **details: Any,
) -> None:
    session.add(
        AuditLog(
            ts=clock.now(),
            actor_upn=actor_upn,
            action=action,
            protocol_id=protocol_id,
            details_json=json.dumps(details, ensure_ascii=False, default=str),
        )
    )
