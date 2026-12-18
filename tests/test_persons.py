from __future__ import annotations

from typing import Any

import httpx
import pytest
import respx

from app.db.models import AssetCache, Person
from app.db.session import SessionFactory, session_scope
from app.integrations.persons import (
    JiraPersonResolver,
    MappingPersonResolver,
    PersonInfo,
    PersonLookupError,
)
from app.services.people import (
    parse_persons_csv,
    resolve_missing_persons,
    search_people,
    split_name,
    upsert_person,
)
from tests.conftest import FakeClock

JIRA = "https://example.atlassian.net"
A1 = "712020:1142faae-b866-40f8-9434-64f03efe35c7"
A2 = "712020:5c1f0b7e-0000-4000-8000-000000000002"


@pytest.fixture
async def jira() -> Any:
    async with httpx.AsyncClient(base_url=JIRA, auth=("svc@example.test", "token")) as client:
        yield JiraPersonResolver(client)


@respx.mock
async def test_jira_resolver_returns_name_and_email(jira: JiraPersonResolver) -> None:
    route = respx.get(f"{JIRA}/rest/api/3/user").respond(
        json={"accountId": A1, "displayName": "Max Muster", "emailAddress": "max@example.test"}
    )

    person = await jira.resolve(A1)

    assert person == PersonInfo(A1, "Max Muster", "max@example.test", source="jira")
    assert route.calls.last.request.url.params["accountId"] == A1
    assert route.calls.last.request.headers["authorization"].startswith("Basic ")


@respx.mock
async def test_jira_resolver_copes_with_hidden_email(jira: JiraPersonResolver) -> None:
    respx.get(f"{JIRA}/rest/api/3/user").respond(
        json={"accountId": A1, "displayName": "Max Muster"}
    )

    person = await jira.resolve(A1)

    assert person is not None
    assert person.email is None


@respx.mock
async def test_jira_resolver_returns_none_for_unknown_account(jira: JiraPersonResolver) -> None:
    respx.get(f"{JIRA}/rest/api/3/user").respond(404, json={"errorMessages": ["not found"]})

    assert await jira.resolve(A1) is None


@respx.mock
async def test_jira_resolver_raises_on_auth_failure_without_leaking_body(
    jira: JiraPersonResolver,
) -> None:
    respx.get(f"{JIRA}/rest/api/3/user").respond(401, text="token abc is invalid")

    with pytest.raises(PersonLookupError) as excinfo:
        await jira.resolve(A1)

    assert "abc" not in str(excinfo.value)


