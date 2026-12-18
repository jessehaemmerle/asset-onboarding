# SPEC – Geräteübergabe-App (Arbeitstitel „Übergabe“)

Version 0.1 · Stand 2026-12-18 · Owner: Jesse Hämmerle (IT, Mohrenbrauerei)

---

## 1. Ziel

Eine interne Web-App, die am Tablet läuft und die Übergabe, Rücknahme und den Tausch von IT-Geräten mit Unterschrift dokumentiert.

- Die Gerätedaten kommen aus **AssetIT** (Jira-App von DevSamurai) über dessen REST-API.
- Der Mitarbeiter unterschreibt am Tablet.
- Ein PDF-Protokoll wird erzeugt und in einem **SharePoint-Ordner** abgelegt.
- Das PDF geht per **interner Mail** an definierte Empfänger.

Kein Papier, keine abgetippten Seriennummern, beim Austritt sofort klar, was zurückkommen muss.

## 2. Vorgänge (Use Cases)

| Code | Vorgang | Wann | Was wird unterschrieben |
|---|---|---|---|
| `ONBOARDING` | Onboarding | Neuer Mitarbeiter bekommt seine Erstausstattung | Erhalt aller aktuell zugewiesenen Assets |
| `ADD` | Gerät hinzufügen | Bestehender Mitarbeiter bekommt zusätzlich ein Gerät | Erhalt der neu ausgegebenen Assets |
| `SWAP` | Gerätetausch | z. B. neues Notebook gegen altes | Erhalt der neuen **und** Rückgabe der alten Assets |
| `OFFBOARDING` | Offboarding | Austritt | Rückgabe aller Assets (fehlende werden vermerkt) |

## 3. Wichtige Randbedingungen der AssetIT-API (geprüft am 2026-12-18 in der Swagger-Doku)

Doku: `https://eu.asset-it.atlas.devsamurai.com/api-docs/` (je nach Datenresidenz auch Default/US-URL)

- **Auth:** `POST /ast-forge/v1/apikeys/authenticate` mit `{ "clientId", "clientSecret" }` liefert ein Token. Header: `Authorization: JWT <token>`. API-Keys legt ein AssetIT-Admin unter *Settings > Preferences > API Integration* an.
- **Rate-Limit: 1 Request pro 4 Sekunden pro API-Key.** Das ist die wichtigste Einschränkung.
- **Assets:** `GET /ast-forge/assets` mit `status`, `offset`, `limit` (10/20/50/100), `sort` (z. B. `-name`), `query` (Name, Tag, Seriennummer, Modell, Custom Field) und `inTrash`. Außerdem `GET /ast-forge/assets/search` (Name und Tag) und `GET /ast-forge/assets/{id}`.
- **Es gibt keinen Filter nach zugewiesener Person.** Das Feld `assignedTo` enthält eine **Atlassian-accountId** (z. B. `712020:1142faae-…`).
- **`AssetRequest` (PUT/POST) enthält kein `assignedTo`.** Check-out und Check-in sind über die öffentliche API also nicht möglich, bzw. das ist nicht dokumentiert.
- Weitere Endpunkte: `accessories`, `components`, `consumables`, `licenses`, `models`, `categories`, `status`, `locations`, `departments`, `custom-fields`.
- Fehlerformat: `{ "errors": { "message": "…" } }`

### Daraus folgende Architekturentscheidungen

1. **Die App greift auf AssetIT nur lesend zu.** Die IT checkt Geräte weiterhin in AssetIT/Jira ein und aus. Die App dokumentiert und lässt unterschreiben.
2. **Lokaler Asset-Cache** (SQLite) mit Hintergrund-Sync statt Live-Abfrage pro Mitarbeiter:
   - Voll-Sync: alle Assets seitenweise mit `limit=100`. Bei 1.000 Assets sind das 10 Requests, also ca. 40 s.
   - Inkrementeller Sync: `sort=-updatedAt` und abbrechen, sobald `updatedAt` älter als der letzte Sync ist. **Vor dem Einbau prüfen, ob `updatedAt` als Sortierfeld funktioniert.** Falls nicht, wird alle 10 Minuten voll synchronisiert.
   - Button „Aktualisieren“ in der UI löst einen inkrementellen Sync aus.
