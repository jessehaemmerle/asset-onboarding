"""Fill a development database with made-up people and assets.

    ENV=dev python scripts/dev_seed.py

Refuses to run unless ENV=dev. Nothing here talks to AssetIT.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.clock import SystemClock
from app.db.migrate import upgrade_to_head
from app.db.models import AssetCache
from app.db.session import create_db_engine, create_session_factory, session_scope
from app.integrations.persons import PersonInfo
from app.services.people import upsert_person
from app.settings import Settings

PEOPLE = [
    ("712020:00000000-0000-4000-8000-000000000001", "Jürgen Österreicher", "Abfüllung"),
    ("712020:00000000-0000-4000-8000-000000000002", "Anna Maria Huber", "Vertrieb"),
    ("712020:00000000-0000-4000-8000-000000000003", "Max Muster", "Brauerei"),
]
ASSETS = [
    (1, "MB-00001", "ThinkPad T14 Gen 5", "Lenovo T14 Gen 5", "PF4ABCDE", "Laptop", 0),
    (2, "MB-00002", "Dell U2724D", "Dell UltraSharp 27", "CN0XYZ12", "Monitor", 0),
    (3, "MB-00003", "iPhone 15", "Apple iPhone 15", "F2LXK0ABCD", "Smartphone", 0),
    (4, "MB-00004", "ThinkPad T490", "Lenovo T490", "PF1OLD999", "Laptop", 0),
    (5, "MB-00005", "Surface Pro 9", "Microsoft Surface Pro 9", "0F3SP9XX", "Tablet", 1),
    (6, "MB-00006", "Jabra Evolve2 65", "Jabra Evolve2 65", "JB65A001", "Headset", 1),
    (7, "MB-00007", "ThinkPad L14", "Lenovo L14 Gen 4", "PF5LLL14", "Laptop", 2),
    (8, "MB-00008", "ThinkPad X1 Carbon", "Lenovo X1 Carbon Gen 9", "PF2X1C09", "Laptop", None),
]


def main() -> int:
    settings = Settings()
    if not settings.is_dev:
        print("Nur mit ENV=dev.", file=sys.stderr)
        return 1
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    upgrade_to_head(settings.database_url)
    engine = create_db_engine(settings.database_url)
    clock = SystemClock()
    with session_scope(create_session_factory(engine)) as session:
        for index, (account, name, department) in enumerate(PEOPLE, start=1):
            email = f"person{index}@example.invalid"
            upsert_person(session, PersonInfo(account, name, email, department=department), clock)
        for asset_id, tag, name, model, serial, category, owner in ASSETS:
            row = session.get(AssetCache, asset_id) or AssetCache(
                asset_id=asset_id, synced_at=clock.now()
            )
            row.asset_tag, row.name, row.model_name = tag, name, model
            row.serial, row.category_name, row.status_name = serial, category, "Deployable"
            row.assigned_to = PEOPLE[owner][0] if owner is not None else None
            row.synced_at = clock.now()
            session.add(row)
        session.add(
            AssetCache(
                asset_id=9,
                asset_tag="MB-00009",
                name="Dockingstation",
                model_name="Lenovo USB-C Dock",
                serial="DK99",
                category_name="Zubehör",
                assigned_to="712020:00000000-0000-4000-8000-000000000099",
                synced_at=clock.now(),
            )
        )
    engine.dispose()
    print(f"{len(PEOPLE)} Personen und {len(ASSETS) + 1} Geräte in {settings.database_url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
