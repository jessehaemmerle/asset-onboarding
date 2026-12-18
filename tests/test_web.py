from __future__ import annotations

import io
import json
import logging
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.auth.pin import hash_pin
from app.context import AppContext
from app.db.models import AssetCache, AuditLog, Person, Protocol
from app.db.session import session_scope
from app.main import create_app
from app.services.protocols import ProtocolType, Status
from app.settings import Settings
from tests.conftest import FakeClock, signature_data_url, stroke_json
from tests.factories import ACCOUNT, CONFIG, TEXTS, seed_employee
from tests.test_outbox import FakeMailer, FakeUploader

PIN = "482913"
BASE = f"/people/{ACCOUNT}"


class App:
    def __init__(
        self, client: TestClient, clock: FakeClock, uploader: FakeUploader, mailer: FakeMailer
    ):
        self.client = client
        self.clock = clock
        self.uploader = uploader
        self.mailer = mailer
        self._csrf: str | None = None

    @property
    def ctx(self) -> AppContext:
        return self.client.app.state.ctx  # type: ignore[attr-defined,no-any-return]

    @property
    def csrf(self) -> str:
        if self._csrf is None:
            page = self.client.get("/admin/persons").text
            match = re.search(r'name="csrf_token" value="([^"]+)"', page)
            assert match, "no CSRF token on the page"
            self._csrf = match.group(1)
        return self._csrf

    def post(self, url: str, data: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        return self.client.post(
            url, data={"csrf_token": self.csrf, **(data or {})}, follow_redirects=False, **kwargs
        )

    def get(self, url: str, **kwargs: Any) -> Any:
        return self.client.get(url, follow_redirects=False, **kwargs)

    def seed(self, asset_ids: tuple[int, ...] = (1, 2, 3)) -> None:
        with session_scope(self.ctx.sessions) as session:
            seed_employee(session, self.clock, asset_ids)

    def protocol(self, protocol_id: int) -> Protocol:
        with session_scope(self.ctx.sessions) as session:
            protocol = session.get(Protocol, protocol_id)
            assert protocol is not None
            _ = protocol.items
            return protocol

    def draft(self, ptype: str = "ONBOARDING", data: dict[str, Any] | None = None) -> int:
        response = self.post(
            f"{BASE}/{ptype}", data or {"out": ["1", "2"], "accessory": ["Netzteil"]}
        )
        assert response.status_code == 303, response.text
        return int(response.headers["location"].rsplit("/", 1)[1])

    def sign(self, **overrides: str) -> Any:
        data = {"confirm": "yes", "signature": signature_data_url(), "strokes": stroke_json(60)}
        return self.post("/sign", {**data, **overrides})

    def finish_outbox(self, protocol_id: int | None = None) -> None:
        """Wait for the background processing that signing kicked off."""
        self.client.portal.call(self.ctx.outbox.wait_idle)  # type: ignore[union-attr]


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "env": "dev",
        "data_dir": tmp_path,
        "scheduler_enabled": False,
        "auth_dev_user": "ida.it@example.test",
        "it_pin_hash": hash_pin(PIN),
    }
    return Settings(_env_file=None, **{**values, **overrides})  # type: ignore[arg-type]


@pytest.fixture
def app(tmp_path: Path, clock: FakeClock) -> Iterator[App]:
    uploader, mailer = FakeUploader(), FakeMailer()
    application = create_app(
        make_settings(tmp_path),
        clock=clock,
        config=CONFIG,
        texts=TEXTS,
        uploader=uploader,
        mailer=mailer,
    )
    with TestClient(application) as client:
        yield App(client, clock, uploader, mailer)


# -- access ------------------------------------------------------------------------------------


def test_pages_require_login(tmp_path: Path, clock: FakeClock) -> None:
    application = create_app(make_settings(tmp_path, auth_dev_user=None), clock=clock)
    with TestClient(application) as client:
        for path in ["/", "/admin", "/admin/persons", f"{BASE}/SWAP", "/protocols/1", "/sign"]:
            response = client.get(path, follow_redirects=False)
            assert (response.status_code, response.headers["location"]) == (303, "/login"), path
        htmx = client.get("/sync/status", headers={"HX-Request": "true"}, follow_redirects=False)
        assert htmx.headers["HX-Redirect"] == "/login"
        assert client.get("/healthz").status_code == 200
        assert client.get("/login").status_code == 200


