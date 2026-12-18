"""Protocol logic (SPEC §2, §4, §7): preselection, drafts, numbering and the state machine.

Status changes of a protocol happen only through ``transition`` in this module.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.clock import Clock
from app.db.models import AssetCache, Person, Protocol, ProtocolItem
from app.services.people import name_parts
from app.settings import AppConfig, Texts

MAX_ITEMS = 200
MAX_NOTE = 2000
MAX_ITEM_NOTE = 500


class ProtocolType(StrEnum):
    ONBOARDING = "ONBOARDING"
    ADD = "ADD"
    SWAP = "SWAP"
    OFFBOARDING = "OFFBOARDING"


class Status(StrEnum):
    DRAFT = "DRAFT"
    SIGNED = "SIGNED"
    PDF_CREATED = "PDF_CREATED"
    UPLOADED = "UPLOADED"
    MAILED = "MAILED"
    DONE = "DONE"
    FAILED_UPLOAD = "FAILED_UPLOAD"
    FAILED_MAIL = "FAILED_MAIL"


class Direction(StrEnum):
    OUT = "OUT"
    IN = "IN"


class ReturnStatus(StrEnum):
    RETURNED = "RETURNED"
    MISSING = "MISSING"


class Condition(StrEnum):
    OK = "OK"
    WORN = "WORN"
    DAMAGED = "DAMAGED"


TYPE_LABELS = {
    ProtocolType.ONBOARDING: "Onboarding",
    ProtocolType.ADD: "Gerät hinzufügen",
    ProtocolType.SWAP: "Gerätetausch",
    ProtocolType.OFFBOARDING: "Offboarding",
}
# Short form for file names (SPEC §5: "…_Tausch_…")
FILE_LABELS = {
    ProtocolType.ONBOARDING: "Onboarding",
    ProtocolType.ADD: "Ausgabe",
    ProtocolType.SWAP: "Tausch",
    ProtocolType.OFFBOARDING: "Offboarding",
}
CONDITION_LABELS = {
    Condition.OK: "einwandfrei",
    Condition.WORN: "Gebrauchsspuren",
    Condition.DAMAGED: "beschädigt",
}
RETURN_LABELS = {ReturnStatus.RETURNED: "zurückgegeben", ReturnStatus.MISSING: "fehlt"}
STATUS_LABELS = {
    Status.DRAFT: "Entwurf",
    Status.SIGNED: "Unterschrieben",
    Status.PDF_CREATED: "PDF erstellt",
    Status.UPLOADED: "In SharePoint abgelegt",
    Status.MAILED: "Mail versendet",
    Status.DONE: "Abgeschlossen",
    Status.FAILED_UPLOAD: "Upload fehlgeschlagen",
    Status.FAILED_MAIL: "Mail fehlgeschlagen",
}

_TRANSITIONS: dict[Status, frozenset[Status]] = {
    Status.DRAFT: frozenset({Status.SIGNED}),
    Status.SIGNED: frozenset({Status.PDF_CREATED}),
    Status.PDF_CREATED: frozenset({Status.UPLOADED, Status.FAILED_UPLOAD}),
    Status.FAILED_UPLOAD: frozenset({Status.UPLOADED, Status.FAILED_UPLOAD}),
    Status.UPLOADED: frozenset({Status.MAILED, Status.FAILED_MAIL}),
    Status.FAILED_MAIL: frozenset({Status.MAILED, Status.FAILED_MAIL}),
    Status.MAILED: frozenset({Status.DONE}),
    Status.DONE: frozenset(),
}


class ProtocolError(ValueError):
    """Invalid input; the message is shown to the IT user (German)."""


class InvalidTransition(RuntimeError):
    pass


def transition(protocol: Protocol, target: Status) -> None:
    current = Status(protocol.status)
    if target not in _TRANSITIONS[current]:
        raise InvalidTransition(f"{current} -> {target} is not allowed")
    protocol.status = target


# -- preselection (pure) --------------------------------------------------------------------------


@dataclass(frozen=True)
class AssetRef:
    asset_id: int
    asset_tag: str
    name: str
    model: str
    serial: str
    category: str


@dataclass(frozen=True)
class HistoryEntry:
    asset: AssetRef
    direction: Direction
    return_status: ReturnStatus | None
    at: datetime | None = None  # when the protocol was signed
    number: str | None = None


@dataclass(frozen=True)
class Candidate:
    asset: AssetRef
    preselected: bool
    documented: bool  # issued in an earlier protocol and not returned since
    assigned: bool  # currently assigned in AssetIT
    # Returned in an earlier protocol, but AssetIT still shows it as assigned: the check-in is
    # done by hand after the protocol (SPEC §3, rule 4) and has not happened yet.
    returned_pending: bool = False
    returned_number: str | None = None


@dataclass(frozen=True)
class Proposal:
    issue: list[Candidate] = field(default_factory=list)
    take_back: list[Candidate] = field(default_factory=list)
    pending_checkin: list[Candidate] = field(default_factory=list)


def outstanding(history: Sequence[HistoryEntry]) -> dict[int, AssetRef]:
    """Assets the employee holds according to earlier protocols (chronological replay)."""
    held: dict[int, AssetRef] = {}
    for entry in history:
        if entry.direction == Direction.OUT:
            held[entry.asset.asset_id] = entry.asset
        elif entry.return_status == ReturnStatus.RETURNED:
            held.pop(entry.asset.asset_id, None)
    return held


def _latest_returns(history: Sequence[HistoryEntry]) -> dict[int, HistoryEntry]:
    """Assets whose most recent protocol entry is a return."""
    returns: dict[int, HistoryEntry] = {}
    for entry in history:
        if entry.direction == Direction.OUT:
            returns.pop(entry.asset.asset_id, None)
        elif entry.return_status == ReturnStatus.RETURNED:
            returns[entry.asset.asset_id] = entry
    return returns


def build_proposal(
    ptype: ProtocolType,
    assigned: Sequence[AssetRef],
    history: Sequence[HistoryEntry],
    last_checkout: Mapping[int, datetime] | None = None,
) -> Proposal:
    """Which assets a protocol of this type offers, and which are ticked (SPEC §4.4).

    ``last_checkout`` is AssetIT's ``lastCheckout`` per asset. An asset that was returned on
    paper and is still assigned counts as new again only if it was checked out after that return.
    """
    held = outstanding(history)
    returns = _latest_returns(history)
    checkouts = last_checkout or {}
    assigned_ids = {a.asset_id for a in assigned}

    def awaiting_checkin(asset: AssetRef) -> HistoryEntry | None:
        entry = returns.get(asset.asset_id)
        if entry is None or asset.asset_id not in assigned_ids:
            return None
        checkout = checkouts.get(asset.asset_id)
        if checkout is not None and entry.at is not None and checkout > entry.at:
            return None  # checked out again after the return: a genuinely new issue
        return entry

    def candidate(asset: AssetRef, preselected: bool) -> Candidate:
        pending = awaiting_checkin(asset)
        return Candidate(
            asset,
            preselected and pending is None,
            asset.asset_id in held,
            asset.asset_id in assigned_ids,
            pending is not None,
            pending.number if pending else None,
        )

    # Documented assets first, then the rest; each group in a stable order.
    union = [held[i] for i in sorted(held)] + [a for a in assigned if a.asset_id not in held]
    owed = [a for a in union if awaiting_checkin(a) is None]

    if ptype == ProtocolType.ONBOARDING:
        return Proposal(issue=[candidate(a, True) for a in assigned])
    if ptype == ProtocolType.ADD:
        return Proposal(issue=[candidate(a, a.asset_id not in held) for a in assigned])
    if ptype == ProtocolType.SWAP:
        return Proposal(
            issue=[candidate(a, True) for a in assigned if a.asset_id not in held],
            take_back=[candidate(a, False) for a in owed],
        )
    return Proposal(
        take_back=[candidate(a, False) for a in owed],
        pending_checkin=[candidate(a, False) for a in union if awaiting_checkin(a) is not None],
    )


# -- database access ------------------------------------------------------------------------------


def asset_ref(row: AssetCache) -> AssetRef:
    return AssetRef(
        row.asset_id, row.asset_tag, row.name, row.model_name, row.serial, row.category_name
    )


def load_assigned(session: Session, account_id: str) -> list[AssetRef]:
    rows = session.scalars(
        select(AssetCache)
        .where(AssetCache.assigned_to == account_id)
        .order_by(AssetCache.category_name, AssetCache.asset_tag, AssetCache.asset_id)
    )
    return [asset_ref(row) for row in rows]


def load_last_checkouts(session: Session, account_id: str) -> dict[int, datetime]:
    """AssetIT's ``lastCheckout`` for the assets assigned to this person (where present)."""
    rows = session.execute(
        select(AssetCache.asset_id, AssetCache.raw_json).where(AssetCache.assigned_to == account_id)
    )
    checkouts: dict[int, datetime] = {}
    for asset_id, raw in rows:
        try:
            value = json.loads(raw or "{}").get("lastCheckout")
            parsed = datetime.fromisoformat(value) if isinstance(value, str) else None
        except (ValueError, AttributeError):
            continue
        if parsed is not None:
            checkouts[asset_id] = parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return checkouts


