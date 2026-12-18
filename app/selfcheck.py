"""Self-check after a deployment: ``python -m app.selfcheck``.

Checks what cannot be seen from ``/healthz``: the configuration loads, the data directory is
writable, and a PDF can be rendered in this environment (Pango, fonts, read-only file system).
Nothing is created or stored and no external service is contacted.
"""

from __future__ import annotations

import argparse
import io
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime

from app.db.models import Protocol, ProtocolItem
from app.settings import Settings, load_app_config, load_texts, production_problems


def _sample_signature() -> bytes:
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (600, 200), (0, 0, 0, 0))
    ImageDraw.Draw(image).line(
        [(40, 150), (200, 40), (360, 160), (560, 60)], fill=(0, 0, 0, 255), width=3
    )
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _sample_protocol() -> Protocol:
    protocol = Protocol(
        number="UEB-0000-0000",
        type="SWAP",
        status="SIGNED",
        employee_account_id="selfcheck",
        employee_name="Jürgen Österreicher",
        employee_email="selfcheck@example.invalid",
        employee_department="Selbsttest",
        it_user_upn="selfcheck@example.invalid",
        it_user_name="Selbsttest",
        accessories_json='["Netzteil"]',
        note="Selbsttest, kein echtes Protokoll.",
        policy_version="0",
        created_at=datetime.now(UTC),
        signed_at=datetime.now(UTC),
    )
    protocol.items = [
        ProtocolItem(asset_id=1, asset_tag="TEST-1", name="Testgerät", direction="OUT"),
        ProtocolItem(
            asset_id=2,
            asset_tag="TEST-2",
            name="Altgerät",
            direction="IN",
            return_status="RETURNED",
            condition="WORN",
        ),
    ]
    return protocol


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.selfcheck", description=__doc__)
    parser.add_argument("--env-file", default=".env", help="'' to read the environment only")
    args = parser.parse_args(argv)
    failed = False

    def check(label: str, action: Callable[[], str | None]) -> None:
        nonlocal failed
        try:
            detail = action()
        except Exception as exc:
            failed = True
            print(f"{label}: FEHLER ({type(exc).__name__}: {exc})")
        else:
            print(f"{label}: ok" + (f" ({detail})" if detail else ""))

    state: dict[str, object] = {}

    def configuration() -> str:
        settings = Settings(_env_file=args.env_file or None)
        state.update(
            settings=settings,
            config=load_app_config(settings.config_dir),
            texts=load_texts(settings.config_dir),
        )
        return f"ENV={settings.env}"

    check("Konfiguration", configuration)
    if failed:
        return 1
    settings: Settings = state["settings"]  # type: ignore[assignment]

    def start_conditions() -> None:
        problems = production_problems(settings, state["config"])  # type: ignore[arg-type]
        if problems:
            raise RuntimeError("; ".join(problems))

    def data_directory() -> None:
        if not settings.data_dir.is_dir():
            raise FileNotFoundError(f"{settings.data_dir} fehlt")
        with tempfile.NamedTemporaryFile(dir=settings.data_dir, suffix=".tmp"):
            pass

    def pdf() -> str:
        from app.services.pdf import render_pdf

        document = render_pdf(
            _sample_protocol(),
            config=state["config"],  # type: ignore[arg-type]
            texts=state["texts"],  # type: ignore[arg-type]
            signature=_sample_signature(),
            config_dir=settings.config_dir,
        )
        if not document.startswith(b"%PDF"):
            raise RuntimeError("no PDF produced")
        return f"{len(document) // 1024} kB"

    check("Startbedingungen", start_conditions)
    check("Datenverzeichnis beschreibbar", data_directory)
    check("PDF-Erzeugung", pdf)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
