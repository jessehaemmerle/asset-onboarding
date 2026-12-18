from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session

from app.db.models import AssetCache, Person, Protocol, ProtocolItem
from app.db.session import SessionFactory, session_scope
from app.services.protocols import (
    AssetRef,
    Condition,
    Direction,
    DraftInput,
    HistoryEntry,
    InvalidTransition,
    ItemInput,
    ProtocolError,
    ProtocolType,
    ReturnStatus,
    Status,
    build_proposal,
    create_draft,
    load_history,
    outstanding,
    proposal_for,
    sign_protocol,
    transition,
)
from app.settings import load_app_config, load_texts
from tests.conftest import FakeClock

ACCOUNT = "712020:1142faae-b866-40f8-9434-64f03efe35c7"
CONFIG = load_app_config(__import__("pathlib").Path("config"))
TEXTS = load_texts(__import__("pathlib").Path("config"))


def ref(asset_id: int) -> AssetRef:
    return AssetRef(
        asset_id, f"MB-{asset_id:05d}", f"Gerät {asset_id}", "Modell", f"SN{asset_id}", "Laptop"
    )


def issued(asset_id: int) -> HistoryEntry:
    return HistoryEntry(ref(asset_id), Direction.OUT, None)


def returned(asset_id: int) -> HistoryEntry:
    return HistoryEntry(ref(asset_id), Direction.IN, ReturnStatus.RETURNED)


def missing(asset_id: int) -> HistoryEntry:
    return HistoryEntry(ref(asset_id), Direction.IN, ReturnStatus.MISSING)


def ids(candidates: list) -> list[int]:
    return [c.asset.asset_id for c in candidates]


def preselected(candidates: list) -> list[int]:
    return [c.asset.asset_id for c in candidates if c.preselected]


# -- history replay ------------------------------------------------------------------------------


def test_outstanding_is_what_was_issued_and_not_returned() -> None:
    history = [issued(1), issued(2), returned(1), issued(3), missing(3)]

    assert sorted(outstanding(history)) == [2, 3]  # "fehlt" is still with the employee


def test_reissued_asset_is_outstanding_again() -> None:
    assert sorted(outstanding([issued(1), returned(1), issued(1)])) == [1]


# -- preselection per type (SPEC §4.4) ------------------------------------------------------------


def test_onboarding_offers_all_assigned_assets_preselected() -> None:
    proposal = build_proposal(ProtocolType.ONBOARDING, [ref(1), ref(2)], [])

    assert ids(proposal.issue) == [1, 2]
    assert preselected(proposal.issue) == [1, 2]
    assert proposal.take_back == []


def test_add_preselects_only_assets_without_earlier_protocol() -> None:
    proposal = build_proposal(ProtocolType.ADD, [ref(1), ref(2), ref(3)], [issued(1), issued(2)])

    assert ids(proposal.issue) == [1, 2, 3]
    assert preselected(proposal.issue) == [3]
    assert [c.asset.asset_id for c in proposal.issue if c.documented] == [1, 2]
    assert proposal.take_back == []


def test_swap_splits_new_assets_from_return_candidates() -> None:
    assigned = [ref(1), ref(2), ref(3)]  # 3 is new, 1 and 2 were documented earlier
    history = [issued(1), issued(2), issued(9)]  # 9 is no longer assigned but never returned

    proposal = build_proposal(ProtocolType.SWAP, assigned, history)

    assert ids(proposal.issue) == [3]
    assert preselected(proposal.issue) == [3]
    assert sorted(ids(proposal.take_back)) == [1, 2, 3, 9]
    assert preselected(proposal.take_back) == []  # IT decides what comes back


def test_swap_lists_documented_assets_first_among_return_candidates() -> None:
    proposal = build_proposal(ProtocolType.SWAP, [ref(3), ref(1)], [issued(1)])

    assert ids(proposal.take_back) == [1, 3]


def test_offboarding_is_the_union_of_assigned_and_outstanding() -> None:
    assigned = [ref(1), ref(2)]
    history = [issued(2), issued(5), issued(6), returned(6)]

    proposal = build_proposal(ProtocolType.OFFBOARDING, assigned, history)

    assert proposal.issue == []
    assert sorted(ids(proposal.take_back)) == [1, 2, 5]
    assert preselected(proposal.take_back) == []  # returned/missing is an explicit decision


# -- database-backed helpers ----------------------------------------------------------------------


def seed(session: Session, clock: FakeClock, *asset_ids: int) -> Person:
    for asset_id in asset_ids:
        session.add(
            AssetCache(
                asset_id=asset_id,
                asset_tag=f"MB-{asset_id:05d}",
                name=f"Gerät {asset_id}",
                model_name="ThinkPad T14",
                category_name="Laptop",
                serial=f"SN{asset_id}",
                assigned_to=ACCOUNT,
                synced_at=clock.now(),
            )
        )
    person = Person(
        account_id=ACCOUNT,
        display_name="Max Muster",
        email="max.muster@example.test",
        department="Brauerei",
        source="manual",
        updated_at=clock.now(),
    )
    session.add(person)
    session.flush()
    return person


