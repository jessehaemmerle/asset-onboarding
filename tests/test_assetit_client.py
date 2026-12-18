from __future__ import annotations

import asyncio
import copy
import re
from itertools import pairwise
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from app.integrations.assetit import (
    AssetITAuthError,
    AssetITClient,
    AssetITError,
    AssetITRateLimitError,
    RateLimiter,
)
from tests.conftest import FakeClock, load_fixture

BASE = "https://assetit.test"
AUTH = f"{BASE}/ast-forge/v1/apikeys/authenticate"
ASSETS = f"{BASE}/ast-forge/assets"
INTERVAL = 4.0


def make_client(clock: FakeClock, http: httpx.AsyncClient, **kwargs: Any) -> AssetITClient:
    return AssetITClient(
        client_id="cid",
        client_secret="csecret",
        http=http,
        limiter=RateLimiter(INTERVAL, clock),
        clock=clock,
        **kwargs,
    )


@pytest.fixture
async def http() -> Any:
    async with httpx.AsyncClient(base_url=BASE) as client:
        yield client


def asset_page(offset: int, count: int, total: int) -> dict[str, Any]:
    template = load_fixture("assetit/asset.json")
    values = []
    for i in range(offset, offset + count):
        item = copy.deepcopy(template)
        item.update(id=i + 1, assetTag=f"MB-{i + 1:05d}")
        values.append(item)
    return {"limit": 100, "offset": offset, "total": total, "values": values}


def record_times(clock: FakeClock, times: list[float], response: httpx.Response) -> Any:
    def side_effect(request: httpx.Request) -> httpx.Response:
        times.append(clock.monotonic())
        return response

    return side_effect


@respx.mock
async def test_authenticates_with_api_key_and_sends_jwt_header(
    clock: FakeClock, http: httpx.AsyncClient
) -> None:
    auth = respx.post(AUTH).respond(json="tok-1")
    assets = respx.get(ASSETS).respond(json=load_fixture("assetit/assets_page.json"))

    page = await make_client(clock, http).list_assets()

    assert auth.calls.last.request.content == b'{"clientId":"cid","clientSecret":"csecret"}'
    assert assets.calls.last.request.headers["authorization"] == "JWT tok-1"
    assert [a.asset_tag for a in page.values][:2] == ["MB-00001", "MB-00002"]


@respx.mock
async def test_token_is_cached_between_requests(clock: FakeClock, http: httpx.AsyncClient) -> None:
    auth = respx.post(AUTH).respond(json="tok-1")
    respx.get(ASSETS).respond(json=asset_page(0, 1, 1))
    client = make_client(clock, http)

    await client.list_assets()
    await client.list_assets()

    assert auth.call_count == 1


@respx.mock
async def test_iterates_all_pages_until_total_is_reached(
    clock: FakeClock, http: httpx.AsyncClient
) -> None:
    respx.post(AUTH).respond(json="tok")
    route = respx.get(ASSETS).mock(
        side_effect=[
            httpx.Response(200, json=asset_page(0, 100, 250)),
            httpx.Response(200, json=asset_page(100, 100, 250)),
            httpx.Response(200, json=asset_page(200, 50, 250)),
        ]
    )

    assets = [a async for page in make_client(clock, http).iter_asset_pages() for a in page.values]

    assert len(assets) == 250
    offsets = [call.request.url.params["offset"] for call in route.calls]
    assert offsets == ["0", "100", "200"]
    assert {call.request.url.params["limit"] for call in route.calls} == {"100"}


@respx.mock
async def test_pagination_stops_on_short_page_when_total_is_missing(
    clock: FakeClock, http: httpx.AsyncClient
) -> None:
    respx.post(AUTH).respond(json="tok")
    first, second = asset_page(0, 100, 0), asset_page(100, 30, 0)
    del first["total"], second["total"]
    route = respx.get(ASSETS).mock(
        side_effect=[httpx.Response(200, json=first), httpx.Response(200, json=second)]
    )

    pages = [page async for page in make_client(clock, http).iter_asset_pages()]

    assert route.call_count == 2
    assert sum(len(p.values) for p in pages) == 130


@respx.mock
async def test_reauthenticates_once_on_401(clock: FakeClock, http: httpx.AsyncClient) -> None:
    auth = respx.post(AUTH).mock(
        side_effect=[httpx.Response(200, json="old"), httpx.Response(200, json="new")]
    )
    assets = respx.get(ASSETS).mock(
        side_effect=[
            httpx.Response(401, text="<html>Unauthorized</html>"),
            httpx.Response(200, json=asset_page(0, 1, 1)),
        ]
    )

    page = await make_client(clock, http).list_assets()

    assert len(page.values) == 1
    assert auth.call_count == 2
    assert [c.request.headers["authorization"] for c in assets.calls] == ["JWT old", "JWT new"]


