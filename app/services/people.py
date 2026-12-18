"""Person table: upsert, CSV import, search, and resolving newly seen assignees."""

from __future__ import annotations

import csv
import io
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.clock import Clock
from app.db.models import AssetCache, Person, Protocol
from app.db.session import SessionFactory, session_scope
from app.integrations.persons import Directory, PersonInfo, PersonLookupError, PersonResolver
from app.logging_setup import log_event

log = logging.getLogger(__name__)

_HUMAN_SOURCES = {"manual", "csv"}
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
CSV_COLUMNS = ("account_id", "display_name", "email", "upn", "department")
CSV_LIMITS = {
    "account_id": 128,
    "display_name": 200,
    "email": 320,
    "upn": 320,
    "department": 200,
    "given_name": 200,
    "surname": 200,
}
MAX_CSV_ROWS = 5000


def upsert_person(session: Session, info: PersonInfo, clock: Clock) -> Person:
    """Entries maintained by a human are never overwritten by an automatic source."""
    row = session.get(Person, info.account_id)
    if row is None:
        row = Person(account_id=info.account_id, source=info.source, updated_at=clock.now())
        session.add(row)
    elif row.source in _HUMAN_SOURCES and info.source not in _HUMAN_SOURCES:
        return row
    row.display_name = info.display_name.strip()
    # Always together with the name: parts left over from an earlier name would be wrong.
    row.given_name = (info.given_name or "").strip() or None
    row.surname = (info.surname or "").strip() or None
    row.email = (info.email or "").strip() or None
    row.upn = (info.upn or "").strip() or None
    row.department = (info.department or "").strip() or None
    row.source = info.source
    row.updated_at = clock.now()
    return row


# Words that belong to the surname when they stand in front of it ("van der Berg", "von Trapp").
_SURNAME_PARTICLES = frozenset(
    {"van", "von", "vom", "zu", "zur", "zum", "de", "der", "den", "het", "ten", "ter", "te"}
    | {"la", "le", "di", "da", "del", "della"}
)


def split_name(display_name: str) -> tuple[str, str]:
    """``(first names, last name)`` from a display name.

    Accepts "Max Muster" and "Muster, Max". The last word is the surname, together with any
    particles directly in front of it. A guess: where first and last name are known separately
    (Entra ID, CSV, admin form), ``name_parts`` uses those instead.
    """
    name = " ".join(display_name.split())
    if "," in name:
        last, _, first = name.partition(",")
        return first.strip(), last.strip()
    words = name.split(" ")
    start = len(words) - 1
    while start > 0 and words[start - 1].lower() in _SURNAME_PARTICLES:
        start -= 1
    return " ".join(words[:start]), " ".join(words[start:])


def protocol_name_parts(protocol: Protocol) -> tuple[str, str]:
    """First and last name of the employee as stored with the protocol."""
    return name_parts(
        protocol.employee_name, protocol.employee_given_name, protocol.employee_surname
    )


def name_parts(display_name: str, given_name: str | None, surname: str | None) -> tuple[str, str]:
    """``(first names, last name)``: the stored parts if there is a surname, else a split."""
    if surname and surname.strip():
        return (given_name or "").strip(), surname.strip()
    return split_name(display_name)


def parse_persons_csv(
    text: str, allow_missing_name: bool = False
) -> tuple[list[PersonInfo], list[str]]:
    """Returns ``(people, errors)``. Nothing is imported unless ``errors`` is empty.

    With ``allow_missing_name`` (the directory is connected) a row needs a name *or* a UPN.
    """
    text = text.lstrip("\ufeff")
    first_line = text.split("\n", 1)[0]
    delimiter = ";" if first_line.count(";") > first_line.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    header = [h.strip().lower() for h in reader.fieldnames or []]
    if "account_id" not in header or "display_name" not in header:
        return [], ["Kopfzeile fehlt. Erwartet: " + ";".join(CSV_COLUMNS)]

    people: list[PersonInfo] = []
    errors: list[str] = []
    try:
        rows = list(enumerate(reader, start=2))
    except csv.Error:
        return [], ["Die Datei ist kein gültiges CSV (ein Feld ist zu lang oder falsch maskiert)."]
    for line, raw in rows:
        if line > MAX_CSV_ROWS + 1:
            errors.append(f"Zeile {line}: zu viele Zeilen (maximal {MAX_CSV_ROWS})")
            break
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
        if not row.get("account_id"):
            errors.append(f"Zeile {line}: account_id fehlt")
        elif not row.get("display_name") and not (allow_missing_name and row.get("upn")):
            missing = "display_name oder upn" if allow_missing_name else "display_name"
            errors.append(f"Zeile {line}: {missing} fehlt")
        elif row.get("email") and not _EMAIL.match(row["email"]):
            errors.append(f"Zeile {line}: E-Mail-Adresse ist ungültig")
        elif too_long := [c for c, limit in CSV_LIMITS.items() if len(row.get(c, "")) > limit]:
            errors.append(f"Zeile {line}: {too_long[0]} ist zu lang")
        else:
            people.append(
                PersonInfo(
                    row["account_id"],
                    row.get("display_name", ""),
                    row.get("email") or None,
                    row.get("upn") or None,
                    row.get("department") or None,
                    "csv",
                    row.get("given_name") or None,
                    row.get("surname") or None,
                )
            )
    return ([], errors) if errors else (people, [])


