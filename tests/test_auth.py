from __future__ import annotations

import re

import pytest

from app.auth.oidc import AccessDenied, safe_next_path, user_from_claims
from app.auth.pin import PinGuard, hash_pin, verify_pin
from tests.conftest import FakeClock

GROUP = "11111111-2222-3333-4444-555555555555"
CLAIMS = {
    "preferred_username": "ida.it@example.test",
    "name": "Ida IT",
    "groups": ["aaaa", GROUP],
}


def test_pin_hash_roundtrip() -> None:
    stored = hash_pin("482913")

    assert re.fullmatch(r"scrypt:[0-9a-f]{32}:[0-9a-f]{64}", stored)  # no "$": safe in .env files
    assert "482913" not in stored
    assert verify_pin("482913", stored)
    assert not verify_pin("482914", stored)


def test_pin_hashes_are_salted() -> None:
    assert hash_pin("482913") != hash_pin("482913")


@pytest.mark.parametrize("stored", ["", "plain", "scrypt:zz:zz", "scrypt:00", "bcrypt:00:00"])
def test_malformed_pin_hash_never_verifies(stored: str) -> None:
    assert not verify_pin("1234", stored)


def test_short_pins_are_refused() -> None:
    with pytest.raises(ValueError, match="mindestens"):
        hash_pin("123")


def test_pin_guard_locks_after_repeated_failures(clock: FakeClock) -> None:
    stored = hash_pin("482913")
    guard = PinGuard(clock, max_attempts=3, lockout_seconds=300)

    results = [guard.check("ida", "000000", stored) for _ in range(3)]
    assert [r.ok for r in results] == [False, False, False]
    assert results[-1].locked_seconds == 300

    locked = guard.check("ida", "482913", stored)  # correct PIN, but locked out
    assert not locked.ok
    assert locked.locked_seconds > 0

    clock.advance(seconds=301)
    assert guard.check("ida", "482913", stored).ok


def test_pin_guard_resets_after_success_and_is_per_key(clock: FakeClock) -> None:
    stored = hash_pin("482913")
    guard = PinGuard(clock, max_attempts=3, lockout_seconds=300)

    guard.check("ida", "0", stored)
    guard.check("ida", "0", stored)
    assert guard.check("ida", "482913", stored).ok
    guard.check("ida", "0", stored)
    guard.check("ida", "0", stored)
    assert guard.check("ida", "482913", stored).ok  # counter was reset
    assert guard.check("other", "482913", stored).ok


def test_group_member_is_accepted() -> None:
    user = user_from_claims(CLAIMS, GROUP)

    assert (user.upn, user.name) == ("ida.it@example.test", "Ida IT")


@pytest.mark.parametrize(
    ("claims", "reason"),
    [
        ({**CLAIMS, "groups": ["aaaa"]}, "not_in_group"),
        ({**CLAIMS, "groups": []}, "not_in_group"),
        ({k: v for k, v in CLAIMS.items() if k != "groups"}, "not_in_group"),
        ({**CLAIMS, "groups": GROUP}, "not_in_group"),  # must be a list, not a substring match
        (
            {"preferred_username": "x@example.test", "_claim_names": {"groups": "src1"}},
            "groups_overage",
        ),
        ({"preferred_username": "x@example.test", "hasgroups": True}, "groups_overage"),
        ({"name": "No Upn", "groups": [GROUP]}, "no_identity"),
    ],
)
def test_everyone_else_is_denied(claims: dict[str, object], reason: str) -> None:
    with pytest.raises(AccessDenied) as excinfo:
        user_from_claims(claims, GROUP)

    assert excinfo.value.reason == reason


def test_name_falls_back_to_the_upn() -> None:
    user = user_from_claims({"upn": "ida.it@example.test", "groups": [GROUP]}, GROUP)

    assert user.name == "ida.it@example.test"


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("/admin", "/admin"),
        ("/people/712020:abc/SWAP", "/people/712020:abc/SWAP"),
        ("https://evil.example/", "/"),
        ("//evil.example/", "/"),
        ("/\\evil.example", "/"),
        ("javascript:alert(1)", "/"),
        ("", "/"),
        (None, "/"),
        ("/login", "/"),
    ],
)
def test_next_path_is_restricted_to_local_pages(target: str | None, expected: str) -> None:
    assert safe_next_path(target) == expected
