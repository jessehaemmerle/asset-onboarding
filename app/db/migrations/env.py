"""Alembic environment. The URL comes from ``-x url=...``, the caller, or DATA_DIR."""

from __future__ import annotations

from typing import Any

from alembic import context
from sqlalchemy import create_engine

from app.db.migrate import default_database_url
from app.db.models import Base, UtcDateTime

target_metadata = Base.metadata


def render_item(type_: str, obj: Any, autogen_context: Any) -> str | bool:
    if type_ == "type" and isinstance(obj, UtcDateTime):
        return "sa.DateTime()"
    return False


def run() -> None:
    url = (
        context.get_x_argument(as_dictionary=True).get("url")
        or context.config.get_main_option("sqlalchemy.url")
        or default_database_url()
    )
    options: dict[str, Any] = {
        "target_metadata": target_metadata,
        "render_as_batch": True,  # SQLite cannot ALTER most things in place
        "render_item": render_item,
    }
    if context.is_offline_mode():
        context.configure(url=url, literal_binds=True, **options)
        with context.begin_transaction():
            context.run_migrations()
        return
    engine = create_engine(url)
    with engine.connect() as connection:
        context.configure(connection=connection, **options)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


run()