def load_history(session: Session, account_id: str) -> list[HistoryEntry]:
    rows = session.execute(
        select(ProtocolItem, Protocol.signed_at, Protocol.number)
        .join(Protocol)
        .where(Protocol.employee_account_id == account_id, Protocol.status != Status.DRAFT)
        .order_by(Protocol.signed_at, Protocol.id, ProtocolItem.id)
    )
    return [
        HistoryEntry(
            AssetRef(i.asset_id, i.asset_tag, i.name, i.model, i.serial, i.category),
            Direction(i.direction),
            ReturnStatus(i.return_status) if i.return_status else None,
            signed_at,
            number,
        )
        for i, signed_at, number in rows
    ]


def proposal_for(session: Session, ptype: ProtocolType, account_id: str) -> Proposal:
    return build_proposal(
        ptype,
        load_assigned(session, account_id),
        load_history(session, account_id),
        load_last_checkouts(session, account_id),
    )


# -- signature mode -------------------------------------------------------------------------------


def locked_protocol(session: Session, it_user_upn: str) -> Protocol | None:
    """The protocol this IT user handed over for signing and has not unlocked yet."""
    return session.scalar(
        select(Protocol)
        .where(Protocol.it_user_upn == it_user_upn, Protocol.locked_at.is_not(None))
        .order_by(Protocol.locked_at.desc())
        .limit(1)
    )


