from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.settings import Settings


def test_healthz_reports_ok_without_login(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, env="dev", data_dir=tmp_path, scheduler_enabled=False)  # type: ignore[call-arg]

    with TestClient(create_app(settings)) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
