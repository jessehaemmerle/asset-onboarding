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
        ("Max van der Berg", ("Max", "van der Berg")),
        ("Alexander Van der Bellen", ("Alexander", "Van der Bellen")),
        ("Maria von Trapp", ("Maria", "von Trapp")),
        ("Leonardo da Vinci", ("Leonardo", "da Vinci")),
        ("von Trapp", ("", "von Trapp")),
        ("Jan de", ("Jan", "de")),
        ("Dr. Max Muster", ("Max", "Muster")),
        ("Mag. Dr. Anna Maria Huber", ("Anna Maria", "Huber")),
        ("Dipl.-Ing. Max Muster", ("Max", "Muster")),
        ("DI Max Muster", ("Max", "Muster")),
        ("Max Muster, MSc", ("Max", "Muster")),
        ("Mag. Anna Huber, MBA", ("Anna", "Huber")),
        ("Max Muster, BSc MSc", ("Max", "Muster")),
        ("Muster Max (Extern)", ("Muster", "Max")),
        ("Muster, Dr. Max", ("Max", "Muster")),
        ("Li Ma", ("Li", "Ma")),
        ("Max Muster MSc", ("Max", "Muster")),
        ("Max Muster BSc MSc", ("Max", "Muster")),
        ("Mag.a Anna Huber", ("Anna", "Huber")),
        ("Dr.in Anna Huber", ("Anna", "Huber")),
        ("Mag. Huber, Anna", ("Anna", "Huber")),
        ("Anna MA", ("Anna", "MA")),
        ("Dr.", ("", "Dr.")),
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


# -- Entra reconciliation -------------------------------------------------------------------------


class StubDirectory:
    def __init__(self, users: dict[str, Any], fail: dict[str, int] | None = None) -> None:
        self.users = users
        self.fail = fail or {}
        self.calls: list[str] = []

    async def lookup(self, upn: str) -> Any:
        self.calls.append(upn)
        if upn in self.fail:
            raise PersonLookupError(
                f"directory lookup failed with HTTP {self.fail[upn]}", self.fail[upn]
            )
        return self.users.get(upn)


def people(session_factory: SessionFactory) -> dict[str, Person]:
    with session_scope(session_factory) as session:
        return {p.account_id: p for p in session.query(Person)}


