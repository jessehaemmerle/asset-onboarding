"""IT PIN for leaving signature mode (SPEC §4.6).

Only a salted scrypt hash is stored (``IT_PIN_HASH``). Create it with::

    python -m app.auth.pin
"""

from __future__ import annotations

import getpass
import hashlib
import hmac
import secrets
import threading
from dataclasses import dataclass

from app.clock import Clock

_N, _R, _P, _LENGTH = 2**14, 8, 1, 32
MIN_PIN_LENGTH = 6


def _derive(pin: str, salt: bytes) -> bytes:
    return hashlib.scrypt(pin.encode("utf-8"), salt=salt, n=_N, r=_R, p=_P, dklen=_LENGTH)


def hash_pin(pin: str) -> str:
    if len(pin) < MIN_PIN_LENGTH:
        raise ValueError(f"Die PIN braucht mindestens {MIN_PIN_LENGTH} Zeichen.")
    salt = secrets.token_bytes(16)
    # ":" as separator: "$" would be interpolated by Docker Compose in .env files.
    return f"scrypt:{salt.hex()}:{_derive(pin, salt).hex()}"


def verify_pin(pin: str, stored: str) -> bool:
    try:
        scheme, salt_hex, hash_hex = stored.split(":")
        salt, expected = bytes.fromhex(salt_hex), bytes.fromhex(hash_hex)
    except ValueError:
        return False
    if scheme != "scrypt" or not salt or not expected:
        return False
    return hmac.compare_digest(_derive(pin, salt), expected)


@dataclass(frozen=True)
class PinResult:
    ok: bool
    locked_seconds: int = 0


class PinGuard:
    """Throttles PIN guessing: after ``max_attempts`` failures the key is locked for a while."""

    def __init__(self, clock: Clock, max_attempts: int = 5, lockout_seconds: int = 300) -> None:
        self._clock = clock
        self._max_attempts = max_attempts
        self._lockout = lockout_seconds
        self._failures: dict[str, int] = {}
        self._locked_until: dict[str, float] = {}
        self._guard = threading.Lock()

    def check(self, key: str, pin: str, stored: str) -> PinResult:
        # One attempt at a time: parallel requests must not get more guesses than the limit.
        with self._guard:
            now = self._clock.monotonic()
            locked_until = self._locked_until.get(key, 0.0)
            if now < locked_until:
                return PinResult(False, int(locked_until - now) + 1)
            failures = self._failures.get(key, 0) + 1  # counted before the PIN is looked at
            self._failures[key] = failures
            if verify_pin(pin, stored):
                self._failures.pop(key, None)
                self._locked_until.pop(key, None)
                return PinResult(True)
            if failures >= self._max_attempts:
                self._failures.pop(key, None)
                self._locked_until[key] = now + self._lockout
                return PinResult(False, self._lockout)
            return PinResult(False)


def main() -> int:
    pin = getpass.getpass("Neue IT-PIN: ")
    if pin != getpass.getpass("Wiederholen: "):
        print("Die Eingaben stimmen nicht überein.")
        return 1
    try:
        print("IT_PIN_HASH=" + hash_pin(pin))
    except ValueError as exc:
        print(exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