3. **Ein zentraler Rate-Limiter** für alle AssetIT-Aufrufe (Token-Bucket, 1 pro 4 s, prozessweit). Bei `429` oder `401` gibt es Backoff bzw. einmalige Neu-Authentifizierung.
4. **Reihenfolge-Regel für die IT:**
   - Bei `ONBOARDING`, `ADD` und `SWAP` (neues Gerät) zuerst in AssetIT auschecken, dann das Protokoll in der App.
   - Bei `OFFBOARDING` und `SWAP` (altes Gerät) zuerst das Protokoll in der App, dann in AssetIT einchecken.
   - Damit das nicht vergessen wird, enthält die Info-Mail eine **Erinnerungsliste „Noch in AssetIT einchecken“**.
5. **Jedes Protokoll speichert einen Snapshot** der betroffenen Assets (Tag, Name, Modell, Seriennummer). So bleibt nachvollziehbar, was übergeben wurde, auch wenn das Asset später geändert oder gelöscht wird.

## 4. Ablauf am Tablet (Screens)

1. **Login:** IT-Mitarbeiter meldet sich per Entra ID SSO an (OIDC). Nur Mitglieder der Gruppe `GG_IT_Geraeteuebergabe` haben Zugriff.
2. **Mitarbeiter wählen:** Suchfeld mit Autovervollständigung über alle Personen, die im Cache als `assignedTo` vorkommen bzw. aus dem Personen-Mapping (siehe 6.2).
3. **Vorgang wählen:** vier große Kacheln: Onboarding / Gerät hinzufügen / Gerätetausch / Offboarding.
4. **Assets prüfen:**
   - `ONBOARDING`: alle zugewiesenen Assets, alle vorausgewählt.
   - `ADD`: zugewiesene Assets. Vorausgewählt sind nur jene, die in **keinem früheren Protokoll** dieses Mitarbeiters als ausgegeben vermerkt sind. Bereits protokollierte Assets werden ausgegraut angezeigt.
   - `SWAP`: zwei Spalten.
     - **Neu ausgegeben:** zugewiesene, noch nicht protokollierte Assets.
     - **Zurückgenommen:** Assets aus früheren Protokollen bzw. noch zugewiesene Assets, ergänzt durch eine Suche per Asset-Tag oder Seriennummer (`/assets/search` bzw. Cache).
     - Pro zurückgenommenem Asset den Zustand festhalten: `einwandfrei` / `Gebrauchsspuren` / `beschädigt` plus Freitext.
   - `OFFBOARDING`: Vereinigungsmenge aus aktuell zugewiesenen Assets und laut früheren Protokollen ausgegebenen, nicht zurückgenommenen Assets. Pro Asset: `zurückgegeben` / `fehlt` sowie den Zustand. Fehlende Assets werden im PDF und in der Mail **deutlich hervorgehoben**.
   - Bei allen Vorgängen: eine Zubehör-Checkliste (konfigurierbar, z. B. Netzteil, Dockingstation, Headset, Maus, Tasche, SIM-Karte) und ein Bemerkungsfeld.
   - Button „Aktualisieren“ (inkrementeller Sync) mit Anzeige „Stand: vor X Min.“
5. **Zusammenfassung**, dann „An Mitarbeiter übergeben“.
6. **Unterschriftsmodus:** Vollbild ohne Navigation. Angezeigt werden die Asset-Liste, der Bestätigungstext je Vorgang, die Checkbox „Ich bestätige …“, ein Unterschriftsfeld (signature_pad) sowie die Buttons „Löschen“ und „Unterschreiben“.
   - Die Unterschrift wird validiert: sie darf nicht leer sein und braucht eine Mindestanzahl an Punkten.
   - Den Unterschriftsmodus kann nur die IT verlassen (Re-Auth oder IT-PIN), damit der Mitarbeiter nicht im System herumklickt.
7. **Abschluss-Screen:** Statusanzeige ✓ PDF erstellt · ✓ SharePoint · ✓ Mail. Bei einem Fehler steht dort „wird automatisch erneut versucht“. Danach Button „Neuer Vorgang“.

## 5. PDF-Protokoll