async def test_directory_fills_name_and_department_for_mapped_upns(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    from app.integrations.persons import DirectoryUser
    from app.services.people import enrich_from_directory

    with session_scope(session_factory) as session:
        upsert_person(session, PersonInfo(A1, "", upn="max@example.test", source="csv"), clock)
        upsert_person(session, PersonInfo(A2, "Ohne Upn", source="manual"), clock)
    directory = StubDirectory(
        {"max@example.test": DirectoryUser("Max Muster", "max.muster@example.test", "Brauerei")}
    )

    updated = await enrich_from_directory(session_factory, directory, clock)

    assert updated == 1
    assert directory.calls == ["max@example.test"]  # nobody without a UPN is looked up
    max_ = people(session_factory)[A1]
    assert (max_.display_name, max_.email, max_.department, max_.source) == (
        "Max Muster",
        "max.muster@example.test",
        "Brauerei",
        "csv",
    )
    assert people(session_factory)[A2].display_name == "Ohne Upn"


async def test_typed_name_is_never_replaced_by_a_differing_directory_entry(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    """A mistyped UPN must not silently turn Max into somebody else."""
    from app.integrations.persons import DirectoryUser
    from app.services.people import enrich_from_directory

    with session_scope(session_factory) as session:
        upsert_person(
            session,
            PersonInfo(
                A1, "Max Muster", "max@example.test", "moritz.anders@example.test", "Brauerei"
            ),
            clock,
        )
    directory = StubDirectory(
        {
            "moritz.anders@example.test": DirectoryUser(
                "Moritz Anders", "moritz.anders@example.test", "Vertrieb", "Moritz", "Anders"
            )
        }
    )

    assert await enrich_from_directory(session_factory, directory, clock) == 0

    person = people(session_factory)[A1]
    assert (person.display_name, person.email, person.department) == (
        "Max Muster",
        "max@example.test",
        "Brauerei",
    )
    assert (person.given_name, person.surname) == (None, None)
    assert person.directory_name == "Moritz Anders"  # kept for the warning on the admin page


async def test_adopted_name_follows_the_directory_until_someone_edits_it(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    from app.integrations.persons import DirectoryUser
    from app.services.people import enrich_from_directory

    with session_scope(session_factory) as session:
        upsert_person(session, PersonInfo(A1, "", upn="anna@example.test"), clock)
    directory = StubDirectory(
        {
            "anna@example.test": DirectoryUser(
                "Anna Muster", "anna@example.test", "Labor", "Anna", "Muster"
            )
        }
    )
    await enrich_from_directory(session_factory, directory, clock)

    # Renamed in Entra ID, and this time without separate name parts.
    directory.users["anna@example.test"] = DirectoryUser("Anna Neu", "anna@example.test", "Labor")
    assert await enrich_from_directory(session_factory, directory, clock) == 1
    person = people(session_factory)[A1]
    assert person.display_name == "Anna Neu"
    assert (person.given_name, person.surname) == (None, None)  # not filed under "Muster" any more

    with session_scope(session_factory) as session:  # corrected by hand
        upsert_person(session, PersonInfo(A1, "Anna Neu-Muster", upn="anna@example.test"), clock)
    directory.users["anna@example.test"] = DirectoryUser("Anna Ganzneu", None, None)
    assert await enrich_from_directory(session_factory, directory, clock) == 0
    assert people(session_factory)[A1].display_name == "Anna Neu-Muster"


async def test_directory_keeps_a_maintained_email(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    from app.integrations.persons import DirectoryUser
    from app.services.people import enrich_from_directory

    with session_scope(session_factory) as session:
        upsert_person(
            session,
            PersonInfo(A1, "", "gepflegt@example.test", "max@example.test", "Vertrieb"),
            clock,
        )
    directory = StubDirectory(
        {"max@example.test": DirectoryUser("Max Muster", "x@example.test", None)}
    )

    await enrich_from_directory(session_factory, directory, clock)

    person = people(session_factory)[A1]
    assert person.display_name == "Max Muster"
    assert person.email == "gepflegt@example.test"  # an address typed in by the IT stays
    assert person.department == "Vertrieb"  # "basic" mode returns no department: keep ours
    assert await enrich_from_directory(session_factory, directory, clock) == 0  # nothing new


def test_row_with_only_a_upn_never_erases_what_is_known(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    with session_scope(session_factory) as session:
        upsert_person(
            session,
            PersonInfo(
                A1, "Max Muster", "max@example.test", None, "Brauerei", "manual", "Max", "Muster"
            ),
            clock,
        )
        person = upsert_person(
            session, PersonInfo(A1, "", upn="max@example.test", source="csv"), clock
        )

        assert (person.display_name, person.email, person.department, person.upn) == (
            "Max Muster",
            "max@example.test",
            "Brauerei",
            "max@example.test",
        )
        assert (person.given_name, person.surname) == ("Max", "Muster")


async def test_answer_for_an_outdated_upn_is_discarded(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    from app.integrations.persons import DirectoryUser
    from app.services.people import enrich_from_directory

    with session_scope(session_factory) as session:
        upsert_person(session, PersonInfo(A1, "", upn="falsch@example.test"), clock)

    class Slow:
        async def lookup(self, upn: str) -> DirectoryUser:
            with session_scope(session_factory) as session:  # corrected while Graph is answering
                upsert_person(session, PersonInfo(A1, "", upn="richtig@example.test"), clock)
            return DirectoryUser("Falsche Person", None, None)

    assert await enrich_from_directory(session_factory, Slow(), clock) == 0
    assert people(session_factory)[A1].display_name == ""


async def test_run_stops_when_the_directory_keeps_failing_or_throttles(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    from app.services.people import enrich_from_directory

    upns = [f"p{i}@x.test" for i in range(30)]
    with session_scope(session_factory) as session:
        for index, upn in enumerate(upns):
            upsert_person(session, PersonInfo(f"acc-{index:02d}", "", upn=upn), clock)

    down = StubDirectory({}, fail=dict.fromkeys(upns, 503))
    await enrich_from_directory(session_factory, down, clock)
    assert len(down.calls) == 5  # an outage must not mean thousands of 60 s timeouts

    throttled = StubDirectory({}, fail=dict.fromkeys(upns, 429))
    await enrich_from_directory(session_factory, throttled, clock)
    assert len(throttled.calls) == 1


@pytest.mark.parametrize(
    ("upn", "valid"),
    [
        ("max.muster@example.test", True),
        ("max_gmail.com#EXT#@tenant.onmicrosoft.com", True),
        (".", False),
        ("..", False),
        ("delta", False),
        ("max@", False),
        ("@example.test", False),
        ("a/b@example.test", False),
        ("a b@example.test", False),
        ("a@b@example.test", False),
        ("a?x=1@example.test", False),
        ("", False),
    ],
)
def test_upn_validation(upn: str, valid: bool) -> None:
    from app.integrations.persons import is_valid_upn

    assert is_valid_upn(upn) is valid


def test_csv_rejects_invalid_upns() -> None:
    _, errors = parse_persons_csv(f"account_id;display_name;upn\n{A1};Max Muster;..\n")

    assert errors == ["Zeile 2: UPN ist ungültig"]


async def test_directory_failures_skip_one_person_but_missing_permission_stops_the_run(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    from app.integrations.persons import DirectoryUser
    from app.services.people import enrich_from_directory

    with session_scope(session_factory) as session:
        for index, upn in enumerate(["a@x.test", "b@x.test", "c@x.test"]):
            upsert_person(session, PersonInfo(f"acc-{index}", "", upn=upn), clock)
    users = {
        upn: DirectoryUser(upn.upper(), None, None) for upn in ["a@x.test", "b@x.test", "c@x.test"]
    }

    flaky = StubDirectory(users, fail={"a@x.test": 503})
    assert await enrich_from_directory(session_factory, flaky, clock) == 2

    denied = StubDirectory(users, fail={"a@x.test": 403})
    assert await enrich_from_directory(session_factory, denied, clock) == 0
    assert denied.calls == ["a@x.test"]  # no point in asking 300 more times


async def test_directory_run_can_be_limited_to_given_accounts(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    from app.integrations.persons import DirectoryUser
    from app.services.people import enrich_from_directory

    with session_scope(session_factory) as session:
        upsert_person(session, PersonInfo(A1, "", upn="a@x.test"), clock)
        upsert_person(session, PersonInfo(A2, "", upn="b@x.test"), clock)
    directory = StubDirectory(
        {"a@x.test": DirectoryUser("A", None, None), "b@x.test": DirectoryUser("B", None, None)}
    )

    await enrich_from_directory(session_factory, directory, clock, account_ids=[A2])

    assert directory.calls == ["b@x.test"]


def test_csv_may_omit_the_name_when_the_directory_supplies_it() -> None:
    text = f"account_id;display_name;email;upn\n{A1};;;max@example.test\n{A2};;;\n"

    with_directory, errors = parse_persons_csv(text, allow_missing_name=True)
    assert with_directory == []
    assert errors == ["Zeile 3: display_name oder upn fehlt"]

    people_, errors = parse_persons_csv(
        f"account_id;display_name;upn\n{A1};;max@example.test\n", allow_missing_name=True
    )
    assert errors == []
    assert people_ == [PersonInfo(A1, "", None, "max@example.test", None, "csv")]

    assert parse_persons_csv(text)[1][0] == "Zeile 2: display_name fehlt"


def test_person_without_a_name_is_listed_as_unnamed(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    assign(session_factory, clock, A1)
    with session_scope(session_factory) as session:
        upsert_person(session, PersonInfo(A1, "", upn="max@example.test"), clock)

        hits = search_people(session, "")

    assert [(h.account_id, h.known) for h in hits] == [(A1, False)]


# -- first and last name kept apart ---------------------------------------------------------------


async def test_directory_supplies_given_name_and_surname(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    from app.integrations.persons import DirectoryUser
    from app.services.people import enrich_from_directory, name_parts

    with session_scope(session_factory) as session:
        upsert_person(session, PersonInfo(A1, "", upn="max@example.test"), clock)
    directory = StubDirectory(
        {"max@example.test": DirectoryUser("Bergen Max van", None, None, "Max", "van Bergen")}
    )

    await enrich_from_directory(session_factory, directory, clock)

    person = people(session_factory)[A1]
    assert (person.given_name, person.surname) == ("Max", "van Bergen")
    assert name_parts(person.display_name, person.given_name, person.surname) == (
        "Max",
        "van Bergen",
    )


def test_name_parts_fall_back_to_splitting_the_display_name() -> None:
    from app.services.people import name_parts

    assert name_parts("Max van der Berg", None, None) == ("Max", "van der Berg")
    assert name_parts("Max van der Berg", "Max", "") == ("Max", "van der Berg")  # no surname: split
    assert name_parts("Egal", "Anna Maria", "Huber") == ("Anna Maria", "Huber")


def test_editing_a_person_replaces_stale_name_parts(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    with session_scope(session_factory) as session:
        upsert_person(
            session, PersonInfo(A1, "Max Muster", given_name="Max", surname="Muster"), clock
        )
        person = upsert_person(session, PersonInfo(A1, "Max Huber-Muster"), clock)

        assert (person.given_name, person.surname) == (None, None)  # not "Muster" any more


def test_csv_may_carry_given_name_and_surname() -> None:
    text = (
        "account_id;display_name;given_name;surname\n"
        f"{A1};Max van der Berg;Max;van der Berg\n{A2};Erika Beispiel;;\n"
    )

    rows, errors = parse_persons_csv(text)

    assert errors == []
    assert (rows[0].given_name, rows[0].surname) == ("Max", "van der Berg")
    assert (rows[1].given_name, rows[1].surname) == (None, None)


async def test_forced_run_takes_everything_from_the_directory_but_only_on_success(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    """The explicit "take over from Entra ID" action on the admin page."""
    from app.integrations.persons import DirectoryUser
    from app.services.people import enrich_from_directory

    with session_scope(session_factory) as session:
        upsert_person(
            session,
            PersonInfo(A1, "Moritz Anders", "moritz@example.test", "max@example.test", "Vertrieb"),
            clock,
        )
    right = DirectoryUser("Max Muster", "max@example.test", "Brauerei", "Max", "Muster")

    down = StubDirectory({}, fail={"max@example.test": 503})
    assert await enrich_from_directory(session_factory, down, clock, [A1], force=True) == 0
    assert people(session_factory)[A1].display_name == "Moritz Anders"  # nothing lost

    directory = StubDirectory({"max@example.test": right})
    assert await enrich_from_directory(session_factory, directory, clock, [A1], force=True) == 1

    person = people(session_factory)[A1]
    assert (person.display_name, person.email, person.department, person.surname) == (
        "Max Muster",
        "max@example.test",
        "Brauerei",
        "Muster",
    )


async def test_typed_name_equal_to_the_directory_is_completed_at_once(
    session_factory: SessionFactory, clock: FakeClock
) -> None:
    from app.integrations.persons import DirectoryUser
    from app.services.people import enrich_from_directory

    with session_scope(session_factory) as session:
        upsert_person(session, PersonInfo(A1, "Max Muster", upn="max@example.test"), clock)
    directory = StubDirectory(
        {"max@example.test": DirectoryUser("Max Muster", None, "Brauerei", "Max", "Muster")}
    )

    assert await enrich_from_directory(session_factory, directory, clock) == 1

    person = people(session_factory)[A1]
    assert (person.department, person.surname) == ("Brauerei", "Muster")
