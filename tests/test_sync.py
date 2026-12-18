from __future__ import annotations

import asyncio
import copy
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select

from app.db.models import AssetCache, SyncState
from app.db.session import SessionFactory, session_scope
from app.integrations.assetit import AssetITClient, AssetITError, RateLimiter
from app.services.sync import SyncService
from app.settings import SyncConfig
from tests.conftest import FakeClock, load_fixture

BASE = "https://assetit.test"
ASSETS = f"{BASE}/ast-forge/assets"
PERSON = "712020:1142faae-b866-40f8-9434-64f03efe35c7"
T0 = datetime(2026, 12, 18, 8, 0, tzinfo=UTC)


def asset(i: int, *, updated: datetime = T0, **overrides: Any) -> dict[str, Any]:
    item = copy.deepcopy(load_fixture("assetit/asset.json"))
    item.update(
        id=i,
        assetTag=f"MB-{i:05d}",
        name=f"Gerät {i}",
        serial=f"SN{i}",
        assignedTo=PERSON,
        updatedAt=updated.isoformat().replace("+00:00", "Z"),
    )
    item.update(overrides)
    return item


def page(values: list[dict[str, Any]], total: int | None = None, offset: int = 0) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "limit": 100,
            "offset": offset,
            "total": len(values) if total is None else total,
            "values": values,
        },
    )


@pytest.fixture
async def http() -> Any:
    async with httpx.AsyncClient(base_url=BASE) as client:
        yield client


@pytest.fixture
def lookups() -> dict[str, respx.Route]:
    respx.post(f"{BASE}/ast-forge/v1/apikeys/authenticate").respond(json="tok")
    return {
        "models": respx.get(f"{BASE}/ast-forge/models").respond(
            json=load_fixture("assetit/models.json")
        ),
        "categories": respx.get(f"{BASE}/ast-forge/categories").respond(
            json=load_fixture("assetit/categories.json")
        ),
        "status": respx.get(f"{BASE}/ast-forge/status").respond(
            json=load_fixture("assetit/status.json")
        ),
    }


def make_service(
    clock: FakeClock,
    session_factory: SessionFactory,
    http: httpx.AsyncClient,
    **config: Any,
) -> SyncService:
    client = AssetITClient(
        client_id="cid",
        client_secret="csecret",
        http=http,
        limiter=RateLimiter(4.0, clock),
        clock=clock,
    )
    return SyncService(client, session_factory, clock, SyncConfig(**config))


def cached(session_factory: SessionFactory) -> dict[int, AssetCache]:
    with session_scope(session_factory) as session:
        return {row.asset_id: row for row in session.scalars(select(AssetCache))}


def state(session_factory: SessionFactory, key: str) -> str | None:
    with session_scope(session_factory) as session:
        row = session.get(SyncState, key)
        return row.value if row else None


@respx.mock
async def test_full_sync_stores_assets_with_resolved_names(
    clock: FakeClock, session_factory: SessionFactory, http: httpx.AsyncClient, lookups: Any
) -> None:
    respx.get(ASSETS).mock(return_value=page(load_fixture("assetit/assets_page.json")["values"]))

    result = await make_service(clock, session_factory, http).full_sync()

    rows = cached(session_factory)
    assert result.mode == "full"
    assert result.assets == 5
    assert rows[1001].asset_tag == "MB-00001"
    assert rows[1001].model_name == "MacBook Air (M1 2020)"
    assert rows[1001].category_name == "Laptop"  # via the model lookup
    assert rows[1001].status_name == "Deployable"
    assert rows[1001].assigned_to == PERSON
    assert rows[1002].category_name == "Monitor"
    assert rows[1003].category_name == "Smartphone"  # model has no embedded category
    assert rows[1004].name == ""
    assert rows[1004].assigned_to is None
    assert state(session_factory, "last_full_sync") is not None