def lock_for_signature(protocol: Protocol, clock: Clock) -> None:
    protocol.locked_at = clock.now()


def unlock(protocol: Protocol) -> None:
    protocol.locked_at = None


# -- drafts ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ItemInput:
    asset_id: int
    direction: Direction
    return_status: ReturnStatus | None = None
    condition: Condition | None = None
    note: str = ""


@dataclass(frozen=True)
class DraftInput:
    items: list[ItemInput]
    accessories: list[str]
    note: str


def _clean(text: str, limit: int) -> str:
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text).strip()[:limit]


def _validated_items(
    session: Session, ptype: ProtocolType, proposal: Proposal, items: Sequence[ItemInput]
) -> list[tuple[ItemInput, AssetRef]]:
    if len(items) > MAX_ITEMS:
        raise ProtocolError("Zu viele Geräte in einem Protokoll.")
    issue = {c.asset.asset_id: c for c in proposal.issue}
    take_back = {c.asset.asset_id: c for c in proposal.take_back}
    out_ids = [i.asset_id for i in items if i.direction == Direction.OUT]
    in_ids = [i.asset_id for i in items if i.direction == Direction.IN]

    if len(set(out_ids)) != len(out_ids) or len(set(in_ids)) != len(in_ids):
        raise ProtocolError("Ein Gerät wurde mehrfach ausgewählt.")
    if set(out_ids) & set(in_ids):
        raise ProtocolError(
            "Ein Gerät kann nicht gleichzeitig ausgegeben und zurückgenommen werden."
        )
    if not items:
        raise ProtocolError("Bitte mindestens ein Gerät auswählen.")
    if ptype == ProtocolType.SWAP and not (out_ids and in_ids):
        raise ProtocolError(
            "Ein Gerätetausch braucht mindestens ein ausgegebenes und ein zurückgenommenes Gerät."
        )
    if ptype == ProtocolType.OFFBOARDING and set(in_ids) != set(take_back):
        raise ProtocolError("Bitte für jedes Gerät „zurückgegeben“ oder „fehlt“ wählen.")

    result: list[tuple[ItemInput, AssetRef]] = []
    for item in items:
        if item.direction == Direction.OUT:
            found = issue.get(item.asset_id)
            if found is None:
                raise ProtocolError(
                    "Ein ausgewähltes Gerät ist für diesen Vorgang nicht auswählbar."
                )
            if ptype == ProtocolType.ADD and found.documented:
                raise ProtocolError(f"{found.asset.asset_tag} ist bereits protokolliert.")
            result.append((ItemInput(item.asset_id, Direction.OUT, note=item.note), found.asset))
            continue

        asset: AssetRef | None = (
            take_back[item.asset_id].asset if item.asset_id in take_back else None
        )
        if asset is None and ptype == ProtocolType.SWAP:
            # Found through the tag/serial search: any cached asset may be taken back.
            row = session.get(AssetCache, item.asset_id)
            asset = asset_ref(row) if row else None
        if asset is None:
            raise ProtocolError("Ein ausgewähltes Gerät ist für diesen Vorgang nicht auswählbar.")

        status = ReturnStatus.RETURNED if ptype == ProtocolType.SWAP else item.return_status
        if status is None:
            raise ProtocolError("Bitte für jedes Gerät „zurückgegeben“ oder „fehlt“ wählen.")
        condition = item.condition if status == ReturnStatus.RETURNED else None
        if status == ReturnStatus.RETURNED and condition is None:
            raise ProtocolError(f"Bitte den Zustand von {asset.asset_tag or asset.name} angeben.")
        result.append((ItemInput(item.asset_id, Direction.IN, status, condition, item.note), asset))
    return result


