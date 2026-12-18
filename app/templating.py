"""One Jinja environment (autoescaping on) for pages, PDFs and mails."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from app import __version__
from app.services import protocols as p

TEMPLATE_DIR = Path(__file__).parent / "web" / "templates"
STATIC_DIR = Path(__file__).parent / "web" / "static"


def build_environment(timezone: str = "Europe/Vienna") -> Environment:
    zone = ZoneInfo(timezone)
    env = Environment(
        loader=FileSystemLoader(TEMPLATE_DIR),
        autoescape=select_autoescape(default=True, default_for_string=True),
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )

    def local_datetime(value: datetime | None) -> str:
        return value.astimezone(zone).strftime("%d.%m.%Y, %H:%M Uhr") if value else ""

    def local_date(value: datetime | None) -> str:
        return value.astimezone(zone).strftime("%d.%m.%Y") if value else ""

    env.filters["localdt"] = local_datetime
    env.filters["localdate"] = local_date
    env.globals.update(
        app_version=__version__,
        TYPE_LABELS={k.value: v for k, v in p.TYPE_LABELS.items()},
        CONDITION_LABELS={k.value: v for k, v in p.CONDITION_LABELS.items()},
        RETURN_LABELS={k.value: v for k, v in p.RETURN_LABELS.items()},
        STATUS_LABELS={k.value: v for k, v in p.STATUS_LABELS.items()},
    )
    return env
