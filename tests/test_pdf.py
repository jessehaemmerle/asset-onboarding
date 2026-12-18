from __future__ import annotations

import hashlib
import io
import re
from pathlib import Path

import pytest
from pypdf import PdfReader

from app.db.models import Protocol
from app.db.session import SessionFactory, session_scope
from app.services.pdf import create_pdf, pdf_filename, render_pdf, transliterate
from app.services.protocols import (
    Condition,
    Direction,
    DraftInput,
    ItemInput,
    ProtocolType,
    Status,
)
from tests.conftest import FakeClock
from tests.factories import CONFIG, TEXTS, make_draft, make_signed


def pdf_text(pdf: bytes) -> str:
    reader = PdfReader(io.BytesIO(pdf))
    text = "\n".join(page.extract_text() for page in reader.pages)
    return re.sub(r"\s+", " ", text)


def render(session_factory: SessionFactory, clock: FakeClock, ptype: ProtocolType) -> bytes:
    with session_scope(session_factory) as session:
        protocol = make_signed(session, clock, ptype)
        return render_pdf(protocol, config=CONFIG, texts=TEXTS, signature=protocol.signature_png)


COMMON = [
    "UEB-2026-0001",
    "18.12.2026",
    "10:00 Uhr",  # 09:00 UTC in Vienna
    "Jürgen Österreicher",
    "juergen.oesterreicher@example.test",
    "Abfüllung",
    "Ida IT",
    "Götzis",
    "Seite 1 von 1",
    "Elektronisch erstellt mit Übergabe-App v0.1.0",
]


def test_golden_onboarding(session_factory: SessionFactory, clock: FakeClock) -> None:
    text = pdf_text(render(session_factory, clock, ProtocolType.ONBOARDING))

    for expected in [
        *COMMON,
        "Geräteübergabeprotokoll – Onboarding",
        "MB-00001",
        "ThinkPad T14 Gen 5",
        "Lenovo T14",
        "PF4ABCDE",
        "Laptop",
        "inkl. Schutzfolie",
        "MB-00002",
        "Netzteil",
        "Dockingstation",
        "Erstausstattung laut Ticket IT-1234",
        "Ich bestätige den Erhalt der oben angeführten Geräte",
        f"(Version {TEXTS.policy_version})",
    ]:
        assert expected in text
    assert "Zurückgenommen" not in text
    assert "fehlt" not in text.lower().replace("fehlende", "")


def test_golden_add(session_factory: SessionFactory, clock: FakeClock) -> None:
    text = pdf_text(render(session_factory, clock, ProtocolType.ADD))

    for expected in [
        *COMMON,
        "Geräteübergabeprotokoll – Gerät hinzufügen",
        "MB-00003",
        "F2LXK0ABCD",
        "SIM-Karte",
        "Ich bestätige den Erhalt",
    ]:
        assert expected in text
    assert "MB-00001" not in text


def test_golden_swap_has_two_tables(session_factory: SessionFactory, clock: FakeClock) -> None:
    text = pdf_text(render(session_factory, clock, ProtocolType.SWAP))

    for expected in [
        *COMMON,
        "Geräteübergabeprotokoll – Gerätetausch",
        "Ausgegeben",
        "Zurückgenommen",
        "MB-00001",
        "MB-00004",
        "PF1OLD999",
        "Gebrauchsspuren",
        "Kratzer am Deckel",
        "Akku des Altgeräts schwach",
        "sowie die Rückgabe der unter „Zurückgenommen“ angeführten Geräte",
    ]:
        assert expected in text
    assert text.index("Ausgegeben") < text.index("MB-00001") < text.index("MB-00004")


