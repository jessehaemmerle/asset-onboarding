# CLAUDE.md – Geräteübergabe-App

Die vollständige Spezifikation steht in `SPEC.md`. Lies sie vor jeder größeren Änderung.

## Kontext
- Interne Tablet-Web-App der IT (Mohrenbrauerei) für Übergabeprotokolle: Onboarding, Gerät hinzufügen, Gerätetausch, Offboarding.
- Quellen und Ziele: AssetIT-API (nur lesend), Jira/Entra (Personen), SharePoint und Mail über Microsoft Graph bzw. SMTP.
- UI-Sprache: **Deutsch (Österreich)**. Code, Bezeichner und Commits: Englisch.

## Harte Regeln
1. **AssetIT nur lesend.** Im Client existieren nur `authenticate` und GET-Methoden. Niemals POST/PUT/DELETE gegen AssetIT implementieren.
2. **Rate-Limit 1 Request / 4 s pro API-Key.** Alle AssetIT-Aufrufe laufen über den zentralen Limiter in `app/integrations/assetit.py`. Keine parallelen Requests, keine Umgehung.
3. **Keine Secrets im Code oder Repo.** Alles über `app/settings.py` (pydantic-settings) und `.env`. `.env.example` mit Platzhaltern pflegen.
4. **Keine Unterschriften, Tokens oder personenbezogenen Daten in Logs.** IDs und Protokollnummern sind ok.
5. **Least Privilege bei Graph:** nur `Sites.Selected` und `Mail.Send` (per RBAC for Applications eingeschränkt) sowie, am 2026-12-18 freigegeben, `User.Read.All` ausschließlich lesend für den Personenabgleich (`persons.entra_enrichment`). Keine weiteren Berechtigungen vorschlagen, ohne nachzufragen.
6. Nur **ein** App-Worker (APScheduler läuft im Prozess). Nicht auf mehrere Gunicorn-Worker umstellen.
7. Keine externen CDNs: JS/CSS (signature_pad, HTMX) liegen unter `app/web/static/vendor/`.
8. Statusübergänge von Protokollen nur über `services/protocols.py`. Upload und Mail müssen idempotent sein.

## Befehle
- Dev-Server: `uvicorn app.main:app --reload`
- Tests: `pytest -q`
- Lint/Typen: `ruff check . && ruff format --check . && mypy app`
- Migration: `alembic revision --autogenerate -m "<msg>"` und `alembic upgrade head`
- Sync manuell: `python -m app.sync --full` bzw. `--incremental`
- Container: `docker compose up --build`

## Arbeitsweise
- Meilensteinweise vorgehen (SPEC §12). Vor jedem Meilenstein einen kurzen Plan zeigen, danach die DoD prüfen und berichten.
- Tests zuerst für Integrationen und Vorgangslogik. HTTP immer mit `respx` mocken, keine echten Calls in Tests.
- Zeitabhängige Logik (Rate-Limiter, Retry, Aufräumen) mit injizierbarer Uhr bauen, keine `sleep`s in Tests.
- Beispiel-Responses der AssetIT-API liegen in `tests/fixtures/assetit/`. Sie basieren auf der Swagger-Doku; echte Responses können abweichen, Parser daher tolerant halten (unbekannte Felder ignorieren, `null` überall erlauben).
- Offene Punkte aus SPEC §13 **nicht raten**: hinter Config bzw. Feature-Flag legen und im Bericht als offen markieren.
- Abhängigkeiten vor dem Hinzufügen kurz begründen und auf Authentizität prüfen (Name, Maintainer, Downloads).