@respx.mock
async def test_full_sync_pages_through_everything(
    clock: FakeClock, session_factory: SessionFactory, http: httpx.AsyncClient, lookups: Any
) -> None:
    respx.get(ASSETS).mock(
        side_effect=[
            page([asset(i) for i in range(1, 101)], total=150),
            page([asset(i) for i in range(101, 151)], total=150, offset=100),
        ]
    )

    result = await make_service(clock, session_factory, http).full_sync()

    assert result.assets == 150
    assert len(cached(session_factory)) == 150


@respx.mock
async def test_full_sync_removes_assets_that_disappeared(
    clock: FakeClock, session_factory: SessionFactory, http: httpx.AsyncClient, lookups: Any
) -> None:
    respx.get(ASSETS).mock(side_effect=[page([asset(1), asset(2)]), page([asset(2)])])
    service = make_service(clock, session_factory, http)

    await service.full_sync()
    result = await service.full_sync()

    assert set(cached(session_factory)) == {2}
    assert result.removed == 1


@respx.mock
async def test_failed_full_sync_keeps_existing_cache(
    clock: FakeClock, session_factory: SessionFactory, http: httpx.AsyncClient, lookups: Any
) -> None:
    respx.get(ASSETS).mock(
        side_effect=[
            page([asset(i) for i in range(1, 101)], total=120),
            page([asset(i) for i in range(101, 121)], total=120, offset=100),
            page([asset(i) for i in range(1, 101)], total=120),
            httpx.Response(500),
        ]
    )
    service = make_service(clock, session_factory, http)
    await service.full_sync()

    with pytest.raises(AssetITError):
        await service.full_sync()

    assert len(cached(session_factory)) == 120
    assert "AssetITError" in (state(session_factory, "last_sync_error") or "")


@respx.mock
async def test_empty_answer_keeps_the_cache_and_counts_as_a_failed_sync(
    clock: FakeClock, session_factory: SessionFactory, http: httpx.AsyncClient, lookups: Any
) -> None:
    respx.get(ASSETS).mock(side_effect=[page([asset(1), asset(2)]), page([])])
    service = make_service(clock, session_factory, http)
    await service.full_sync()
    first_sync = service.status().last_full
    clock.advance(minutes=10)

    with pytest.raises(AssetITError, match="no assets"):
        await service.full_sync()

    assert set(cached(session_factory)) == {1, 2}
    status = service.status()
    assert status.last_full == first_sync  # "Stand: vor X Min." must not claim a fresh state
    assert status.last_error is not None


@respx.mock
async def test_empty_answer_is_fine_for_an_empty_installation(
    clock: FakeClock, session_factory: SessionFactory, http: httpx.AsyncClient, lookups: Any
) -> None:
    respx.get(ASSETS).mock(return_value=page([]))

    result = await make_service(clock, session_factory, http).full_sync()

    assert result.assets == 0


@respx.mock
async def test_lookups_are_fetched_at_most_once_a_day(
    clock: FakeClock, session_factory: SessionFactory, http: httpx.AsyncClient, lookups: Any
) -> None:
    respx.get(ASSETS).mock(return_value=page([asset(1)]))
    service = make_service(clock, session_factory, http)

    await service.full_sync()
    await service.full_sync()
    assert lookups["models"].call_count == 1

    clock.advance(hours=25)
    await service.full_sync()
    assert lookups["models"].call_count == 2


@respx.mock
async def test_refresh_does_a_full_sync_while_incremental_is_disabled(
    clock: FakeClock, session_factory: SessionFactory, http: httpx.AsyncClient, lookups: Any
) -> None:
    route = respx.get(ASSETS).mock(return_value=page([asset(1)]))

    result = await make_service(clock, session_factory, http).refresh()

    assert result.mode == "full"
    assert "sort" not in route.calls.last.request.url.params