def test_golden_offboarding_highlights_missing_assets(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    text = pdf_text(render(session_factory, clock, ProtocolType.OFFBOARDING))

    for expected in [
        *COMMON,
        "Geräteübergabeprotokoll – Offboarding",
        "Status",
        "zurückgegeben",
        "fehlt",
        "beschädigt",
        "Displayriss",
        "Nicht zurückgegeben",
        "Ich bestätige die Rückgabe der als „zurückgegeben“ markierten Geräte",
    ]:
        assert expected in text
    missing_block = text[text.index("Nicht zurückgegeben") :]
    assert "MB-00003" in missing_block
    assert "F2LXK0ABCD" in missing_block


def test_signature_image_is_embedded(session_factory: SessionFactory, clock: FakeClock) -> None:
    pdf = render(session_factory, clock, ProtocolType.ADD)

    images = [image for page in PdfReader(io.BytesIO(pdf)).pages for image in page.images]
    assert len(images) == 1


def test_pdf_is_a4_with_text_of_at_least_10_pt(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    reader = PdfReader(io.BytesIO(render(session_factory, clock, ProtocolType.OFFBOARDING)))
    page = reader.pages[0]
    sizes: list[float] = []

    def visitor(text: str, cm: list[float], tm: list[float], font: object, size: float) -> None:
        if text.strip():
            sizes.append(abs(size * tm[3] * cm[3]) if tm and cm else size)

    page.extract_text(visitor_text=visitor)

    width, height = float(page.mediabox.width), float(page.mediabox.height)
    assert (round(width), round(height)) == (595, 842)
    assert sizes
    assert min(sizes) >= 9.99


def test_long_protocols_paginate_with_page_numbers(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    from app.db.models import AssetCache
    from tests.factories import ACCOUNT

    with session_scope(session_factory) as session:
        for asset_id in range(100, 170):
            session.add(
                AssetCache(
                    asset_id=asset_id,
                    asset_tag=f"MB-{asset_id:05d}",
                    name=f"Gerät {asset_id}",
                    model_name="Modell",
                    serial=f"SN{asset_id}",
                    category_name="Zubehör",
                    assigned_to=ACCOUNT,
                    synced_at=clock.now(),
                )
            )
        data = DraftInput([ItemInput(i, Direction.OUT) for i in range(100, 170)], [], "")
        protocol = make_signed(session, clock, ProtocolType.ONBOARDING, data=data)
        pdf = render_pdf(protocol, config=CONFIG, texts=TEXTS, signature=protocol.signature_png)

    reader = PdfReader(io.BytesIO(pdf))
    assert len(reader.pages) >= 2
    total = len(reader.pages)
    assert f"Seite 1 von {total}" in pdf_text(pdf)
    assert f"Seite {total} von {total}" in pdf_text(pdf)
    assert "UEB-2026-0001" in re.sub(r"\s+", " ", reader.pages[-1].extract_text())


def test_user_text_cannot_inject_markup_or_fetch_resources(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    data = DraftInput(
        [ItemInput(1, Direction.OUT, note='<img src="http://169.254.169.254/x"><b>fett</b>')],
        [],
        '<link rel="stylesheet" href="file:///etc/passwd"> & Co.',
    )
    with session_scope(session_factory) as session:
        protocol = make_signed(session, clock, ProtocolType.ONBOARDING, data=data)
        pdf = render_pdf(protocol, config=CONFIG, texts=TEXTS, signature=protocol.signature_png)

    text = pdf_text(pdf)
    assert "<b>fett</b>" in text  # shown literally, not interpreted
    assert "& Co." in text
    assert len([i for p in PdfReader(io.BytesIO(pdf)).pages for i in p.images]) == 1


@pytest.mark.parametrize(
    ("ptype", "name", "expected"),
    [
        (ProtocolType.SWAP, "Max Muster", "2026-12-18_Tausch_Muster_Max_UEB-2026-0001.pdf"),
        (
            ProtocolType.ONBOARDING,
            "Jürgen Österreicher",
            "2026-12-18_Onboarding_Oesterreicher_Juergen_UEB-2026-0001.pdf",
        ),
        (
            ProtocolType.OFFBOARDING,
            "Anna Maria Groß-Šimić",
            "2026-12-18_Offboarding_Gross-Simic_Anna-Maria_UEB-2026-0001.pdf",
        ),
        (ProtocolType.ADD, "../../etc/passwd", "2026-12-18_Ausgabe_etcpasswd_UEB-2026-0001.pdf"),
    ],
)
def test_filename(
    session_factory: SessionFactory,
    clock: FakeClock,
    ptype: ProtocolType,
    name: str,
    expected: str,
) -> None:
    with session_scope(session_factory) as session:
        protocol = make_signed(session, clock, ptype, name=name)

        filename = pdf_filename(protocol, CONFIG.timezone)

    assert filename == expected
    assert re.fullmatch(r"[A-Za-z0-9_\-]+\.pdf", filename)


def test_transliterate() -> None:
    assert transliterate("Äpfel Öl Übermaß straße") == "Aepfel-Oel-Uebermass-strasse"
    assert transliterate("Šimić Çelik Ñandú") == "Simic-Celik-Nandu"
    assert transliterate("日本") == ""


def test_create_pdf_stores_file_hash_and_drops_the_signature(
    session_factory: SessionFactory, clock: FakeClock, tmp_path: Path
) -> None:
    with session_scope(session_factory) as session:
        protocol = make_signed(session, clock, ProtocolType.SWAP)
        protocol_id = protocol.id

        path = create_pdf(session, protocol, pdf_dir=tmp_path, config=CONFIG, texts=TEXTS)

    with session_scope(session_factory) as session:
        stored = session.get(Protocol, protocol_id)
        assert stored is not None
        assert stored.status == Status.PDF_CREATED
        assert stored.signature_png is None
        assert stored.pdf_path == path.name
        assert stored.pdf_sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert path.parent == tmp_path
    assert path.read_bytes().startswith(b"%PDF")
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_create_pdf_refuses_unsigned_protocols(
    session_factory: SessionFactory, clock: FakeClock, tmp_path: Path
) -> None:
    from app.services.protocols import InvalidTransition

    with session_scope(session_factory) as session:
        protocol = make_draft(session, clock, ProtocolType.ADD)
        with pytest.raises(InvalidTransition):
            create_pdf(session, protocol, pdf_dir=tmp_path / "pdf", config=CONFIG, texts=TEXTS)
    assert not (tmp_path / "pdf").exists()


def test_conditions_enum_is_complete_in_pdf_labels() -> None:
    from app.services.protocols import CONDITION_LABELS

    assert set(CONDITION_LABELS) == set(Condition)


def test_pdf_states_the_policy_version_the_employee_confirmed(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    with session_scope(session_factory) as session:
        protocol = make_signed(session, clock, ProtocolType.ONBOARDING)
        newer = TEXTS.model_copy(update={"policy_version": "9.9"})  # texts changed afterwards
        text = pdf_text(
            render_pdf(protocol, config=CONFIG, texts=newer, signature=protocol.signature_png)
        )

    assert f"(Version {TEXTS.policy_version})" in text
    assert "9.9" not in text


def test_every_asset_table_has_the_condition_column(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    onboarding = pdf_text(render(session_factory, clock, ProtocolType.ONBOARDING))

    header = onboarding[onboarding.index("Asset-Tag") : onboarding.index("MB-00001")]
    for column in ["Bezeichnung", "Modell", "Seriennummer", "Kategorie", "Zustand", "Bemerkung"]:
        assert column in header


def test_very_long_names_still_give_a_valid_file_name(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    with session_scope(session_factory) as session:
        protocol = make_signed(session, clock, ProtocolType.ADD, name=f"{'A' * 150} {'B' * 300}")

        assert len(pdf_filename(protocol, CONFIG.timezone)) < 200


def test_protocol_snapshots_the_name_parts_of_the_person(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    from app.db.models import Person
    from app.services.outbox import employee_folder
    from app.services.protocols import Direction, DraftInput, ItemInput, create_draft, sign_protocol
    from tests.factories import ACCOUNT, seed_employee

    with session_scope(session_factory) as session:
        seed_employee(session, clock, name="Max van der Berg")
        person = session.get(Person, ACCOUNT)
        assert person is not None
        person.given_name, person.surname = "Maximilian", "Berg"
        protocol = create_draft(
            session,
            ptype=ProtocolType.ONBOARDING,
            employee=person,
            it_user_upn="ida.it@example.test",
            it_user_name="Ida IT",
            data=DraftInput([ItemInput(1, Direction.OUT)], [], ""),
            config=CONFIG,
            texts=TEXTS,
            clock=clock,
        )
        sign_protocol(session, protocol, b"png", clock)
        person.given_name, person.surname = "Später", "Geändert"  # the protocol keeps its own copy

        assert (protocol.employee_given_name, protocol.employee_surname) == ("Maximilian", "Berg")
        assert pdf_filename(protocol, CONFIG.timezone) == (
            "2026-12-18_Onboarding_Berg_Maximilian_UEB-2026-0001.pdf"
        )
        assert employee_folder(protocol) == "Berg_Maximilian"


def test_name_with_particles_is_filed_under_the_full_surname(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    with session_scope(session_factory) as session:
        protocol = make_signed(session, clock, ProtocolType.ADD, name="Max van der Berg")

        assert pdf_filename(protocol, CONFIG.timezone) == (
            "2026-12-18_Ausgabe_van-der-Berg_Max_UEB-2026-0001.pdf"
        )


def test_tables_follow_the_parties_block_without_a_hole(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    """Regression: a grid inside the flex row made WeasyPrint reserve twice the height."""
    reader = PdfReader(io.BytesIO(render(session_factory, clock, ProtocolType.SWAP)))
    positions: dict[str, float] = {}

    def visitor(text: str, cm: list[float], tm: list[float], font: object, size: float) -> None:
        for key in ("Abfüllung", "Ausgegeben"):
            if text.strip().startswith(key):
                positions.setdefault(key, tm[5])

    reader.pages[0].extract_text(visitor_text=visitor)

    gap = abs(positions["Ausgegeben"] - positions["Abfüllung"])
    assert 20 < gap < 55  # one line plus the heading's margin, in points
