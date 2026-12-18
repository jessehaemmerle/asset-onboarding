"""Run Alembic migrations programmatically (app start-up and CLI)."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from pydantic_settings import BaseSettings, SettingsConfigDict

_ROOT = Path(__file__).resolve().parents[2]


class _DbSettings(BaseSettings):
    """Only what migrations need, so `alembic` works without the full production settings."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    data_dir: Path = Path("data")


def default_database_url() -> str:
    data_dir = _DbSettings().data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{data_dir / 'uebergabe.db'}"


def upgrade_to_head(database_url: str) -> None:
    config = Config(str(_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(_ROOT / "app" / "db" / "migrations"))
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    command.upgrade(config, "head")