def create_draft(
    session: Session,
    *,
    ptype: ProtocolType,
    employee: Person,
    it_user_upn: str,
    it_user_name: str,
    data: DraftInput,
    config: AppConfig,
    texts: Texts,
    clock: Clock,
) -> Protocol:
    if not employee.display_name.strip():
        raise ProtocolError("Für diese Person ist noch kein Name hinterlegt.")
    unknown = [a for a in data.accessories if a not in config.accessories]
    if unknown:
        raise ProtocolError("Unbekanntes Zubehör ausgewählt.")

    proposal = proposal_for(session, ptype, employee.account_id)
    items = _validated_items(session, ptype, proposal, data.items)

    # One open draft per IT user and employee: starting over replaces the previous attempt.
    stale = session.scalars(
        select(Protocol).where(
            Protocol.status == Status.DRAFT,
            Protocol.employee_account_id == employee.account_id,
            Protocol.it_user_upn == it_user_upn,
            Protocol.locked_at.is_(None),  # never pull a draft away from under a signature
        )
    ).all()
    for old in stale:
        session.delete(old)

    first_name, last_name = name_parts(employee.display_name, employee.given_name, employee.surname)
    protocol = Protocol(
        type=ptype,
        status=Status.DRAFT,
        employee_account_id=employee.account_id,
        employee_name=employee.display_name.strip(),
        employee_email=employee.email or None,
        employee_department=employee.department or None,
        employee_given_name=first_name or None,
        employee_surname=last_name or None,
        it_user_upn=it_user_upn,
        it_user_name=it_user_name,
        accessories_json=json.dumps(
            [a for a in config.accessories if a in data.accessories], ensure_ascii=False
        ),
        note=_clean(data.note, MAX_NOTE),
        policy_version=texts.policy_version,
        created_at=clock.now(),
        retry_count=0,
    )
    protocol.items = [
        ProtocolItem(
            asset_id=asset.asset_id,
            asset_tag=asset.asset_tag,
            name=asset.name,
            model=asset.model,
            serial=asset.serial,
            category=asset.category,
            direction=item.direction,
            return_status=item.return_status,
            condition=item.condition,
            note=_clean(item.note, MAX_ITEM_NOTE),
        )
        for item, asset in items
    ]
    session.add(protocol)
    session.flush()
    return protocol


def delete_stale_drafts(session: Session, clock: Clock, max_age_hours: int) -> int:
    cutoff = clock.now() - timedelta(hours=max_age_hours)
    result = session.execute(
        delete(Protocol).where(
            Protocol.status == Status.DRAFT,
            Protocol.created_at < cutoff,
            Protocol.locked_at.is_(None),
        )
    )
    return int(getattr(result, "rowcount", 0) or 0)


# -- signing and numbering ------------------------------------------------------------------------


def next_number(session: Session, year: int) -> str:
    """``UEB-{year}-{nnnn}``, consecutive per year.

    Safe against concurrent signing: every transaction starts with BEGIN IMMEDIATE (see
    ``db.session``), so reading the maximum and inserting are serialised, and ``number`` is unique.
    """
    prefix = f"UEB-{year}-"
    numbers = session.scalars(select(Protocol.number).where(Protocol.number.like(prefix + "%")))
    highest = max((int(n.removeprefix(prefix)) for n in numbers if n), default=0)
    return f"{prefix}{highest + 1:04d}"


def sign_protocol(
    session: Session,
    protocol: Protocol,
    signature_png: bytes,
    clock: Clock,
    timezone: str = "Europe/Vienna",
) -> None:
    """DRAFT -> SIGNED: stores the signature and assigns the protocol number."""
    transition(protocol, Status.SIGNED)
    now = clock.now()
    protocol.signed_at = now
    protocol.signature_png = signature_png
    protocol.number = next_number(session, now.astimezone(ZoneInfo(timezone)).year)
    session.flush()


def accessories_of(protocol: Protocol) -> list[str]:
    data = json.loads(protocol.accessories_json or "[]")
    return [str(a) for a in data] if isinstance(data, list) else []