- Erzeugung serverseitig mit HTML-Template und WeasyPrint. Format A4, Schrift ≥ 10 pt.
- **Dateiname:** `{YYYY-MM-DD}_{Vorgang}_{Nachname}_{Vorname}_{Protokollnr}.pdf`, z. B. `2026-12-18_Tausch_Muster_Max_UEB-2026-0042.pdf`. Nur `A-Z a-z 0-9 _ -`, Umlaute werden transliteriert.
- **Protokollnummer:** `UEB-{Jahr}-{laufend 4-stellig}`, fortlaufend pro Jahr.
- **Inhalt:**
  - Kopf: Logo, „Geräteübergabeprotokoll – {Vorgang}“, Protokollnummer, Datum und Uhrzeit
  - Mitarbeiter: Name, E-Mail, Abteilung (falls bekannt)
  - IT-Mitarbeiter: Name aus dem SSO-Login
  - Tabelle(n): Asset-Tag, Bezeichnung, Modell, Seriennummer, Kategorie, Zustand, Bemerkung
    - `SWAP`: zwei Tabellen, „Ausgegeben“ und „Zurückgenommen“
    - `OFFBOARDING`: Spalte „Status“ (zurückgegeben/fehlt). Fehlende Assets kommen zusätzlich in einen roten Hinweisblock.
  - Zubehör-Liste, Bemerkung
  - Bestätigungstext (je Vorgang, aus Config, inkl. Version der IT-Nutzungsrichtlinie)
  - Unterschrift (PNG), darunter Name, Ort (Götzis, konfigurierbar) sowie Datum und Uhrzeit
  - Fußzeile: Protokollnummer, „Seite x von y“, „Elektronisch erstellt mit Übergabe-App vX.Y“
- Der SHA-256-Hash des fertigen PDFs wird in der DB gespeichert (Manipulationsnachweis).

### Bestätigungstexte (Entwurf, mit HR abstimmen, in `config/texts.yaml`)

- **Ausgabe (ONBOARDING/ADD):** „Ich bestätige den Erhalt der oben angeführten Geräte und des Zubehörs in ordnungsgemäßem Zustand. Die IT-Nutzungsrichtlinie (Version {v}) habe ich zur Kenntnis genommen. Verlust oder Beschädigung melde ich umgehend der IT.“
- **Tausch (SWAP):** „Ich bestätige den Erhalt der unter ‚Ausgegeben‘ angeführten Geräte sowie die Rückgabe der unter ‚Zurückgenommen‘ angeführten Geräte im angegebenen Zustand.“
- **Rückgabe (OFFBOARDING):** „Ich bestätige die Rückgabe der als ‚zurückgegeben‘ markierten Geräte im angegebenen Zustand. Als ‚fehlt‘ markierte Geräte wurden nicht zurückgegeben.“

## 6. Integrationen

### 6.1 AssetIT (nur lesend)
- Client-ID und Secret kommen aus `.env`. Token wird im Speicher gecacht. Bei `401` erfolgt einmalig eine Neu-Authentifizierung.
- Genutzte Endpunkte: `authenticate`, `GET assets` (paginiert), `GET assets/{id}`, `GET assets/search`, `GET models` / `categories` / `status` (zum Auflösen der IDs, täglich gecacht).
- **Es werden keine schreibenden Endpunkte aufgerufen.** Der Client implementiert nur GET-Methoden und `authenticate`.

### 6.2 Personen (accountId → Name / E-Mail)
`assignedTo` ist eine Atlassian-accountId. Für Anzeige und Mail werden Name und E-Mail benötigt.
- **Variante A (bevorzugt):** Jira Cloud REST `GET /rest/api/3/user?accountId=…` mit einem Jira-API-Token eines Service-Accounts. **Offen:** Ist die E-Mail sichtbar? Das hängt von den Atlassian-Datenschutzeinstellungen bzw. Managed Accounts ab.
- **Variante B (Fallback):** Mapping-Tabelle `persons` (accountId ↔ UPN), gepflegt über eine kleine Admin-Seite oder per CSV-Import. Der Abgleich mit Entra ID erfolgt über Graph `GET /users` (Name und Abteilung).
- Abstraktion: Interface `PersonResolver`, damit A und B austauschbar sind.