def test_every_post_route_rejects_requests_without_csrf_token(app: App) -> None:
    app.get("/")  # establish the session

    def post_paths(routes: Any) -> list[str]:
        found: list[str] = []
        for route in routes:
            if "POST" in (getattr(route, "methods", None) or set()):
                found.append(route.path)
            nested = getattr(getattr(route, "original_router", None), "routes", None)
            found += post_paths(nested or getattr(route, "routes", None) or [])
        return found

    posts = post_paths(app.client.app.routes)  # type: ignore[attr-defined]
    assert len(posts) >= 13
    assert "/logout" in posts
    assert "/admin/persons/import" in posts

    for path in posts:
        url = re.sub(r"\{[^}]+\}", "1", path)
        response = app.client.post(url, data={"q": "x"}, follow_redirects=False)
        assert response.status_code == 403, f"{path} accepted a POST without CSRF token"
        wrong = app.client.post(url, data={"csrf_token": "wrong"}, follow_redirects=False)
        assert wrong.status_code == 403, path


def test_csrf_token_is_accepted_from_the_htmx_header(app: App) -> None:
    app.seed()
    response = app.client.post(
        "/people/search", data={"q": "Jürgen"}, headers={"X-CSRF-Token": app.csrf}
    )

    assert response.status_code == 200
    assert "Jürgen Österreicher" in response.text


def test_security_headers_and_cookie_flags(app: App) -> None:
    response = app.get("/")

    csp = response.headers["content-security-policy"]
    assert "default-src 'none'" in csp
    assert "script-src 'self'" in csp
    assert "unsafe-inline" not in csp
    assert "frame-ancestors 'none'" in csp
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie
    assert "samesite=lax" in cookie
    assert "max-age=900" in cookie


def test_pages_contain_no_inline_scripts_styles_or_external_urls(app: App) -> None:
    app.seed()
    draft_id = app.draft()
    pages = [
        "/",
        BASE,
        f"{BASE}/SWAP",
        f"{BASE}/OFFBOARDING",
        f"/protocols/{draft_id}",
        "/admin",
        "/admin/persons",
        "/login",
    ]
    app.post(f"/protocols/{draft_id}/handover")
    pages.append("/sign")

    for path in pages:
        html = app.get(path).text if path != "/sign" else app.get("/sign").text
        assert not re.search(r"<script(?![^>]*\bsrc=)", html), path
        assert not re.search(r"<style|\sstyle=|\son\w+=", html), path
        assert not re.search(r"""(src|href)=["']https?://""", html), path
        assert "cdn" not in html.lower(), path


def test_session_ends_after_the_maximum_lifetime(tmp_path: Path, clock: FakeClock) -> None:
    from app.auth.session import ItUser, session_expired, start_session

    class Request:
        session: dict[str, Any] = {}  # noqa: RUF012

    request = Request()
    start_session(request, ItUser("ida@example.test", "Ida"), clock)  # type: ignore[arg-type]

    clock.advance(hours=9)
    assert not session_expired(request, clock, 10)  # type: ignore[arg-type]
    clock.advance(hours=2)
    assert session_expired(request, clock, 10)  # type: ignore[arg-type]


def test_production_cookie_is_secure_and_placeholders_block_the_start(tmp_path: Path) -> None:
    from tests.test_settings import PROD

    settings = Settings(
        _env_file=None, **{**PROD, "data_dir": tmp_path, "scheduler_enabled": False}
    )  # type: ignore[arg-type]
    application = create_app(settings)

    session_middleware = next(
        m for m in application.user_middleware if m.cls.__name__ == "SessionMiddleware"
    )
    assert session_middleware.kwargs["https_only"] is True
    assert session_middleware.kwargs["same_site"] == "lax"
    with pytest.raises(RuntimeError, match="placeholder recipients"), TestClient(application):
        pass


# -- screens 2 to 4 ----------------------------------------------------------------------------


