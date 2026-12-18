"""accountId -> person (SPEC §6.2).

``PersonResolver`` hides where the data comes from:

- ``MappingPersonResolver``: the local ``person`` table (admin page / CSV import). Default.
- ``JiraPersonResolver``: Jira Cloud ``GET /rest/api/3/user`` behind ``PERSON_RESOLVER=jira``.
  Whether Jira reveals the e-mail address depends on Atlassian privacy settings (SPEC §13.2).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

import httpx

from app.db.models import Person
from app.db.session import SessionFactory, session_scope


@dataclass(frozen=True)
class PersonInfo:
    account_id: str
    display_name: str
    email: str | None = None
    upn: str | None = None
    department: str | None = None
    source: str = "manual"  # manual | csv | jira
    given_name: str | None = None
    surname: str | None = None


_UPN = re.compile(r"[^\s/\\?@]+@[^\s/\\?#@]+")


def is_valid_upn(upn: str) -> bool:
    """``local@domain`` without anything that could change the request path.

    Guest UPNs contain ``#EXT#`` in the local part, so ``#`` is allowed there.
    """
    return len(upn) <= 320 and _UPN.fullmatch(upn) is not None


class PersonLookupError(Exception):
    """Lookup failed. Carries the status code only, never the response body."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class DirectoryUser:
    """What the directory (Entra ID) knows about a UPN."""

    display_name: str | None
    email: str | None
    department: str | None
    given_name: str | None = None
    surname: str | None = None


class Directory(Protocol):
    async def lookup(self, upn: str) -> DirectoryUser | None:
        """Return the user, or ``None`` if the directory has no such UPN."""
        ...


class PersonResolver(Protocol):
    async def resolve(self, account_id: str) -> PersonInfo | None:
        """Return the person, or ``None`` if this source does not know the account."""
        ...


class MappingPersonResolver:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._sessions = session_factory

    async def resolve(self, account_id: str) -> PersonInfo | None:
        with session_scope(self._sessions) as session:
            row = session.get(Person, account_id)
            if row is None:
                return None
            return PersonInfo(
                row.account_id, row.display_name, row.email, row.upn, row.department, row.source
            )


class JiraPersonResolver:
    """``http`` must be configured with the site base URL and basic auth (e-mail + API token)."""

    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def resolve(self, account_id: str) -> PersonInfo | None:
        try:
            response = await self._http.get("/rest/api/3/user", params={"accountId": account_id})
        except httpx.HTTPError as exc:
            raise PersonLookupError(f"Jira lookup failed: {type(exc).__name__}") from exc
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise PersonLookupError(
                f"Jira lookup failed with HTTP {response.status_code}", response.status_code
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise PersonLookupError("Jira returned a non-JSON response") from exc
        if not isinstance(data, dict):
            return None
        name = data.get("displayName")
        email = data.get("emailAddress")
        if not isinstance(name, str) or not name.strip():
            return None
        return PersonInfo(
            account_id=account_id,
            display_name=name.strip(),
            email=email.strip() if isinstance(email, str) and email.strip() else None,
            source="jira",
        )