### 6.3 SharePoint (Microsoft Graph, App-Only)
- App-Registrierung in Entra ID mit Client Credentials (Zertifikat bevorzugt, sonst Secret).
- Berechtigung **`Sites.Selected`** (Application). Danach Schreibrecht **nur auf die eine Site** vergeben (per Graph `POST /sites/{site-id}/permissions` oder PnP-PowerShell). **Kein** `Sites.ReadWrite.All`.
- Upload: `PUT /sites/{site-id}/drives/{drive-id}/root:/{Ordner}/{Datei}:/content` (für PDFs < 250 MB ausreichend).
- Ordnerstruktur: `/{Basisordner}/{Nachname}_{Vorname}/`. Fehlende Ordner anlegen; verifizieren, ob der Pfad-Upload sie automatisch erstellt, sonst vorher `POST …/children` mit `folder`.
- Die zurückgegebene `webUrl` wird in der DB gespeichert und in der Mail verlinkt.

### 6.4 Mail
- Konfigurierbarer Transport: `MAIL_TRANSPORT=graph|smtp`.
  - `graph`: `POST /users/{absender}/sendMail`, PDF als `fileAttachment` (< 3 MB, reicht). Berechtigung `Mail.Send` (Application), **eingeschränkt per Exchange Online RBAC for Applications** auf die Absender-Mailbox (z. B. `it-uebergabe@…`). Voraussetzung: Die Absender-Mailbox liegt in Exchange Online.
  - `smtp`: interner Relay (z. B. on-prem Exchange) als Fallback für die Hybrid-Umgebung.
- **Empfänger je Vorgang** in `config/app.yaml`, z. B.:
  ```yaml
  mail_recipients:
    ONBOARDING:  [hr@…, it@…]
    ADD:         [it@…]
    SWAP:        [it@…, buchhaltung@…]
    OFFBOARDING: [hr@…, it@…]
  send_copy_to_employee: true
  ```
- **Betreff:** `[Geräteübergabe] {Vorgang} – {Vorname Nachname} – {Protokollnr}`
- **Body** (HTML, kurz): Vorgang, Mitarbeiter, IT-Mitarbeiter, Liste der ausgegebenen und zurückgenommenen Assets, ggf. ein roter Block „FEHLT“, ein Link zum PDF in SharePoint, für die IT die Liste „Noch in AssetIT einchecken: …“ sowie das PDF als Anhang.

## 7. Verarbeitung und Fehlertoleranz

Jedes Protokoll durchläuft einen Status-Automaten, der persistent in SQLite gespeichert wird:

```
DRAFT → SIGNED → PDF_CREATED → UPLOADED → MAILED → DONE
                        ↘ FAILED_UPLOAD / FAILED_MAIL (Retry)
```

- Nach `SIGNED` wird das PDF **sofort lokal** in einem Volume gespeichert. Die Unterschrift geht so nie verloren.
- Upload und Mail laufen als Hintergrund-Jobs (Outbox-Pattern). Ein Retry erfolgt alle 5 Minuten mit exponentiellem Backoff, maximal 24 h. Danach wird eine Alarm-Mail an die IT geschickt.
- Alle Schritte sind idempotent: kein Doppel-Upload (gleicher Dateiname wird überschrieben, `conflictBehavior=replace` bewusst gesetzt) und kein Doppel-Mailversand (`mail_sent_at` wird geprüft).
- Admin-Seite `/admin`: Protokollliste mit Filter, fehlgeschlagene Jobs mit Button „Erneut versuchen“, Sync-Status sowie Zeitpunkt des letzten AssetIT-Syncs.

## 8. Datenmodell (SQLite, SQLAlchemy 2.x, Alembic)

- `protocol` (id, number, type, status, employee_account_id, employee_name, employee_email, employee_department, it_user_upn, it_user_name, accessories_json, note, policy_version, created_at, signed_at, pdf_path, pdf_sha256, sharepoint_url, mail_sent_at, last_error, retry_count, next_retry_at)
- `protocol_item` (id, protocol_id, asset_id, asset_tag, name, model, serial, category, direction `OUT|IN`, return_status `RETURNED|MISSING|null`, condition, note)
- `asset_cache` (asset_id, asset_tag, name, model_id, model_name, category_name, serial, status_name, assigned_to, updated_at, raw_json, synced_at)
- `person` (account_id, display_name, email, upn, department, source, updated_at)
- `sync_state` (key, value) mit z. B. `last_full_sync`, `last_incremental_sync`
- `audit_log` (ts, actor_upn, action, protocol_id, details_json)