@dataclass(frozen=True)
class PersonHit:
    account_id: str
    display_name: str
    email: str | None
    department: str | None
    asset_count: int
    known: bool


def _like(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def search_people(session: Session, query: str, limit: int = 20) -> list[PersonHit]:
    """Known people by name or e-mail, plus assignees from the cache that have no entry yet."""
    term = query.strip()[:100]
    counts: dict[str | None, int] = dict(
        session.execute(
            select(AssetCache.assigned_to, func.count())
            .where(AssetCache.assigned_to.is_not(None))
            .group_by(AssetCache.assigned_to)
        ).all()
    )

    people = select(Person).order_by(func.casefold(Person.display_name)).limit(limit)
    if term:
        pattern = _like(term.casefold())
        people = people.where(
            or_(
                func.casefold(Person.display_name).like(pattern, escape="\\"),
                func.casefold(func.coalesce(Person.email, "")).like(pattern, escape="\\"),
            )
        )
    hits = [
        PersonHit(
            p.account_id,
            p.display_name,
            p.email,
            p.department,
            counts.get(p.account_id, 0),
            bool(p.display_name.strip()),  # an entry without a name cannot be used yet
        )
        for p in session.scalars(people)
    ]

    known_ids = set(session.scalars(select(Person.account_id)))
    unknown = sorted(a for a in counts if a and a not in known_ids)
    if term:
        unknown = [a for a in unknown if term.casefold() in a.casefold()]
    hits += [PersonHit(a, "", None, None, counts[a], False) for a in unknown]
    return hits[:limit]


def unknown_assignees(session: Session) -> list[tuple[str, int]]:
    """``(account_id, asset count)`` for assignees without a person entry."""
    known = select(Person.account_id)
    rows = session.execute(
        select(AssetCache.assigned_to, func.count())
        .where(AssetCache.assigned_to.is_not(None), AssetCache.assigned_to.not_in(known))
        .group_by(AssetCache.assigned_to)
        .order_by(AssetCache.assigned_to)
    )
    return [(account, count) for account, count in rows if account]


async def resolve_missing_persons(
    session_factory: SessionFactory, resolver: PersonResolver, clock: Clock, limit: int = 50
) -> int:
    """Ask the resolver about assignees we have no entry for. Returns how many were added."""
    with session_scope(session_factory) as session:
        missing = [account for account, _ in unknown_assignees(session)][:limit]
    created = 0
    for account_id in missing:
        try:
            info = await resolver.resolve(account_id)
        except PersonLookupError as exc:
            log_event(log, "person.lookup_failed", logging.WARNING, status=exc.status_code)
            continue
        if info is None:
            continue
        with session_scope(session_factory) as session:
            upsert_person(session, info, clock)
        created += 1
    if created:
        log_event(log, "person.resolved", count=created)
    return created


def _profile(person: Person) -> tuple[str | None, ...]:
    return (
        person.display_name,
        person.email,
        person.department,
        person.given_name,
        person.surname,
    )


async def enrich_from_directory(
    session_factory: SessionFactory,
    directory: Directory,
    clock: Clock,
    account_ids: Sequence[str] | None = None,
) -> int:
    """Complete mapped persons (account id <-> UPN) from Entra ID. Returns how many changed.

    The directory is the source for the name and, if it returns one, the department. An e-mail
    address is only filled in when none is maintained.
    """
    with session_scope(session_factory) as session:
        query = select(Person.account_id, Person.upn).where(
            Person.upn.is_not(None), Person.upn != ""
        )
        if account_ids is not None:
            query = query.where(Person.account_id.in_(list(account_ids)))
        mapped = [(account_id, upn) for account_id, upn in session.execute(query) if upn]

    updated = 0
    for account_id, upn in mapped:
        try:
            user = await directory.lookup(upn)
        except PersonLookupError as exc:
            log_event(log, "person.directory_failed", logging.WARNING, status=exc.status_code)
            if exc.status_code in (401, 403):
                break  # permission or credentials are missing: every further call fails the same
            continue
        if user is None:
            continue
        with session_scope(session_factory) as session:
            person = session.get(Person, account_id)
            if person is None:
                continue
            before = _profile(person)
            person.display_name = user.display_name or person.display_name
            person.email = person.email or user.email
            person.department = user.department or person.department
            if user.surname:
                person.given_name, person.surname = user.given_name, user.surname
            if _profile(person) != before:
                person.updated_at = clock.now()
                updated += 1
    if updated:
        log_event(log, "person.directory_updated", count=updated)
    return updated
