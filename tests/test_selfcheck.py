from pathlib import Path

import pytest

from app.selfcheck import main


def test_selfcheck_renders_a_pdf_and_reports_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ENV", "dev")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CONFIG_DIR", "config")

    assert main(["--env-file", ""]) == 0

    out = capsys.readouterr().out
    assert "Konfiguration: ok" in out
    assert "Datenverzeichnis beschreibbar: ok" in out
    assert "PDF-Erzeugung: ok" in out
    assert list(tmp_path.glob("*.tmp")) == []  # nothing is left behind


def test_selfcheck_fails_when_the_data_directory_is_not_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    blocked = tmp_path / "missing" / "data"
    monkeypatch.setenv("ENV", "dev")
    monkeypatch.setenv("DATA_DIR", str(blocked))
    monkeypatch.setenv("CONFIG_DIR", "config")

    assert main(["--env-file", ""]) == 1
    assert "Datenverzeichnis beschreibbar: FEHLER" in capsys.readouterr().out
    assert not blocked.exists()  # the check itself creates nothing


def test_selfcheck_reports_what_would_stop_the_app_from_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.test_settings import PROD

    for name, value in {**PROD, "data_dir": str(tmp_path), "config_dir": "config"}.items():
        monkeypatch.setenv(name.upper(), str(value))

    assert main(["--env-file", ""]) == 1

    out = capsys.readouterr().out
    assert "Startbedingungen: FEHLER" in out
    assert "placeholder recipients" in out
