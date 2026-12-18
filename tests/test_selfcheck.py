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
    blocked = tmp_path / "file-not-dir"
    blocked.write_text("x")
    monkeypatch.setenv("ENV", "dev")
    monkeypatch.setenv("DATA_DIR", str(blocked))
    monkeypatch.setenv("CONFIG_DIR", "config")

    assert main(["--env-file", ""]) == 1
    assert "Datenverzeichnis beschreibbar: FEHLER" in capsys.readouterr().out
