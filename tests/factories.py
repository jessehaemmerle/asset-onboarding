"""Builders for protocols in every type, shared by PDF, mail, outbox and web tests."""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.db.models import AssetCache, Person, Protocol
from app.integrations.persons import PersonInfo
from app.services.people import upsert_person
from app.services.protocols import (
    Condition,
    Direction,
    DraftInput,
    ItemInput,
    ProtocolType,
    ReturnStatus,
    create_draft,
    sign_protocol,
)
from app.settings import AppConfig, Texts, load_app_config, load_texts
from tests.conftest import FakeClock, signature_png

ACCOUNT = "712020:1142faae-b866-40f8-9434-64f03efe35c7"
CONFIG: AppConfig = load_app_config(__import__("pathlib").Path("config"))
TEXTS: Texts = load_texts(__import__("pathlib").Path("config"))

ASSETS = {
    1: ("MB-00001", "ThinkPad T14 Gen 5", "Lenovo T14", "PF4ABCDE", "Laptop"),
    2: ("MB-00002", "Dell U2724D", "Dell UltraSharp 27", "CN0XYZ12", "Monitor"),
    3: ("MB-00003", "iPhone 15", "Apple iPhone 15", "F2LXK0ABCD", "Smartphone"),
    4: ("MB-00004", "ThinkPad T490", "Lenovo T490", "PF1OLD999", "Laptop"),
}


def seed_employee(
    session: Session,
    clock: FakeClock,
    asset_ids: tuple[int, ...] = (1, 2, 3),
    name: str = "Jürgen Österreicher",
    email: str | None = "juergen.oesterreicher@example.test",
) -> Person:
    for asset_id in asset_ids:
        tag, asset_name, model, serial, category = ASSETS[asset_id]
        if session.get(AssetCache, asset_id) is None:
            session.add(
                AssetCache(
                    asset_id=asset_id,
                    asset_tag=tag,
                    name=asset_name,
                    model_name=model,
                    serial=serial,
                    category_name=category,
                    status_name="Deployable",
                    assigned_to=ACCOUNT,
                    synced_at=clock.now(),
                )
            )
    person = upsert_person(session, PersonInfo(ACCOUNT, name, email, department="Abfüllung"), clock)
    session.flush()
    return person


INPUTS: dict[ProtocolType, DraftInput] = {
    ProtocolType.ONBOARDING: DraftInput(
        [ItemInput(1, Direction.OUT, note="inkl. Schutzfolie"), ItemInput(2, Direction.OUT)],
        ["Netzteil", "Dockingstation"],
        "Erstausstattung laut Ticket IT-1234",
    ),
    ProtocolType.ADD: DraftInput([ItemInput(3, Direction.OUT)], ["SIM-Karte"], ""),
    ProtocolType.SWAP: DraftInput(
        [
            ItemInput(1, Direction.OUT),
            ItemInput(4, Direction.IN, condition=Condition.WORN, note="Kratzer am Deckel"),
        ],
        ["Netzteil"],
        "Akku des Altgeräts schwach",
    ),
    ProtocolType.OFFBOARDING: DraftInput(
        [
            ItemInput(1, Direction.IN, ReturnStatus.RETURNED, Condition.OK),
            ItemInput(2, Direction.IN, ReturnStatus.RETURNED, Condition.DAMAGED, "Displayriss"),
            ItemInput(3, Direction.IN, ReturnStatus.MISSING),
        ],
        ["Netzteil", "Tasche"],
        "",
    ),
}


def make_draft(
    session: Session,
    clock: FakeClock,
    ptype: ProtocolType,
    data: DraftInput | None = None,
    **employee: object,
) -> Protocol:
    asset_ids = (1, 2, 3, 4) if ptype == ProtocolType.SWAP else (1, 2, 3)
    person = seed_employee(session, clock, asset_ids, **employee)  # type: ignore[arg-type]
    if ptype == ProtocolType.SWAP:
        old = session.get(AssetCache, 4)
        assert old is not None
        old.assigned_to = None  # already checked in elsewhere; found through the search
    return create_draft(
        session,
        ptype=ptype,
        employee=person,
        it_user_upn="ida.it@example.test",
        it_user_name="Ida IT",
        data=data or INPUTS[ptype],
        config=CONFIG,
        texts=TEXTS,
        clock=clock,
    )


def make_signed(
    session: Session, clock: FakeClock, ptype: ProtocolType, **kwargs: object
) -> Protocol:
    protocol = make_draft(session, clock, ptype, **kwargs)  # type: ignore[arg-type]
    sign_protocol(session, protocol, signature_png(), clock)
    return protocol