@respx.mock
async def test_incremental_sync_stops_at_the_watermark(
    clock: FakeClock, session_factory: SessionFactory, http: httpx.AsyncClient, lookups: Any
) -> None:
    old = [asset(i, updated=T0 - timedelta(days=i)) for i in range(1, 151)]
    changed = asset(150, updated=T0 + timedelta(hours=1), name="Neu zugewiesen", assignedTo=None)
    newest_first = [changed, *old[:99]]
    route = respx.get(ASSETS).mock(
        side_effect=[
            page(old[:100], total=150),
            page(old[100:], total=150, offset=100),
            page(newest_first, total=150),
        ]
    )
    service = make_service(clock, session_factory, http, incremental_enabled=True)
    await service.full_sync()

    result = await service.incremental_sync()

    assert result.mode == "incremental"
    # The changed asset plus the one sharing the watermark timestamp (re-applied on purpose: it
    # may have changed again within the same second after the previous fetch).
    assert result.assets == 2
    assert route.call_count == 3  # one page was enough
    assert route.calls.last.request.url.params["sort"] == "-updatedAt"
    rows = cached(session_factory)
    assert rows[150].name == "Neu zugewiesen"
    assert rows[150].assigned_to is None
    assert len(rows) == 150
    assert state(session_factory, "last_incremental_sync") is not None


@respx.mock
async def test_incremental_falls_back_to_full_when_sort_is_ignored(
    clock: FakeClock, session_factory: SessionFactory, http: httpx.AsyncClient, lookups: Any
) -> None:
    unsorted = [
        asset(1, updated=T0 - timedelta(days=3)),
        asset(2, updated=T0 + timedelta(hours=2)),
        asset(3, updated=T0 - timedelta(days=1)),
    ]
    route = respx.get(ASSETS).mock(return_value=page(unsorted))
    service = make_service(clock, session_factory, http, incremental_enabled=True)
    await service.full_sync()

    result = await service.incremental_sync()

    assert result.mode == "full"
    assert "sort" not in route.calls.last.request.url.params


@respx.mock
async def test_first_incremental_without_watermark_is_a_full_sync(
    clock: FakeClock, session_factory: SessionFactory, http: httpx.AsyncClient, lookups: Any
) -> None:
    respx.get(ASSETS).mock(return_value=page([asset(1)]))

    result = await make_service(
        clock, session_factory, http, incremental_enabled=True
    ).incremental_sync()

    assert result.mode == "full"


@respx.mock
async def test_concurrent_refreshes_share_one_sync(
    clock: FakeClock, session_factory: SessionFactory, http: httpx.AsyncClient, lookups: Any
) -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)  # yield, so the other callers arrive while the sync is running
        return page([asset(1)])

    route = respx.get(ASSETS).mock(side_effect=slow)
    service = make_service(clock, session_factory, http)

    results = await asyncio.gather(service.refresh(), service.refresh(), service.refresh())

    assert route.call_count == 1
    assert {r.assets for r in results} == {1}


@respx.mock
async def test_status_reports_freshness_and_count(
    clock: FakeClock, session_factory: SessionFactory, http: httpx.AsyncClient, lookups: Any
) -> None:
    respx.get(ASSETS).mock(return_value=page([asset(1), asset(2)]))
    service = make_service(clock, session_factory, http)
    assert service.status().last_sync is None

    await service.full_sync()
    clock.advance(minutes=7)

    status = service.status()
    assert status.asset_count == 2
    assert status.running is False
    assert status.last_error is None
    assert status.last_sync is not None
    assert 6 <= status.age_minutes(clock.now()) <= 8


@respx.mock
async def test_live_lookup_stores_hits_in_the_cache(
    clock: FakeClock, session_factory: SessionFactory, http: httpx.AsyncClient, lookups: Any
) -> None:
    route = respx.get(ASSETS).mock(
        return_value=page([asset(77, serial="ALT-777", assignedTo=None)])
    )

    ids = await make_service(clock, session_factory, http).lookup("ALT-777")

    assert ids == [77]
    assert route.calls.last.request.url.params["query"] == "ALT-777"
    assert route.calls.last.request.url.params["limit"] == "10"
    assert cached(session_factory)[77].serial == "ALT-777"
    assert lookups["models"].call_count == 0  # a search must not trigger the daily lookups