def test_search_lists_people_and_flags_unknown_assignees(app: App) -> None:
    app.seed()
    with session_scope(app.ctx.sessions) as session:
        session.add(
            AssetCache(asset_id=90, assigned_to="712020:unknown", synced_at=app.clock.now())
        )

    page = app.get("/").text
    hit = app.post("/people/search", {"q": "österr"}).text
    miss = app.post("/people/search", {"q": "zzz"}).text

    assert "Jürgen Österreicher" in page
    assert "Name fehlt" in page
    assert "3 Geräte" in hit
    assert "Name fehlt" not in hit
    assert "Niemand gefunden" in miss


def test_operation_page_offers_the_four_operations(app: App) -> None:
    app.seed()

    page = app.get(BASE).text

    for label in ["Onboarding", "Gerät hinzufügen", "Gerätetausch", "Offboarding"]:
        assert label in page
    assert app.get("/people/unknown-account").status_code == 404
    assert app.get(f"{BASE}/NOPE").status_code == 404


def checked(html: str, name: str) -> list[str]:
    return re.findall(rf'name="{name}" value="(\d+)"[^>]*\bchecked', html)


def test_review_preselection_follows_the_operation(app: App) -> None:
    app.seed()
    first = app.draft("ONBOARDING", {"out": ["1"]})
    app.post(f"/protocols/{first}/handover")
    app.sign()
    app.post("/sign/unlock", {"pin": PIN})

    onboarding = app.get(f"{BASE}/ONBOARDING").text
    add = app.get(f"{BASE}/ADD").text
    swap = app.get(f"{BASE}/SWAP").text
    offboarding = app.get(f"{BASE}/OFFBOARDING").text

    assert checked(onboarding, "out") == ["1", "2", "3"]
    assert checked(add, "out") == ["2", "3"]
    assert re.search(r'name="out" value="1"[^>]*disabled', add)
    assert "Bereits protokolliert" in add
    assert checked(swap, "out") == ["2", "3"]
    assert checked(swap, "in") == []
    assert re.findall(r'id="in-(\d+)"', swap) == ["1", "2", "3"]  # documented asset first
    assert checked(offboarding, "status_1") == []
    assert offboarding.count('value="MISSING"') == 3


def test_invalid_selection_is_shown_again_with_the_entered_values(app: App) -> None:
    app.seed()

    response = app.post(
        f"{BASE}/OFFBOARDING",
        {
            "status_1": "RETURNED",
            "cond_1": "DAMAGED",
            "in_note_1": "Displayriss",
            "status_2": "MISSING",
        },
    )

    assert response.status_code == 422
    assert "für jedes Gerät" in response.text
    assert 'value="Displayriss"' in response.text
    assert re.search(r'name="cond_1" value="DAMAGED" checked', response.text)
    with session_scope(app.ctx.sessions) as session:
        assert session.scalars(select(Protocol)).all() == []


def test_asset_ids_from_other_people_cannot_be_smuggled_into_a_draft(app: App) -> None:
    app.seed()
    with session_scope(app.ctx.sessions) as session:
        session.add(
            AssetCache(
                asset_id=50,
                asset_tag="MB-00050",
                assigned_to="someone-else",
                synced_at=app.clock.now(),
            )
        )

    response = app.post(f"{BASE}/ONBOARDING", {"out": ["50"]})

    assert response.status_code == 422
    assert "nicht auswählbar" in response.text


def test_asset_search_finds_by_tag_and_serial(app: App) -> None:
    app.seed((1, 2, 3, 4))

    by_serial = app.post("/assets/search", {"q": "pf1old"}).text
    nothing = app.post("/assets/search", {"q": "nichtda"}).text

    assert "MB-00004" in by_serial
    assert "Zur Rücknahme hinzufügen" in by_serial
    assert "Kein Gerät gefunden" in nothing


def test_summary_can_be_changed_or_discarded(app: App) -> None:
    app.seed()
    draft_id = app.draft(
        "ONBOARDING", {"out": ["2"], "out_note_2": "mit Standfuß", "note": "Hinweis"}
    )

    summary = app.get(f"/protocols/{draft_id}").text
    edit = app.get(f"{BASE}/ONBOARDING?draft={draft_id}").text

    assert "An Mitarbeiter übergeben" in summary
    assert "mit Standfuß" in summary
    assert checked(edit, "out") == ["2"]
    assert 'value="mit Standfuß"' in edit

    assert app.post(f"/protocols/{draft_id}/discard").headers["location"] == BASE
    assert app.get(f"/protocols/{draft_id}").status_code == 404