@respx.mock
async def test_second_401_after_reauth_fails_instead_of_looping(
    clock: FakeClock, http: httpx.AsyncClient
) -> None:
    auth = respx.post(AUTH).respond(json="tok")
    assets = respx.get(ASSETS).respond(401, text="<html>Unauthorized</html>")

    with pytest.raises(AssetITAuthError):
        await make_client(clock, http).list_assets()

    assert auth.call_count == 2
    assert assets.call_count == 2


@respx.mock
async def test_rejected_credentials_raise_auth_error(
    clock: FakeClock, http: httpx.AsyncClient
) -> None:
    respx.post(AUTH).respond(400, json={"errors": {"message": "Invalid client"}})

    with pytest.raises(AssetITAuthError):
        await make_client(clock, http).list_assets()


@respx.mock
async def test_429_backs_off_exponentially_then_succeeds(
    clock: FakeClock, http: httpx.AsyncClient
) -> None:
    respx.post(AUTH).respond(json="tok")
    times: list[float] = []
    responses = iter(
        [httpx.Response(429), httpx.Response(429), httpx.Response(200, json=asset_page(0, 1, 1))]
    )

    def side_effect(request: httpx.Request) -> httpx.Response:
        times.append(clock.monotonic())
        return next(responses)

    respx.get(ASSETS).mock(side_effect=side_effect)

    page = await make_client(clock, http).list_assets()

    assert len(page.values) == 1
    gaps = [b - a for a, b in pairwise(times)]
    assert gaps == [8.0, 16.0]


@respx.mock
async def test_429_honours_retry_after_header(clock: FakeClock, http: httpx.AsyncClient) -> None:
    respx.post(AUTH).respond(json="tok")
    times: list[float] = []
    responses = iter(
        [
            httpx.Response(429, headers={"Retry-After": "30"}),
            httpx.Response(200, json=asset_page(0, 1, 1)),
        ]
    )

    def side_effect(request: httpx.Request) -> httpx.Response:
        times.append(clock.monotonic())
        return next(responses)

    respx.get(ASSETS).mock(side_effect=side_effect)

    await make_client(clock, http).list_assets()

    assert times[1] - times[0] == 30.0


@respx.mock
async def test_gives_up_after_repeated_429(clock: FakeClock, http: httpx.AsyncClient) -> None:
    respx.post(AUTH).respond(json="tok")
    route = respx.get(ASSETS).respond(429)

    with pytest.raises(AssetITRateLimitError):
        await make_client(clock, http, max_rate_limit_retries=3).list_assets()

    assert route.call_count == 4


@respx.mock
async def test_requests_are_spaced_by_the_rate_limit_including_authenticate(
    clock: FakeClock, http: httpx.AsyncClient
) -> None:
    times: list[float] = []
    respx.post(AUTH).mock(side_effect=record_times(clock, times, httpx.Response(200, json="tok")))
    respx.get(ASSETS).mock(
        side_effect=record_times(clock, times, httpx.Response(200, json=asset_page(0, 1, 1)))
    )
    client = make_client(clock, http)

    for _ in range(3):
        await client.list_assets()

    assert times == [0.0, 4.0, 8.0, 12.0]