## 9. Sicherheit und Datenschutz

- **Nur intern erreichbar** (VM im Server-VLAN, nginx-Reverse-Proxy mit internem Zertifikat), nicht ins Internet freigegeben.
- SSO über Entra ID (OIDC Authorization Code + PKCE), Zugriff nur für eine Gruppe, Session-Timeout 15 Minuten. Der Unterschriftsmodus sperrt die Navigation.
- CSRF-Schutz bei allen POSTs, sichere Cookies (`Secure`, `HttpOnly`, `SameSite=Lax`).
- Secrets nur in `.env` bzw. Docker Secrets, **nie im Repo**. `.env.example` mit Platzhaltern.
- Least Privilege: AssetIT-Key nur lesend genutzt, Graph mit `Sites.Selected` und auf eine Mailbox eingeschränktem `Mail.Send`.
- **Datenminimierung:**
  - Das Unterschrifts-PNG wird nach erfolgreicher PDF-Erzeugung aus der DB gelöscht. Es lebt nur im PDF weiter.
  - Lokale PDFs werden nach erfolgreichem Upload und **30 Tagen** gelöscht (konfigurierbar).
  - Keine Unterschriften oder personenbezogenen Daten in Logs.
- Logs als JSON auf stdout, optional über den Wazuh-Agent eingesammelt (Login, Protokoll erstellt, Upload/Mail fehlgeschlagen).
- Aufbewahrungsfrist und Bestätigungstexte vor dem Go-Live mit HR (ggf. Betriebsrat) abstimmen.

## 10. Technik-Stack

- Python 3.12, **FastAPI**, Jinja2-Templates, **HTMX** (keine SPA, kein Build-Schritt), etwas Vanilla-JS
- **signature_pad** (MIT) lokal unter `static/vendor/` abgelegt, **kein CDN** (Intranet)
- **WeasyPrint** für PDFs
- **httpx** (async) für AssetIT, Jira und Graph; **msal** für Graph-Tokens; **Authlib** für OIDC-Login
- **SQLAlchemy 2 + Alembic**, SQLite (WAL-Modus) im Volume
- **APScheduler** für Sync- und Retry-Jobs (im selben Prozess, nur 1 Worker!)
- Tests: **pytest**, **respx** (HTTP-Mocks), Fixtures mit Beispiel-JSON aus der AssetIT-Swagger-Doku
- Qualität: ruff, mypy (strict für `app/integrations/`)
- Betrieb: Docker + docker-compose, hinter dem vorhandenen nginx-Reverse-Proxy

## 11. Projektstruktur

```
geraete-uebergabe/
├─ CLAUDE.md
├─ SPEC.md
├─ docker-compose.yml
├─ Dockerfile
├─ .env.example
├─ config/
│  ├─ app.yaml            # Empfänger, Zubehör, Ordner, Sync-Intervalle
│  └─ texts.yaml          # Bestätigungstexte, Richtlinien-Version
├─ app/
│  ├─ main.py
│  ├─ settings.py         # pydantic-settings
│  ├─ auth/               # OIDC-Login, Gruppenprüfung, Unterschriftsmodus-Sperre
│  ├─ integrations/
│  │  ├─ assetit.py       # read-only Client + Rate-Limiter
│  │  ├─ persons.py       # PersonResolver (Jira / Mapping)
│  │  ├─ graph.py         # Token, SharePoint-Upload, sendMail
│  │  └─ smtp.py
│  ├─ services/
│  │  ├─ sync.py          # Voll-/Inkrementell-Sync
│  │  ├─ protocols.py     # Vorgangslogik, Vorauswahl, Statusautomat
│  │  ├─ pdf.py
│  │  └─ outbox.py        # Upload/Mail-Jobs, Retry
│  ├─ db/ (models.py, session.py, migrations/)
│  ├─ web/ (routes, templates/, static/)
│  └─ admin/
└─ tests/
```

## 12. Meilensteine für Claude Code (jeweils mit Definition of Done)

**M0 – Gerüst**
- Repo-Struktur, Dockerfile, compose, Settings, `/healthz`, ruff/mypy/pytest lauffähig, `.env.example`.
- DoD: `docker compose up` startet, `/healthz` liefert 200, `pytest` ist grün.