def test_drafts_of_other_it_users_are_not_reachable(app: App) -> None:
    app.seed()
    draft_id = app.draft()
    with session_scope(app.ctx.sessions) as session:
        session.get(Protocol, draft_id).it_user_upn = "someone.else@example.test"  # type: ignore[union-attr]

    assert app.get(f"/protocols/{draft_id}").status_code == 404
    assert app.post(f"/protocols/{draft_id}/handover").status_code == 404
    assert app.post(f"/protocols/{draft_id}/discard").status_code == 404
    assert app.get("/").status_code == 200  # no lock was set


# -- signature mode ----------------------------------------------------------------------------


def test_signature_mode_locks_everything_but_the_signing_pages(app: App) -> None:
    app.seed()
    draft_id = app.draft()

    assert app.post(f"/protocols/{draft_id}/handover").headers["location"] == "/sign"

    for path in [
        "/",
        "/admin",
        "/admin/persons",
        BASE,
        f"/protocols/{draft_id}",
        f"/protocols/{draft_id}/done",
    ]:
        response = app.get(path)
        assert (response.status_code, response.headers["location"]) == (303, "/sign"), path
    assert app.post("/people/search", {"q": "x"}).headers["location"] == "/sign"
    assert app.post(f"/protocols/{draft_id}/discard").headers["location"] == "/sign"
    assert app.post("/logout").headers["location"] == "/sign"
    assert app.post("/admin/sync/full").headers["location"] == "/sign"
    htmx = app.get("/sync/status", headers={"HX-Request": "true"})
    assert htmx.headers["HX-Redirect"] == "/sign"

    page = app.get("/sign")
    assert page.status_code == 200
    assert "Hier unterschreiben" in page.text
    assert "MB-00001" in page.text
    assert "Ich bestätige den Erhalt" in page.text
    assert 'class="topbar"' not in page.text  # no navigation


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"signature": "", "strokes": "[]"}, "leer"),
        ({"strokes": stroke_json(3)}, "zu kurz"),
        ({"confirm": ""}, "Bestätigung ankreuzen"),
        ({"signature": "data:image/png;base64,AAAA"}, "nicht gelesen"),
    ],
)
def test_invalid_signatures_are_rejected(app: App, overrides: dict[str, str], message: str) -> None:
    app.seed()
    draft_id = app.draft()
    app.post(f"/protocols/{draft_id}/handover")

    response = app.sign(**overrides)

    assert response.status_code == 422
    assert message in response.text
    protocol = app.protocol(draft_id)
    assert (protocol.status, protocol.number, protocol.signature_png) == (Status.DRAFT, None, None)


def test_sign_without_handover_is_not_possible(app: App) -> None:
    app.seed()
    draft_id = app.draft()

    assert app.sign().headers["location"] == "/"
    assert app.protocol(draft_id).status == Status.DRAFT