@respx.mock
async def test_concurrent_callers_never_overlap_and_keep_the_interval(
    clock: FakeClock, http: httpx.AsyncClient
) -> None:
    respx.post(AUTH).respond(json="tok")
    in_flight = 0
    max_in_flight = 0
    times: list[float] = []

    async def side_effect(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        times.append(clock.monotonic())
        await asyncio.sleep(0)  # give other tasks a chance to barge in
        in_flight -= 1
        return httpx.Response(200, json=asset_page(0, 1, 1))

    respx.get(ASSETS).mock(side_effect=side_effect)
    client = make_client(clock, http)

    await asyncio.gather(*(client.list_assets() for _ in range(4)))

    assert max_in_flight == 1
    assert all(b - a >= INTERVAL for a, b in pairwise(times))


async def test_interval_is_measured_from_the_end_of_the_previous_request(clock: FakeClock) -> None:
    limiter = RateLimiter(INTERVAL, clock)
    starts: list[float] = []

    for _ in range(2):
        async with limiter.slot():
            starts.append(clock.monotonic())
            await clock.sleep(1.5)  # slow request

    assert starts == [0.0, 5.5]


async def test_limiters_sharing_a_lock_file_respect_one_budget(
    clock: FakeClock, tmp_path: Path
) -> None:
    """The CLI and the server are separate processes using the same API key."""
    lock = tmp_path / "assetit.lock"
    server, cli = (
        RateLimiter(INTERVAL, clock, lock_path=lock),
        RateLimiter(INTERVAL, clock, lock_path=lock),
    )

    async with server.slot():
        pass
    async with cli.slot():
        started = clock.monotonic()

    assert started == INTERVAL


async def test_rate_limiter_rejects_intervals_below_the_api_limit(clock: FakeClock) -> None:
    with pytest.raises(ValueError, match="4"):
        RateLimiter(1.0, clock)


@respx.mock
async def test_parser_tolerates_nulls_unknown_fields_and_bad_items(
    clock: FakeClock, http: httpx.AsyncClient
) -> None:
    respx.post(AUTH).respond(json="tok")
    payload = load_fixture("assetit/assets_page.json")
    payload["values"] += [{"name": "no id"}, "garbage", None]
    payload["somethingNew"] = {"x": 1}
    respx.get(ASSETS).respond(json=payload)

    page = await make_client(clock, http).list_assets()

    by_id = {a.id: a for a in page.values}
    assert len(page.values) == 5
    assert page.skipped == 3
    assert by_id[1003].model_id == 9604  # string in the payload
    assert by_id[1004].name is None
    assert by_id[1004].assigned_to is None
    assert by_id[1004].updated_at is None
    assert by_id[1005].assigned_to is None  # integer = not a person
    assert by_id[1005].serial == "12345678"
    assert by_id[1001].assigned_to == "712020:1142faae-b866-40f8-9434-64f03efe35c7"
    assert by_id[1001].model_name == "MacBook Air (M1 2020)"
    assert by_id[1001].raw["supplierId"] == 1742


@respx.mock
async def test_token_may_also_arrive_wrapped_in_an_object(
    clock: FakeClock, http: httpx.AsyncClient
) -> None:
    respx.post(AUTH).respond(json={"token": "wrapped"})
    assets = respx.get(ASSETS).respond(json=asset_page(0, 1, 1))

    await make_client(clock, http).list_assets()

    assert assets.calls.last.request.headers["authorization"] == "JWT wrapped"


@respx.mock
async def test_get_asset_returns_none_for_404(clock: FakeClock, http: httpx.AsyncClient) -> None:
    respx.post(AUTH).respond(json="tok")
    respx.get(f"{ASSETS}/7").respond(404, json=load_fixture("assetit/error_404.json"))
    respx.get(f"{ASSETS}/164935").respond(json=load_fixture("assetit/asset.json"))
    client = make_client(clock, http)

    assert await client.get_asset(7) is None
    found = await client.get_asset(164935)
    assert found is not None
    assert found.asset_tag == "DS-00076"


@respx.mock
async def test_search_returns_plain_list(clock: FakeClock, http: httpx.AsyncClient) -> None:
    respx.post(AUTH).respond(json="tok")
    route = respx.get(f"{ASSETS}/search").respond(json=load_fixture("assetit/assets_search.json"))

    found = await make_client(clock, http).search_assets("MB-00001")

    assert route.calls.last.request.url.params["query"] == "MB-00001"
    assert [a.id for a in found] == [1001]


@respx.mock
async def test_lookups_resolve_category_through_the_model(
    clock: FakeClock, http: httpx.AsyncClient
) -> None:
    respx.post(AUTH).respond(json="tok")
    respx.get(f"{BASE}/ast-forge/models").respond(json=load_fixture("assetit/models.json"))
    respx.get(f"{BASE}/ast-forge/categories").respond(json=load_fixture("assetit/categories.json"))
    respx.get(f"{BASE}/ast-forge/status").respond(json=load_fixture("assetit/status.json"))
    client = make_client(clock, http)

    models = {m.id: m for m in await client.list_models()}
    categories = {c.id: c.name for c in await client.list_categories()}
    statuses = {s.id: s.name for s in await client.list_statuses()}

    assert models[9603].category_name == "Laptop"
    assert models[9604].category_name is None
    assert models[9604].category_id == 12
    assert categories[12] == "Smartphone"
    assert statuses[1] == "Deployable"


@respx.mock
async def test_server_errors_surface_without_leaking_the_body(
    clock: FakeClock, http: httpx.AsyncClient
) -> None:
    respx.post(AUTH).respond(json="tok")
    respx.get(ASSETS).respond(500, text="stack trace with secrets")

    with pytest.raises(AssetITError) as excinfo:
        await make_client(clock, http).list_assets()

    assert excinfo.value.status_code == 500
    assert "secrets" not in str(excinfo.value)


def test_client_source_contains_no_writing_http_verbs() -> None:
    """CLAUDE.md rule 1: AssetIT is read-only. Only `authenticate` may POST."""
    source = Path("app/integrations/assetit.py").read_text(encoding="utf-8")

    assert not re.findall(r"\.(put|patch|delete)\(|\"(PUT|PATCH|DELETE)\"", source)
    assert len(re.findall(r"\.post\(", source)) == 1
    assert "/apikeys/authenticate" in source
    assert not re.findall(r"\.request\(|\.send\(|\.stream\(", source)
