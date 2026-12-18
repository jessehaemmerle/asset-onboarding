from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine

from app.db.models import Base
from app.db.session import SessionFactory, create_db_engine, create_session_factory

FIXTURES = Path(__file__).parent / "fixtures"


class FakeClock:
    """Time only moves when someone sleeps or the test advances it."""

    def __init__(self, start: datetime = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)) -> None:
        self._start = start
        self._elapsed = 0.0
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self._start + timedelta(seconds=self._elapsed)

    def monotonic(self) -> float:
        return self._elapsed

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self._elapsed += seconds

    def advance(self, **delta: float) -> None:
        self._elapsed += timedelta(**delta).total_seconds()


def load_fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    engine = create_db_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def session_factory(engine: Engine) -> SessionFactory:
    return create_session_factory(engine)


def signature_png(strokes: int = 6, size: tuple[int, int] = (600, 200)) -> bytes:
    """A scribble on a transparent canvas, like signature_pad produces."""
    import io

    from PIL import Image, ImageDraw

    image = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    for i in range(strokes):
        draw.line(
            [(40 + i * 60, 150), (80 + i * 60, 40), (110 + i * 60, 160)],
            fill=(0, 0, 0, 255),
            width=3,
        )
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def signature_data_url(strokes: int = 6) -> str:
    import base64

    return "data:image/png;base64," + base64.b64encode(signature_png(strokes)).decode("ascii")


def stroke_json(points: int = 60) -> str:
    return json.dumps(
        [{"points": [{"x": i, "y": i % 7, "time": i, "pressure": 0.5} for i in range(points)]}]
    )


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """CLAUDE.md: no real calls in tests. Anything not mocked fails loudly."""
    import socket

    real_connect = socket.socket.connect

    def guarded(self: socket.socket, address: Any) -> Any:
        host = address[0] if isinstance(address, tuple) else address
        if self.family == socket.AF_UNIX or host in ("127.0.0.1", "::1", "localhost"):
            return real_connect(self, address)
        raise AssertionError(f"test tried to open a real network connection to {host!r}")

    monkeypatch.setattr(socket.socket, "connect", guarded)