def test_complete_swap_from_draft_to_done(app: App) -> None:
    app.seed((1, 2, 3, 4))
    with session_scope(app.ctx.sessions) as session:
        session.get(AssetCache, 4).assigned_to = None  # type: ignore[union-attr]
    draft_id = app.draft(
        "SWAP",
        {
            "out": ["1"],
            "in": ["4"],
            "cond_4": "WORN",
            "in_note_4": "Kratzer",
            "accessory": ["Netzteil"],
        },
    )
    app.post(f"/protocols/{draft_id}/handover")

    assert app.sign().headers["location"] == "/sign"

    thanks = app.get("/sign").text
    assert "Das Protokoll ist unterschrieben" in thanks
    assert "UEB-2026-0001" in thanks
    assert app.get("/").headers["location"] == "/sign"  # still locked until the IT enters the PIN

    protocol = app.protocol(draft_id)
    assert protocol.number == "UEB-2026-0001"
    assert protocol.signature_png is None  # already inside the PDF
    pdf = app.ctx.settings.pdf_dir / "2026-12-18_Tausch_Oesterreicher_Juergen_UEB-2026-0001.pdf"
    assert pdf.read_bytes().startswith(b"%PDF")

    wrong = app.post("/sign/unlock", {"pin": "000000"})
    assert wrong.status_code == 403
    assert "PIN stimmt nicht" in wrong.text
    assert app.get("/").headers["location"] == "/sign"

    unlocked = app.post("/sign/unlock", {"pin": PIN})
    assert unlocked.headers["location"] == f"/protocols/{draft_id}/done"
    app.finish_outbox(draft_id)

    done = app.get(f"/protocols/{draft_id}/done").text
    assert app.get(f"/protocols/{draft_id}/status").text.count('class="is-done"') == 3
    assert "hx-trigger" not in done  # nothing left to poll
    assert "Jetzt in AssetIT einchecken" in done
    assert "MB-00004" in done
    assert app.protocol(draft_id).status == Status.DONE
    assert app.uploader.calls[0][0] == "Oesterreicher_Juergen"
    assert len(app.mailer.protocol_mails) == 1
    with session_scope(app.ctx.sessions) as session:
        actions = [a.action for a in session.scalars(select(AuditLog).order_by(AuditLog.id))]
    background = {"uploaded", "mailed"}  # written by the outbox while the tablet is still locked
    assert [a for a in actions if a not in background] == [
        "draft_created",
        "handover",
        "signed",
        "pdf_created",
        "unlock_failed",
        "unlocked",
    ]
    assert background <= set(actions)


def test_signing_twice_is_impossible(app: App) -> None:
    app.seed()
    draft_id = app.draft()
    app.post(f"/protocols/{draft_id}/handover")
    app.sign()

    again = app.sign()

    assert again.status_code == 404
    assert app.protocol(draft_id).number == "UEB-2026-0001"


def test_leaving_signature_mode_before_signing_keeps_the_draft(app: App) -> None:
    app.seed()
    draft_id = app.draft()
    app.post(f"/protocols/{draft_id}/handover")

    response = app.post("/sign/unlock", {"pin": PIN})

    assert response.headers["location"] == f"/protocols/{draft_id}"
    assert app.get(f"/protocols/{draft_id}").status_code == 200
    assert app.protocol(draft_id).status == Status.DRAFT


def test_pin_guessing_is_throttled(app: App) -> None:
    app.seed()
    draft_id = app.draft()
    app.post(f"/protocols/{draft_id}/handover")

    for _ in range(5):
        app.post("/sign/unlock", {"pin": "111111"})
    locked = app.post("/sign/unlock", {"pin": PIN})

    assert locked.status_code == 403
    assert "Zu viele Fehlversuche" in locked.text
    app.clock.advance(minutes=6)
    assert app.post("/sign/unlock", {"pin": PIN}).status_code == 303


def test_status_fragment_reports_failures_and_keeps_the_promise_to_retry(app: App) -> None:
    from app.integrations.graph import GraphError

    app.seed()
    draft_id = app.draft()
    app.post(f"/protocols/{draft_id}/handover")
    app.uploader.failures = [GraphError("upload", 503)]
    app.sign()
    app.post("/sign/unlock", {"pin": PIN})
    app.finish_outbox(draft_id)

    fragment = app.get(f"/protocols/{draft_id}/status").text

    assert "wird automatisch erneut versucht" in fragment
    assert fragment.count('class="is-done"') == 1
    assert 'class="is-failed"' in fragment


# -- admin -------------------------------------------------------------------------------------


def signed_protocol(app: App, fail_upload: bool = False) -> int:
    from app.integrations.graph import GraphError

    app.seed()
    draft_id = app.draft()
    app.post(f"/protocols/{draft_id}/handover")
    if fail_upload:
        app.uploader.failures = [GraphError("upload", 503, "serviceNotAvailable")]
    app.sign()
    app.post("/sign/unlock", {"pin": PIN})
    app.finish_outbox(draft_id)
    return draft_id


def test_admin_lists_failed_jobs_and_retries_them(app: App) -> None:
    protocol_id = signed_protocol(app, fail_upload=True)

    page = app.get("/admin").text
    assert "Fehlgeschlagene Jobs" in page
    assert "Graph upload failed: HTTP 503" in page
    assert "Erneut versuchen" in page
    assert "noch nicht als von HR freigegeben" in page

    response = app.post(f"/admin/protocols/{protocol_id}/retry")

    assert response.headers["location"] == "/admin?notice=retry"
    assert app.protocol(protocol_id).status == Status.DONE
    assert "Alles zugestellt" in app.get("/admin").text


