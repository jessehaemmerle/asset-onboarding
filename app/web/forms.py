"""Turning the asset review form into a ``DraftInput`` and back into template state."""

from __future__ import annotations

from dataclasses import dataclass, field

from starlette.datastructures import FormData

from app.db.models import Protocol
from app.services.protocols import (
    Condition,
    Direction,
    DraftInput,
    ItemInput,
    Proposal,
    ProtocolError,
    ProtocolType,
    ReturnStatus,
    accessories_of,
)

_MAX_IDS = 400


@dataclass
class ReviewState:
    """What is ticked and typed on the review screen (initially: the preselection)."""

    out_checked: set[int] = field(default_factory=set)
    in_checked: set[int] = field(default_factory=set)
    status: dict[int, str] = field(default_factory=dict)
    condition: dict[int, str] = field(default_factory=dict)
    out_note: dict[int, str] = field(default_factory=dict)
    in_note: dict[int, str] = field(default_factory=dict)
    accessories: set[str] = field(default_factory=set)
    note: str = ""

    @classmethod
    def from_proposal(cls, proposal: Proposal) -> ReviewState:
        return cls(
            out_checked={c.asset.asset_id for c in proposal.issue if c.preselected},
            in_checked={c.asset.asset_id for c in proposal.take_back if c.preselected},
        )

    @classmethod
    def from_draft(cls, protocol: Protocol) -> ReviewState:
        """ "Auswahl ändern": show the draft's choices again instead of the fresh preselection."""
        state = cls(accessories=set(accessories_of(protocol)), note=protocol.note)
        for item in protocol.items:
            if item.direction == Direction.OUT:
                state.out_checked.add(item.asset_id)
                state.out_note[item.asset_id] = item.note
            else:
                state.in_checked.add(item.asset_id)
                state.status[item.asset_id] = item.return_status or ""
                state.condition[item.asset_id] = item.condition or ""
                state.in_note[item.asset_id] = item.note
        return state


def _text(form: FormData, key: str) -> str:
    value = form.get(key)
    return value if isinstance(value, str) else ""


def _ids(form: FormData, key: str) -> list[int]:
    values = form.getlist(key)
    if len(values) > _MAX_IDS:
        raise ProtocolError("Zu viele Geräte in einem Protokoll.")
    try:
        return [int(v) for v in values if isinstance(v, str)]
    except ValueError as exc:
        raise ProtocolError("Die Auswahl konnte nicht gelesen werden.") from exc


def _enum[E: (ReturnStatus, Condition)](kind: type[E], value: str) -> E | None:
    try:
        return kind(value) if value else None
    except ValueError as exc:
        raise ProtocolError("Die Auswahl konnte nicht gelesen werden.") from exc


def parse_review_form(
    ptype: ProtocolType, form: FormData, proposal: Proposal
) -> tuple[DraftInput, ReviewState]:
    """Raises ``ProtocolError`` for values that no rendered form could have produced."""
    state = ReviewState(
        accessories={v for v in form.getlist("accessory") if isinstance(v, str)},
        note=_text(form, "note"),
    )
    items: list[ItemInput] = []

    if ptype != ProtocolType.OFFBOARDING:
        for asset_id in _ids(form, "out"):
            state.out_checked.add(asset_id)
            state.out_note[asset_id] = _text(form, f"out_note_{asset_id}")
            items.append(ItemInput(asset_id, Direction.OUT, note=state.out_note[asset_id]))

    if ptype == ProtocolType.SWAP:
        for asset_id in _ids(form, "in"):
            state.in_checked.add(asset_id)
            state.condition[asset_id] = _text(form, f"cond_{asset_id}")
            state.in_note[asset_id] = _text(form, f"in_note_{asset_id}")
            items.append(
                ItemInput(
                    asset_id,
                    Direction.IN,
                    ReturnStatus.RETURNED,
                    _enum(Condition, state.condition[asset_id]),
                    state.in_note[asset_id],
                )
            )

    if ptype == ProtocolType.OFFBOARDING:
        for candidate in proposal.take_back:
            asset_id = candidate.asset.asset_id
            state.status[asset_id] = _text(form, f"status_{asset_id}")
            state.condition[asset_id] = _text(form, f"cond_{asset_id}")
            state.in_note[asset_id] = _text(form, f"in_note_{asset_id}")
            status = _enum(ReturnStatus, state.status[asset_id])
            if status is None:
                continue  # reported by the service as "decide for every asset"
            items.append(
                ItemInput(
                    asset_id,
                    Direction.IN,
                    status,
                    _enum(Condition, state.condition[asset_id]),
                    state.in_note[asset_id],
                )
            )

    return DraftInput(items, sorted(state.accessories), state.note), state