**M1 – AssetIT-Client und Sync**
- Read-only-Client, globaler Rate-Limiter (1/4 s), Re-Auth bei 401, Paginierung, Voll- und inkrementeller Sync, CLI `python -m app.sync --full|--incremental`.
- DoD: Tests mit respx decken Paginierung, 401→Re-Auth, 429→Backoff und Rate-Limit-Abstand ab (der Abstand wird mit einer gefakten Uhr geprüft, nicht mit echten Sleeps).

**M2 – Personen und UI-Grundgerüst**
- `PersonResolver` (Mapping-Tabelle und Jira-Variante hinter einem Feature-Flag), OIDC-Login, Gruppenprüfung, Screens 1–4 inkl. Vorauswahl-Logik je Vorgang.
- DoD: Unit-Tests für die Vorauswahl aller vier Vorgänge; Login ist lokal mit Dev-Bypass (`AUTH_DEV_USER`, nur wenn `ENV=dev`) testbar.

**M3 – Unterschrift und PDF**
- Unterschriftsmodus (Sperre, Validierung), PDF-Template für alle vier Vorgänge, Hash, Protokollnummern-Vergabe (transaktionssicher).
- DoD: Ein Golden-PDF-Test je Vorgang (Text extrahieren und Schlüsselfelder prüfen); eine leere Unterschrift wird abgelehnt.

**M4 – SharePoint, Mail, Outbox**
- Graph-Upload, Mail über Graph und SMTP, Status-Automat, Retry-Job, Alarm nach 24 h.
- DoD: Tests mit gemocktem Graph inkl. Fehlerfall, sodass der Retry greift; kein Doppelversand bei Neustart.

**M5 – Admin, Härtung, Doku**
- Admin-Seite, Audit-Log, Aufräum-Job (PNG, lokale PDFs), Security-Header, README mit Setup (App-Registrierung, Sites.Selected-Grant, RBAC for Applications, AssetIT-Key) und Betriebs-Runbook.
- DoD: `ship-check`/Security-Review ohne kritische Findings; README reicht für ein frisches Setup.

## 13. Offene Punkte (vor bzw. während M1/M2 klären)

1. **Zubehör in AssetIT:** Sind Zubehörteile (Netzteil, Dock …) als `accessories` mit Personenzuweisung gepflegt? Falls ja, ebenfalls synchronisieren; falls nein, bleibt die Checkliste manuell.
2. **accountId → E-Mail:** Liefert die Jira-API die E-Mail (Managed Accounts)? Sonst wird Variante B (Mapping) verwendet.
3. **Reihenfolge Check-out/Check-in:** Passt die Regel aus 3.4 zum gelebten Ablauf?
4. **Absender-Mailbox:** Liegt sie in Exchange Online (Graph) oder on-prem (SMTP)?
5. **SharePoint:** Welche Site und Bibliothek? Gibt es eine Aufbewahrungsrichtlinie (Retention Label)?
6. **Empfänger je Vorgang** sowie Kopie an den Mitarbeiter: ja/nein?
7. **Bestätigungstexte und Aufbewahrungsfrist:** Freigabe durch HR (ggf. Betriebsrat).
8. **Tablet:** iPad oder Android? Wird es per Intune verwaltet? Kiosk-Modus (Geführter Zugriff / Intune-Kiosk) auf die App-URL beschränken.
9. **Mengengerüst:** Wie viele Assets gibt es insgesamt? Das bestimmt Sync-Dauer und Intervall.
10. **Inkrementeller Sync:** Funktioniert `sort=-updatedAt`? (Einmal manuell in Swagger testen.)

## 14. Nicht im Umfang von V1 (Ideen für später)

- PDF zusätzlich als Anhang ans Jira-Ticket (Onboarding-/Offboarding-Issue) hängen
- Fotos vom Gerätezustand
- Leihgeräte mit Rückgabedatum und Erinnerung
- Check-out/Check-in direkt aus der App, falls DevSamurai dafür einen Endpunkt anbietet (beim Support anfragen)
- Anbindung an `Invoke-UserLifecycle.ps1`: Offboarding erst abschließen, wenn das Rückgabeprotokoll ohne „fehlt“ vorliegt