def test_admin_filters_protocols(app: App) -> None:
    signed_protocol(app)

    assert "UEB-2026-0001" in app.get("/admin?type=ONBOARDING&status=DONE").text
    assert "UEB-2026-0001" in app.get("/admin?number=ueb-2026-0001").text
    assert "Keine Protokolle" in app.get("/admin?type=SWAP").text
    assert "Keine Protokolle" in app.get("/admin?status=FAILED_MAIL").text
    assert app.get("/admin?status=%27%20OR%201=1--").status_code == 200  # ignored, not interpolated


def test_admin_serves_the_local_pdf_only_while_it_exists(app: App) -> None:
    protocol_id = signed_protocol(app)

    response = app.get(f"/admin/protocols/{protocol_id}/pdf")
    assert response.headers["content-type"] == "application/pdf"
    assert response.content.startswith(b"%PDF")
    assert "attachment" in response.headers["content-disposition"]

    for file in app.ctx.settings.pdf_dir.iterdir():
        file.unlink()
    assert app.get(f"/admin/protocols/{protocol_id}/pdf").status_code == 404
    assert app.get("/admin/protocols/9999/pdf").status_code == 404


def test_person_can_be_named_and_csv_imported(app: App) -> None:
    with session_scope(app.ctx.sessions) as session:
        session.add(AssetCache(asset_id=1, assigned_to=ACCOUNT, synced_at=app.clock.now()))

    assert ACCOUNT in app.get("/admin/persons").text
    assert f'value="{ACCOUNT}"' in app.get(f"/admin/persons?edit={ACCOUNT}").text

    saved = app.post(
        "/admin/persons",
        {"account_id": ACCOUNT, "display_name": "Max Muster", "email": "max@example.test"},
    )
    assert saved.status_code == 303
    assert (
        app.post(
            "/admin/persons", {"account_id": "x", "display_name": "Y", "email": "kaputt"}
        ).status_code
        == 422
    )

    csv = b"account_id;display_name;email\nacc-2;Erika Beispiel;erika@example.test\n"
    imported = app.post(
        "/admin/persons/import", files={"file": ("p.csv", io.BytesIO(csv), "text/csv")}
    )
    assert imported.status_code == 303

    broken = app.post(
        "/admin/persons/import",
        files={"file": ("p.csv", io.BytesIO(b"account_id;display_name\n;x\n"), "text/csv")},
    )
    assert broken.status_code == 422
    assert "Zeile 2" in broken.text

    with session_scope(app.ctx.sessions) as session:
        names = {p.account_id: (p.display_name, p.source) for p in session.scalars(select(Person))}
    assert names == {ACCOUNT: ("Max Muster", "manual"), "acc-2": ("Erika Beispiel", "csv")}


def test_sync_controls_cope_without_assetit(app: App) -> None:
    assert "nicht verbunden" in app.post("/sync/refresh").text
    assert app.post("/admin/sync/full").headers["location"] == "/admin?notice=sync_unconfigured"
    assert "nicht konfiguriert" in app.get("/admin").text


# -- privacy -----------------------------------------------------------------------------------


def test_logs_of_a_complete_run_contain_no_personal_data(
    app: App, caplog: pytest.LogCaptureFixture
) -> None:
    from app.logging_setup import JsonFormatter

    caplog.set_level(logging.DEBUG)
    app.post("/people/search", {"q": "Österreicher"})
    protocol_id = signed_protocol(app, fail_upload=True)
    app.post(f"/admin/protocols/{protocol_id}/retry")

    formatter = JsonFormatter()
    output = "\n".join(formatter.format(record) for record in caplog.records)
    assert "protocol.signed" in output
    assert "UEB-2026-0001" in output  # protocol numbers are fine
    for secret in [
        "Österreicher",
        "Jürgen",
        "juergen",
        "Abfüllung",
        "iVBOR",
        PIN,
        ProtocolType.ONBOARDING + " für",
    ]:
        assert secret not in output, secret
    for line in output.splitlines():
        json.loads(line)
