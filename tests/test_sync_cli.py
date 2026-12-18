import json
from pathlib import Path

import httpx
import pytest
import respx
from sqlalchemy import func, select

from app.clock import SystemClock
from app.db.models import AssetCache
from app.db.session import create_db_engine, create_session_factory
from app.settings import Settings
from app.sync import main
from tests.conftest import load_fixture

BASE = "https://assetit.test"


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ENV", "dev")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CONFIG_DIR", "config")
    monkeypatch.setenv("ASSETIT_BASE_URL", BASE)
    monkeypatch.setenv("ASSETIT_CLIENT_ID", "cid")
    monkeypatch.setenv("ASSETIT_CLIENT_SECRET", "csecret")
    monkeypatch.setattr(Settings, "model_config", {**Settings.model_config, "env_file": None})
    return tmp_path


@respx.mock
def test_cli_full_sync_fills_the_cache(
    cli_env: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    respx.post(f"{BASE}/ast-forge/v1/apikeys/authenticate").respond(json="tok")
    for name in ("models", "categories", "status"):
        respx.get(f"{BASE}/ast-forge/{name}").respond(json=load_fixture(f"assetit/{name}.json"))
    page = load_fixture("assetit/assets_page.json")
    page["values"] = page["values"][:1]
    page["total"] = 1
    respx.get(f"{BASE}/ast-forge/assets").respond(json=page)

    # The limiter would really wait 4 s between the lookups and the page: skip the waiting.
    async def no_sleep(self: object, seconds: float) -> None:
        return None

    monkeypatch.setattr(SystemClock, "sleep", no_sleep)

    exit_code = main(["--full"])

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["assets"] == 1
    engine = create_db_engine(f"sqlite:///{cli_env / 'uebergabe.db'}")
    with create_session_factory(engine)() as session:
        assert session.scalar(select(func.count()).select_from(AssetCache)) == 1
    engine.dispose()


@respx.mock
def test_cli_reports_failure_with_exit_code(
    cli_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    respx.post(f"{BASE}/ast-forge/v1/apikeys/authenticate").mock(
        return_value=httpx.Response(400, json={"errors": {"message": "bad"}})
    )

    assert main(["--incremental"]) == 1
    assert "AssetITAuthError" in capsys.readouterr().err


def test_cli_requires_a_mode(cli_env: Path) -> None:
    with pytest.raises(SystemExit):
        main([])