def draft(session: Session, clock: FakeClock, ptype: ProtocolType, data: DraftInput) -> Protocol:
    person = session.get(Person, ACCOUNT)
    assert person is not None
    return create_draft(
        session,
        ptype=ptype,
        employee=person,
        it_user_upn="it@example.test",
        it_user_name="Ida IT",
        data=data,
        config=CONFIG,
        texts=TEXTS,
        clock=clock,
    )


def test_draft_snapshots_asset_data_from_the_cache(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    with session_scope(session_factory) as session:
        seed(session, clock, 1, 2)
        data = DraftInput(
            items=[ItemInput(1, Direction.OUT, note="mit Folie")],
            accessories=["Netzteil"],
            note="Erstausstattung",
        )

        protocol = draft(session, clock, ProtocolType.ONBOARDING, data)

        assert protocol.status == Status.DRAFT
        assert protocol.number is None
        assert protocol.employee_name == "Max Muster"
        assert protocol.policy_version == TEXTS.policy_version
        item = protocol.items[0]
        assert (item.asset_tag, item.model, item.serial, item.category, item.note) == (
            "MB-00001",
            "ThinkPad T14",
            "SN1",
            "Laptop",
            "mit Folie",
        )


def test_snapshot_survives_later_changes_to_the_asset(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    with session_scope(session_factory) as session:
        seed(session, clock, 1)
        protocol = draft(
            session,
            clock,
            ProtocolType.ONBOARDING,
            DraftInput([ItemInput(1, Direction.OUT)], [], ""),
        )
        protocol_id = protocol.id
        sign_protocol(session, protocol, b"png", clock)
    with session_scope(session_factory) as session:
        session.delete(session.get(AssetCache, 1))
    with session_scope(session_factory) as session:
        stored = session.get(Protocol, protocol_id)
        assert stored is not None
        assert stored.items[0].asset_tag == "MB-00001"


@pytest.mark.parametrize(
    ("ptype", "items", "message"),
    [
        (ProtocolType.ONBOARDING, [], "mindestens ein"),
        (ProtocolType.ONBOARDING, [ItemInput(99, Direction.OUT)], "nicht auswählbar"),
        (
            ProtocolType.ONBOARDING,
            [ItemInput(1, Direction.IN, condition=Condition.OK)],
            "nicht auswählbar",
        ),
        (ProtocolType.SWAP, [ItemInput(1, Direction.OUT)], "zurückgenommen"),
        (
            ProtocolType.SWAP,
            [ItemInput(1, Direction.OUT), ItemInput(1, Direction.IN, condition=Condition.OK)],
            "gleichzeitig",
        ),
        (ProtocolType.SWAP, [ItemInput(1, Direction.OUT), ItemInput(2, Direction.IN)], "Zustand"),
        (
            ProtocolType.OFFBOARDING,
            [ItemInput(1, Direction.IN, ReturnStatus.RETURNED, Condition.OK)],
            "jedes Gerät",
        ),
        (
            ProtocolType.OFFBOARDING,
            [
                ItemInput(1, Direction.IN, ReturnStatus.RETURNED),
                ItemInput(2, Direction.IN, ReturnStatus.MISSING),
            ],
            "Zustand",
        ),
    ],
)
def test_invalid_selections_are_rejected(
    session_factory: SessionFactory,
    clock: FakeClock,
    ptype: ProtocolType,
    items: list[ItemInput],
    message: str,
) -> None:
    with session_scope(session_factory) as session:
        seed(session, clock, 1, 2)
        with pytest.raises(ProtocolError, match=message):
            draft(session, clock, ptype, DraftInput(items, [], ""))


def test_documented_asset_cannot_be_issued_again_with_add(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    with session_scope(session_factory) as session:
        seed(session, clock, 1, 2)
        first = draft(
            session,
            clock,
            ProtocolType.ONBOARDING,
            DraftInput([ItemInput(1, Direction.OUT)], [], ""),
        )
        sign_protocol(session, first, b"png", clock)

        with pytest.raises(ProtocolError, match="bereits protokolliert"):
            draft(
                session, clock, ProtocolType.ADD, DraftInput([ItemInput(1, Direction.OUT)], [], "")
            )

        proposal = proposal_for(session, ProtocolType.ADD, ACCOUNT)
        assert preselected(proposal.issue) == [2]


def test_swap_may_take_back_an_asset_found_by_search(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    with session_scope(session_factory) as session:
        seed(session, clock, 1)
        session.add(
            AssetCache(asset_id=50, asset_tag="MB-00050", name="Altgerät", synced_at=clock.now())
        )
        session.flush()

        protocol = draft(
            session,
            clock,
            ProtocolType.SWAP,
            DraftInput(
                [
                    ItemInput(1, Direction.OUT),
                    ItemInput(50, Direction.IN, condition=Condition.WORN, note="Kratzer am Deckel"),
                ],
                [],
                "",
            ),
        )

        taken = next(i for i in protocol.items if i.direction == Direction.IN)
        assert (taken.asset_tag, taken.return_status, taken.condition) == (
            "MB-00050",
            ReturnStatus.RETURNED,
            Condition.WORN,
        )


def test_offboarding_records_missing_assets_without_condition(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    with session_scope(session_factory) as session:
        seed(session, clock, 1, 2)

        protocol = draft(
            session,
            clock,
            ProtocolType.OFFBOARDING,
            DraftInput(
                [
                    ItemInput(1, Direction.IN, ReturnStatus.RETURNED, Condition.DAMAGED, "Display"),
                    ItemInput(2, Direction.IN, ReturnStatus.MISSING, Condition.OK),
                ],
                ["Netzteil"],
                "",
            ),
        )

        by_id = {i.asset_id: i for i in protocol.items}
        assert by_id[1].condition == Condition.DAMAGED
        assert by_id[2].return_status == ReturnStatus.MISSING
        assert by_id[2].condition is None


def test_unknown_accessories_are_rejected(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    with session_scope(session_factory) as session:
        seed(session, clock, 1)
        with pytest.raises(ProtocolError, match="Zubehör"):
            draft(
                session,
                clock,
                ProtocolType.ONBOARDING,
                DraftInput([ItemInput(1, Direction.OUT)], ["Kaffeemaschine"], ""),
            )


def test_new_draft_replaces_the_previous_draft_of_the_same_it_user(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    with session_scope(session_factory) as session:
        seed(session, clock, 1)
        data = DraftInput([ItemInput(1, Direction.OUT)], [], "")
        first = draft(session, clock, ProtocolType.ONBOARDING, data)
        first_id = first.id

        second = draft(session, clock, ProtocolType.ONBOARDING, data)

        assert session.get(Protocol, first_id) is None
        assert second.id != first_id


def test_drafts_do_not_count_as_history(session_factory: SessionFactory, clock: FakeClock) -> None:
    with session_scope(session_factory) as session:
        seed(session, clock, 1)
        draft(
            session,
            clock,
            ProtocolType.ONBOARDING,
            DraftInput([ItemInput(1, Direction.OUT)], [], ""),
        )

        assert load_history(session, ACCOUNT) == []


# -- numbering and state machine ------------------------------------------------------------------


def sign_new(session: Session, clock: FakeClock) -> Protocol:
    protocol = draft(
        session, clock, ProtocolType.ONBOARDING, DraftInput([ItemInput(1, Direction.OUT)], [], "")
    )
    sign_protocol(session, protocol, b"png", clock)
    return protocol


def test_numbers_are_consecutive_per_year(session_factory: SessionFactory) -> None:
    clock = FakeClock(datetime(2026, 12, 30, 10, 0, tzinfo=UTC))
    with session_scope(session_factory) as session:
        seed(session, clock, 1)
        numbers = [sign_new(session, clock).number for _ in range(2)]
        clock.advance(days=3)  # 2027-01-02
        numbers.append(sign_new(session, clock).number)
        numbers.append(sign_new(session, clock).number)

    assert numbers == ["UEB-2026-0001", "UEB-2026-0002", "UEB-2027-0001", "UEB-2027-0002"]


def test_year_follows_local_time_not_utc(session_factory: SessionFactory) -> None:
    clock = FakeClock(datetime(2026, 12, 31, 23, 30, tzinfo=UTC))  # 00:30 on 1 January in Vienna
    with session_scope(session_factory) as session:
        seed(session, clock, 1)
        assert sign_new(session, clock).number == "UEB-2027-0001"


def test_numbers_continue_past_9999(session_factory: SessionFactory, clock: FakeClock) -> None:
    with session_scope(session_factory) as session:
        seed(session, clock, 1)
        session.add(
            Protocol(
                number="UEB-2026-9999",
                type="ADD",
                status=Status.DONE,
                employee_account_id="x",
                employee_name="x",
                it_user_upn="x",
                it_user_name="x",
                policy_version="1",
                created_at=clock.now(),
            )
        )
        assert sign_new(session, clock).number == "UEB-2026-10000"


def test_signing_stores_signature_and_moves_to_signed(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    with session_scope(session_factory) as session:
        seed(session, clock, 1)
        protocol = sign_new(session, clock)

        assert protocol.status == Status.SIGNED
        assert protocol.signature_png == b"png"
        assert protocol.signed_at == clock.now()


def test_protocol_cannot_be_signed_twice(session_factory: SessionFactory, clock: FakeClock) -> None:
    with session_scope(session_factory) as session:
        seed(session, clock, 1)
        protocol = sign_new(session, clock)

        with pytest.raises(InvalidTransition):
            sign_protocol(session, protocol, b"again", clock)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (Status.DRAFT, Status.SIGNED),
        (Status.SIGNED, Status.PDF_CREATED),
        (Status.PDF_CREATED, Status.UPLOADED),
        (Status.PDF_CREATED, Status.FAILED_UPLOAD),
        (Status.FAILED_UPLOAD, Status.UPLOADED),
        (Status.UPLOADED, Status.MAILED),
        (Status.UPLOADED, Status.FAILED_MAIL),
        (Status.FAILED_MAIL, Status.MAILED),
        (Status.MAILED, Status.DONE),
    ],
)
def test_allowed_transitions(current: Status, target: Status) -> None:
    protocol = ProtocolItem  # placeholder to keep the import used
    del protocol
    subject = Protocol(status=current)

    transition(subject, target)

    assert subject.status == target


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (Status.DRAFT, Status.PDF_CREATED),
        (Status.SIGNED, Status.UPLOADED),
        (Status.PDF_CREATED, Status.MAILED),
        (Status.DONE, Status.DRAFT),
        (Status.UPLOADED, Status.PDF_CREATED),
        (Status.FAILED_MAIL, Status.UPLOADED),
    ],
)
def test_forbidden_transitions(current: Status, target: Status) -> None:
    subject = Protocol(status=current)

    with pytest.raises(InvalidTransition):
        transition(subject, target)

    assert subject.status == current


# -- returned on paper, not yet checked in (SPEC §3.4: protocol first, check-in afterwards) ------


def at(entry: HistoryEntry, when: datetime, number: str = "UEB-2026-0007") -> HistoryEntry:
    return HistoryEntry(entry.asset, entry.direction, entry.return_status, when, number)


RETURNED_AT = datetime(2026, 12, 10, 9, 30, tzinfo=UTC)


def test_returned_but_still_assigned_asset_awaits_checkin() -> None:
    history = [issued(1), at(returned(1), RETURNED_AT)]

    add = build_proposal(ProtocolType.ADD, [ref(1), ref(2)], history)
    swap = build_proposal(ProtocolType.SWAP, [ref(1), ref(2)], history)
    off = build_proposal(ProtocolType.OFFBOARDING, [ref(1), ref(2)], history)

    assert preselected(add.issue) == [2]
    pending = next(c for c in add.issue if c.asset.asset_id == 1)
    assert pending.returned_pending
    assert pending.returned_number == "UEB-2026-0007"
    assert preselected(swap.issue) == [2]
    assert ids(swap.take_back) == [2]  # asset 1 came back already
    assert ids(off.take_back) == [2]
    assert ids(off.pending_checkin) == [1]


def test_checkout_after_the_return_makes_the_asset_new_again() -> None:
    history = [issued(1), at(returned(1), RETURNED_AT)]
    last_checkout = {1: datetime(2026, 12, 15, tzinfo=UTC)}

    add = build_proposal(ProtocolType.ADD, [ref(1)], history, last_checkout)
    off = build_proposal(ProtocolType.OFFBOARDING, [ref(1)], history, last_checkout)

    assert preselected(add.issue) == [1]
    assert not add.issue[0].returned_pending
    assert ids(off.take_back) == [1]
    assert off.pending_checkin == []


def test_checkout_before_the_return_does_not_count() -> None:
    history = [issued(1), at(returned(1), RETURNED_AT)]
    last_checkout = {1: datetime(2026, 12, 10, tzinfo=UTC)}  # AssetIT stores the day only

    add = build_proposal(ProtocolType.ADD, [ref(1)], history, last_checkout)

    assert preselected(add.issue) == []
    assert add.issue[0].returned_pending  # still selectable by hand for a same-day re-issue


def test_pending_asset_can_still_be_issued_deliberately(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    with session_scope(session_factory) as session:
        seed(session, clock, 1)
        first = sign_new(session, clock)
        assert first.number
        back = draft(
            session,
            clock,
            ProtocolType.OFFBOARDING,
            DraftInput([ItemInput(1, Direction.IN, ReturnStatus.RETURNED, Condition.OK)], [], ""),
        )
        sign_protocol(session, back, b"png", clock)
        clock.advance(hours=1)

        again = draft(
            session, clock, ProtocolType.ADD, DraftInput([ItemInput(1, Direction.OUT)], [], "")
        )

        assert again.items[0].asset_id == 1