async def test_mapping_resolver_reads_the_person_table(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    with session_scope(session_factory) as session:
        upsert_person(session, PersonInfo(A1, "Max Muster", "max@example.test"), clock)
    resolver = MappingPersonResolver(session_factory)

    known = await resolver.resolve(A1)

    assert known is not None
    assert known.display_name == "Max Muster"
    assert await resolver.resolve(A2) is None


class StubResolver:
    def __init__(self, people: dict[str, PersonInfo]) -> None:
        self.people = people
        self.calls: list[str] = []

    async def resolve(self, account_id: str) -> PersonInfo | None:
        self.calls.append(account_id)
        return self.people.get(account_id)


def assign(session_factory: SessionFactory, clock: FakeClock, *accounts: str) -> None:
    with session_scope(session_factory) as session:
        for index, account in enumerate(accounts, start=1):
            session.add(AssetCache(asset_id=index, assigned_to=account, synced_at=clock.now()))


async def test_missing_persons_are_resolved_after_sync(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    assign(session_factory, clock, A1, A2, A1)
    resolver = StubResolver({A1: PersonInfo(A1, "Max Muster", "max@example.test", source="jira")})

    created = await resolve_missing_persons(session_factory, resolver, clock)

    assert created == 1
    assert sorted(resolver.calls) == [A1, A2]
    with session_scope(session_factory) as session:
        person = session.get(Person, A1)
        assert person is not None
        assert (person.display_name, person.source) == ("Max Muster", "jira")
        assert session.get(Person, A2) is None


async def test_known_persons_are_not_looked_up_again(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    assign(session_factory, clock, A1)
    with session_scope(session_factory) as session:
        upsert_person(session, PersonInfo(A1, "Manuell Gepflegt", source="manual"), clock)
    resolver = StubResolver({A1: PersonInfo(A1, "Aus Jira", source="jira")})

    await resolve_missing_persons(session_factory, resolver, clock)

    assert resolver.calls == []


async def test_lookup_failures_do_not_abort_the_batch(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    assign(session_factory, clock, A1, A2)

    class Flaky(StubResolver):
        async def resolve(self, account_id: str) -> PersonInfo | None:
            if account_id == A1:
                raise PersonLookupError("Jira lookup failed with HTTP 500", 500)
            return await super().resolve(account_id)

    resolver = Flaky({A2: PersonInfo(A2, "Erika Beispiel", source="jira")})

    assert await resolve_missing_persons(session_factory, resolver, clock) == 1


def test_automatic_sources_never_overwrite_manual_entries(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    with session_scope(session_factory) as session:
        upsert_person(
            session, PersonInfo(A1, "Max Muster", "max@example.test", source="manual"), clock
        )
        upsert_person(session, PersonInfo(A1, "M. Muster (Jira)", None, source="jira"), clock)
        person = session.get(Person, A1)
        assert person is not None
        assert person.display_name == "Max Muster"

        upsert_person(session, PersonInfo(A1, "Maximilian Muster", source="csv"), clock)
        assert person.display_name == "Maximilian Muster"


def test_csv_import_accepts_semicolons_bom_and_optional_columns() -> None:
    text = (
        "\ufeffaccount_id;display_name;email;upn;department\n"
        f"{A1};Max Muster;max@example.test;max@example.test;Brauerei\n"
        f"{A2};Erika Beispiel;;;\n"
    )

    people, errors = parse_persons_csv(text)

    assert errors == []
    assert people[0] == PersonInfo(
        A1, "Max Muster", "max@example.test", "max@example.test", "Brauerei", "csv"
    )
    assert people[1].email is None


def test_csv_import_reports_bad_rows_by_line() -> None:
    text = f"account_id,display_name,email\n,Ohne Id,x@example.test\n{A1},,\n{A2},Ok,not-an-email\n"

    people, errors = parse_persons_csv(text)

    assert people == []
    assert [e.split(":")[0] for e in errors] == ["Zeile 2", "Zeile 3", "Zeile 4"]


def test_csv_import_requires_the_header() -> None:
    people, errors = parse_persons_csv("foo,bar\n1,2\n")

    assert people == []
    assert "account_id" in errors[0]


@pytest.mark.parametrize(
    ("display_name", "expected"),
    [
        ("Max Muster", ("Max", "Muster")),
        ("Anna Maria Huber", ("Anna Maria", "Huber")),
        ("Muster, Max", ("Max", "Muster")),
        ("Cher", ("", "Cher")),
        ("  Jürgen   Österreicher ", ("Jürgen", "Österreicher")),
    ],
)
def test_split_name(display_name: str, expected: tuple[str, str]) -> None:
    assert split_name(display_name) == expected


def test_search_finds_people_by_name_or_email_and_lists_unknown_assignees(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    assign(session_factory, clock, A1, A1, A2)
    with session_scope(session_factory) as session:
        upsert_person(session, PersonInfo(A1, "Max Muster", "max.muster@example.test"), clock)
        upsert_person(session, PersonInfo("no-assets", "Maxine Ohnegerät"), clock)

        by_name = search_people(session, "must")
        by_mail = search_people(session, "MAX.MUSTER@")
        everyone = search_people(session, "")
        unknown = search_people(session, "5c1f0b7e")

    assert [(p.display_name, p.asset_count, p.known) for p in by_name] == [("Max Muster", 2, True)]
    assert [p.account_id for p in by_mail] == [A1]
    assert {p.account_id for p in everyone} == {A1, A2, "no-assets"}
    assert [(p.account_id, p.known, p.asset_count) for p in unknown] == [(A2, False, 1)]


def test_search_treats_like_wildcards_literally(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    with session_scope(session_factory) as session:
        upsert_person(session, PersonInfo(A1, "Max Muster"), clock)

        assert search_people(session, "%") == []
        assert search_people(session, "M_x") == []


def test_csv_import_enforces_the_same_lengths_as_the_form() -> None:
    people, errors = parse_persons_csv(f"account_id,display_name\n{A1},{'N' * 201}\n")

    assert people == []
    assert errors == ["Zeile 2: display_name ist zu lang"]


def test_csv_import_survives_fields_beyond_the_parser_limit() -> None:
    people, errors = parse_persons_csv(f"account_id,display_name\n{A1},{'N' * 200_000}\n")

    assert people == []
    assert "kein gültiges CSV" in errors[0]
