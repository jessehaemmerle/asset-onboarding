# Übergabe – Geräteübergabe-App

Interne Tablet-Web-App der IT für Übergabeprotokolle: **Onboarding, Gerät hinzufügen,
Gerätetausch, Offboarding**. Die Geräte kommen aus AssetIT (nur lesend), der Mitarbeiter
unterschreibt am Tablet, das PDF landet in SharePoint und geht per Mail an die definierten
Empfänger. Die Spezifikation steht in [`SPEC.md`](SPEC.md), die Arbeitsregeln in
[`CLAUDE.md`](CLAUDE.md).

- [Überblick](#überblick)
- [Lokal entwickeln](#lokal-entwickeln)
- [Konfiguration](#konfiguration)
- [Einrichtung für ein frisches Setup](#einrichtung-für-ein-frisches-setup)
- [Deployment](#deployment)
- [Betriebs-Runbook](#betriebs-runbook)
- [Sicherheit und Datenschutz](#sicherheit-und-datenschutz)
- [Offene Punkte](#offene-punkte)

## Überblick

```
Tablet ──HTTPS──> nginx ──> App (FastAPI, 1 Prozess)
                              ├─ SQLite (WAL) + lokale PDFs im Volume /data
                              ├─ APScheduler: Sync, Outbox-Retry, Aufräumen
                              ├─ AssetIT  (nur GET, 1 Request / 4 s)
                              ├─ Entra ID (OIDC-Login, Gruppe GG_IT_Geraeteuebergabe)
                              └─ Microsoft Graph (SharePoint-Upload, Mail) bzw. SMTP
```

Ablauf am Tablet: Anmelden → Mitarbeiter suchen → Vorgang wählen → Geräte prüfen →
Zusammenfassung → „An Mitarbeiter übergeben“ (ab hier ist das Tablet gesperrt) → Unterschrift →
IT entsperrt mit PIN → Statusanzeige PDF / SharePoint / Mail.

Wichtige Eigenschaften:

- **AssetIT wird nie verändert.** Der Client kennt nur `authenticate` und GET. Ein- und
  Auschecken bleibt in AssetIT/Jira; die Mail enthält die Liste „Noch in AssetIT einchecken“.
- **Reihenfolge:** neue Geräte zuerst in AssetIT auschecken, dann protokollieren; zurückgenommene
  Geräte erst protokollieren, dann in AssetIT einchecken.
- **Jedes Protokoll speichert einen Snapshot** der Geräte (Tag, Name, Modell, Seriennummer).
- **Die Unterschrift geht nicht verloren:** nach dem Unterschreiben wird sofort lokal ein PDF
  erzeugt; Upload und Mail laufen danach im Hintergrund und werden bei Fehlern wiederholt.

## Lokal entwickeln

Voraussetzungen: Python 3.12, [uv](https://docs.astral.sh/uv/), für PDFs die Pango-Bibliotheken
(Debian/Ubuntu: `apt install libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0`).

```bash
uv sync
cp .env.example .env        # ENV=dev setzen, AUTH_DEV_USER einkommentieren
uv run python scripts/dev_seed.py   # erfundene Personen und Geräte
uv run uvicorn app.main:app --reload
```

Mit `ENV=dev` gilt: Anmeldung ohne SSO als `AUTH_DEV_USER`, Mails werden nur protokolliert
(`MAIL_TRANSPORT=console`), der SharePoint-Upload wird übersprungen, solange Graph nicht
konfiguriert ist, und die IT-PIN lautet `000000`, solange kein `IT_PIN_HASH` gesetzt ist. Mit
`ENV=prod` ist nichts davon möglich; die App startet dann nur mit vollständiger Konfiguration.

| Zweck | Befehl |
|---|---|
| Tests | `uv run pytest -q` |
| Lint, Format, Typen | `uv run ruff check . && uv run ruff format --check . && uv run mypy app` |
| Migration erzeugen | `uv run alembic revision --autogenerate -m "<msg>"` |
| Migration anwenden | `uv run alembic upgrade head` (passiert beim App-Start automatisch) |
| Sync von Hand | `uv run python -m app.sync --full` bzw. `--incremental` |
| Container (Produktion) | `docker compose up --build` |
| Container zum Ausprobieren | `docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build` |
| Selbsttest (ohne externe Dienste) | `uv run python -m app.selfcheck` |
| Lockfile für das Image | `uv lock && uv export --no-dev --format requirements-txt -o requirements.lock` |

Die CI (`.github/workflows/ci.yml`) führt Lint, Typprüfung und Tests aus, prüft das Lockfile und
baut das Image, startet es und rendert darin ein PDF.

Tests machen keine echten Netzwerkaufrufe (HTTP ist mit `respx` gemockt, ein Guard in
`tests/conftest.py` lässt jeden echten Verbindungsaufbau fehlschlagen). Zeitabhängiges
(Rate-Limit, Retry, Aufräumen) läuft über eine injizierbare Uhr.

## Konfiguration

| Wo | Was |
|---|---|
| `.env` (nie einchecken) | Secrets und Umgebung: siehe [`.env.example`](.env.example) |
| `config/app.yaml` | Empfänger je Vorgang, Zubehörliste, SharePoint-Basisordner, Sync-/Retry-Intervalle, Aufbewahrung |
| `config/texts.yaml` | Bestätigungstexte, Version der IT-Nutzungsrichtlinie, `hr_approved` |
| `config/logo.png` (optional) | Logo für den PDF-Kopf, über `branding.logo_path` aktivieren |

Die Platzhalter-Empfänger mit der Domain `.invalid` verhindern den Start mit `ENV=prod`.

## Einrichtung für ein frisches Setup

### 1. AssetIT-API-Key

In AssetIT unter *Settings > Preferences > API Integration* einen API-Key anlegen (ein
AssetIT-Admin). Client-ID und Secret in `.env` als `ASSETIT_CLIENT_ID` / `ASSETIT_CLIENT_SECRET`
eintragen, `ASSETIT_BASE_URL` passend zur Datenresidenz (EU: Vorgabewert).

Das Limit von **1 Request pro 4 Sekunden pro Key** hält die App selbst ein. Den Key
ausschließlich für diese App verwenden, sonst teilen sich mehrere Systeme das Limit.

### 2. Login: App-Registrierung in Entra ID

1. *App-Registrierungen > Neue Registrierung*, Kontotyp „Nur dieses Verzeichnis“.
2. Plattform **Web**, Umleitungs-URI `https://<APP_BASE_URL>/auth/callback`.
3. *Zertifikate & Geheimnisse*: Client Secret anlegen → `OIDC_CLIENT_SECRET`.
4. *Tokenkonfiguration > Gruppenanspruch hinzufügen*: **„Der Anwendung zugewiesene Gruppen“**,
   für ID-Token die **Gruppen-ID** ausgeben. Diese Variante vermeidet den Überlauf des
   `groups`-Claims bei Benutzern mit sehr vielen Gruppen; ein Überlauf wird von der App als
   „kein Zugriff“ behandelt.
5. *Unternehmensanwendungen > (die App) > Benutzer und Gruppen*: `GG_IT_Geraeteuebergabe`
   zuweisen, unter *Eigenschaften* „Zuweisung erforderlich“ aktivieren.
6. `OIDC_TENANT_ID`, `OIDC_CLIENT_ID` und die Objekt-ID der Gruppe als `AUTH_ALLOWED_GROUP_ID`
   eintragen.

Der Login braucht nur `openid profile email`, also **keine Graph-Berechtigung**.

### 3. Graph: SharePoint-Upload mit `Sites.Selected`

Eine zweite App-Registrierung (oder dieselbe) für den App-Only-Zugriff:

1. *API-Berechtigungen > Microsoft Graph > Anwendungsberechtigungen*: **`Sites.Selected`**,
   `Mail.Send` (falls Mail über Graph läuft) und `User.Read.All` (für den Personenabgleich,
   siehe Abschnitt 6). Administratorzustimmung erteilen. **Kein** `Sites.ReadWrite.All`.
2. Zertifikat hochladen (bevorzugt) oder Client Secret anlegen. Das PEM mit privatem Schlüssel
   als Docker Secret bereitstellen: `GRAPH_CLIENT_CERT_PATH`, `GRAPH_CLIENT_CERT_THUMBPRINT`.
3. Schreibrecht **nur auf die eine Site** vergeben, z. B. im Graph Explorer als Site-Besitzer
   bzw. SharePoint-Admin:

   ```http
   POST https://graph.microsoft.com/v1.0/sites/{site-id}/permissions
   Content-Type: application/json

   {
     "roles": ["write"],
     "grantedToIdentities": [
       { "application": { "id": "<GRAPH_CLIENT_ID>", "displayName": "Uebergabe-App" } }
     ]
   }
   ```

   Alternativ mit PnP-PowerShell: `Grant-PnPAzureADAppSitePermission -AppId <id> -DisplayName
   "Uebergabe-App" -Site <url> -Permissions Write`.
4. Site- und Laufwerks-ID ermitteln und eintragen:
   `GET /sites/{hostname}:/sites/{pfad}` → `id` = `SHAREPOINT_SITE_ID`;
   `GET /sites/{site-id}/drives` → `id` der Bibliothek = `SHAREPOINT_DRIVE_ID`.
5. Der Basisordner steht in `config/app.yaml` (`sharepoint.base_folder`). Fehlende Ordner
   (`/{Basisordner}/{Nachname}_{Vorname}/`) legt die App selbst an.

### 4. Mail

**Variante Graph** (`MAIL_TRANSPORT=graph`, Absender-Mailbox liegt in Exchange Online):
`Mail.Send` (Anwendung) wird mit *RBAC for Applications* auf die eine Absender-Mailbox
eingeschränkt. In Exchange Online PowerShell:

```powershell
Connect-ExchangeOnline
New-ServicePrincipal -AppId <GRAPH_CLIENT_ID> -ObjectId <Objekt-ID der Unternehmensanwendung> -DisplayName "Uebergabe-App"
New-ManagementScope -Name "Uebergabe-Absender" -RecipientRestrictionFilter "PrimarySmtpAddress -eq 'it-uebergabe@<domain>'"
New-ManagementRoleAssignment -App <GRAPH_CLIENT_ID> -Role "Application Mail.Send" -CustomResourceScope "Uebergabe-Absender"
Test-ServicePrincipalAuthorization -Identity "Uebergabe-App" -Resource it-uebergabe@<domain>
```

Wichtig: Bei dieser Variante darf `Mail.Send` **nicht** zusätzlich tenantweit in Entra ID
zugestimmt sein, sonst gilt die Einschränkung nicht. Änderungen brauchen bis zu zwei Stunden.

**Variante SMTP** (`MAIL_TRANSPORT=smtp`, interner Relay): `SMTP_HOST`, `SMTP_PORT` und
`SMTP_STARTTLS` (Pflichtangabe: `true`, oder bewusst `false` für einen Relay ohne TLS), optional
`SMTP_USERNAME` / `SMTP_PASSWORD` (nur mit STARTTLS).

In beiden Fällen `MAIL_SENDER` setzen und die Empfänger in `config/app.yaml` eintragen.

### 5. IT-PIN und Session-Secret

```bash
python -m app.auth.pin                                         # fragt die PIN ab (mind. 6 Zeichen), gibt IT_PIN_HASH=… aus
python -c "import secrets; print(secrets.token_urlsafe(48))"   # SESSION_SECRET
```

Im Container: `docker compose run --rm app python -m app.auth.pin`.

### 6. Personen (Konto-ID → Name, E-Mail)

AssetIT liefert als Zuweisung nur die Atlassian-Konto-ID. Standard ist die Mapping-Tabelle
(`PERSON_RESOLVER=mapping`): unter **Admin > Personen pflegen** einzeln eintragen oder per CSV
importieren (`account_id;display_name;email;upn;department`, UTF-8). Konten mit Geräten, aber
ohne Namen, listet die Seite auf. Mit `PERSON_RESOLVER=jira` fragt die App neue Konten bei Jira
ab (`JIRA_*`); manuell gepflegte Einträge werden dabei nie überschrieben.

**Abgleich mit Entra ID** (`persons.entra_enrichment` in `config/app.yaml`): Ist bei einer Person
ein UPN hinterlegt, holt die App Name, Mail und Abteilung per `GET /users/{upn}` aus Entra ID,
sofort beim Speichern, nach einem CSV-Import und danach einmal täglich. Es genügt dann, Konto-ID
und UPN zu pflegen (`account_id;display_name;upn` mit leerem Namen).

| Wert | Liefert | Graph-Anwendungsberechtigung |
|---|---|---|
| `full` (eingestellt) | Name, Mail, Abteilung | `User.Read.All` |
| `basic` | Name, Mail | `User.ReadBasic.All` |
| `off` | nichts | keine |

Regeln des Abgleichs:

- Entra ID liefert den Namen nur, solange der Eintrag keinen hat oder noch den zuletzt aus Entra
  übernommenen trägt (eine Umbenennung in Entra zieht also nach). Mit dem Namen kommen Vor- und
  Nachname sowie die Abteilung; eine gepflegte E-Mail-Adresse bleibt stehen.
- Ein von Hand eingetragener Name, der von Entra abweicht, wird **nicht** überschrieben. Die
  Personenliste zeigt dann „Entra ID nennt für diesen UPN …“, damit ein vertippter UPN auffällt.
  Stimmt der UPN, übernimmt die Schaltfläche daneben Name, Mail und Abteilung aus Entra ID.
  Doppelt vergebene UPNs werden ebenfalls markiert.
- Wird bei einem Eintrag nur der UPN korrigiert, holt die App Name, Mail und Abteilung für den
  neuen UPN neu, damit keine Daten der zuvor falsch zugeordneten Person stehen bleiben.
- Eine Zeile nur mit Konto-ID und UPN setzt den UPN und löscht nichts, was schon bekannt ist.
- Schlägt die Abfrage fehl (fehlende Berechtigung, Drosselung, Ausfall), bricht der Lauf ab
  (Log-Event `person.directory_failed`); alles andere läuft weiter, der nächste Lauf folgt am
  nächsten Tag oder beim nächsten Speichern.

`User.Read.All` erlaubt der App, die Profile **aller** Benutzer des Mandanten zu lesen; die App
fragt nur die hinterlegten UPNs einzeln ab.

**Vor- und Nachname:** Dateiname und SharePoint-Ordner heißen `Nachname_Vorname`. Kommen Vor- und
Nachname getrennt aus Entra ID, der CSV (`given_name;surname`) oder dem Formular, gelten diese.
Sonst wird der Anzeigename zerlegt: letztes Wort samt Zusätzen wie „van der“ oder „von“ ist der
Nachname; Titel („Dr.“, „Mag.a“, „MSc“) und Klammerzusätze („(Extern)“) zählen nicht mit. Jedes
Protokoll speichert beides beim Anlegen, spätere Änderungen an der Person benennen nichts um.

## Deployment

```bash
cp .env.example .env    # ENV=prod, alle Werte ausfüllen; chmod 600 .env
docker compose up -d --build
curl -s http://127.0.0.1:8000/healthz    # {"status":"ok"}
docker compose exec app python -m app.selfcheck   # Konfiguration, Startbedingungen, Datenverzeichnis, PDF
```

- Der Container lauscht nur auf `127.0.0.1:8000`; davor steht der vorhandene nginx mit internem
  Zertifikat. Die App ist nicht für das Internet gedacht.
- **Genau eine Instanz, ein Worker.** Scheduler und Rate-Limiter leben im Prozess.
- `docker-compose.yml` setzt `ENV=prod` fest. Fehlt ein Pflichtwert, startet der Container nicht
  und nennt den fehlenden Wert im Log; es gibt keinen stillen Rückfall auf Testbetrieb.
- Der Container läuft als unprivilegierter Benutzer mit schreibgeschütztem Dateisystem; nur
  `/data` (Volume) und `/tmp` sind beschreibbar.

nginx (Auszug):

```nginx
server {
    listen 443 ssl;
    server_name uebergabe.intern.example;      # muss zu APP_BASE_URL passen
    client_max_body_size 6m;
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
    }
}
```

Tablet: im Kiosk-Modus (Geführter Zugriff bzw. Intune-Kiosk) auf die App-URL beschränken.

## Betriebs-Runbook

**Admin-Seite `/admin`:** Sync-Stand, fehlgeschlagene Jobs mit „Erneut versuchen“,
Protokollliste mit Filter, Personenpflege, Audit-Log.

| Situation | Was die App tut | Was zu tun ist |
|---|---|---|
| SharePoint oder Mail nicht erreichbar | Status `FAILED_UPLOAD` / `FAILED_MAIL`, Wiederholung nach 5, 10, 20, 40, dann alle 60 Minuten | nichts; das PDF liegt lokal |
| 24 Stunden lang erfolglos | Alarm-Mail an `alert_recipients`, keine weiteren automatischen Versuche | Ursache beheben, dann unter `/admin` „Erneut versuchen“ |
| Alarm-Mail selbst nicht zustellbar | wird bei jedem Lauf (alle 5 Minuten) erneut versucht; Log-Event `outbox.alert_failed` | Mail-Transport prüfen |
| AssetIT antwortet mit 429 | Backoff (8 s, 16 s, …), höchstens 5 Versuche pro Request | bei Häufung prüfen, ob der Key noch woanders genutzt wird |
| AssetIT nicht erreichbar | Sync schlägt fehl, Cache bleibt unverändert, Anzeige „Letzter Abruf fehlgeschlagen“ | Protokolle sind mit dem letzten Stand weiter möglich |
| Gerät fehlt in der Liste | | in AssetIT auschecken, dann am Tablet „Aktualisieren“ |
| Person ohne Namen | Vorgang ist gesperrt | Admin > Personen pflegen |
| Tablet hängt im Unterschriftsmodus | gewollt; die Sperre hängt am Protokoll und übersteht Neuanmeldung, Ablauf der Sitzung und Neustart | „Für die IT“ aufklappen, PIN eingeben (geht auch von einem anderen Gerät desselben IT-Benutzers unter `/sign`) |
| PIN fünfmal falsch | Sperre für 5 Minuten | warten |
| Neustart während Upload oder Mail | beim Start und alle 5 Minuten werden offene Protokolle fortgesetzt | nichts |

**Sync:** Voll-Sync alle `sync.full_interval_minutes` (Vorgabe 10). Bei 1.000 Geräten sind das
10 Requests, also rund 40 Sekunden. Inkrementell (`sync.incremental_enabled`) erst aktivieren,
nachdem `sort=-updatedAt` einmal in Swagger geprüft wurde; liefert die API die Seite unsortiert,
fällt die App von selbst auf den Voll-Sync zurück. `python -m app.sync` teilt sich das
Rate-Limit mit dem laufenden Server über `/data/assetit.lock`.

**Logs:** JSON auf stdout (`docker compose logs app`), ohne Namen, E-Mail-Adressen,
Unterschriften oder Tokens. Für Wazuh interessante Events: `auth.login`, `auth.denied`,
`auth.failed`, `sign.unlock_failed`, `protocol.signed`, `outbox.step_failed`,
`outbox.alert_sent`, `sync.failed`, `job.failed`.

**Backup:** Das Volume `uebergabe-data` enthält `uebergabe.db` (plus `-wal`/`-shm`) und `pdf/`.
Konsistent sichern mit `sqlite3 /data/uebergabe.db ".backup '/backup/uebergabe.db'"` oder bei
gestopptem Container. Die Sicherung enthält personenbezogene Daten: verschlüsselt ablegen und
die Wiederherstellung einmal testen. Die verbindliche Ablage der PDFs ist SharePoint.

**Aufräumen (stündlich):** lokale PDFs 30 Tage nach dem Upload abgeschlossener Protokolle
(`cleanup.local_pdf_retention_days`), Entwürfe nach 24 Stunden. Solange die Mail eines
Protokolls noch aussteht, bleibt sein PDF liegen (es wird für den Anhang gebraucht). Das Unterschriftsbild wird
gelöscht, sobald das PDF existiert; der SHA-256-Hash des PDFs bleibt in der Datenbank.

**Zugriff entziehen:** Benutzer aus der Gruppe entfernen (wirkt beim nächsten Login, spätestens
nach 10 Stunden bzw. 15 Minuten Inaktivität). Sofort für alle: `SESSION_SECRET` ändern und neu
starten. Kompromittierte Schlüssel (AssetIT, Graph, Jira, SMTP) beim Anbieter rotieren, `.env`
anpassen, neu starten.

**Update:** `git pull && docker compose up -d --build`. Migrationen laufen beim Start. (Bis
zum ersten Produktivstart wurde die Anfangsmigration noch überarbeitet: Testdatenbanken aus
früheren Ständen bitte verwerfen und mit leerem Volume beginnen.) Vendor-
Dateien (HTMX, signature_pad, Fonts) liegen lokal, siehe `app/web/static/vendor/README.md`.

## Sicherheit und Datenschutz

- Login über Entra ID (OIDC Authorization Code + PKCE), nur für eine Gruppe. Session-Cookie
  `HttpOnly`, `Secure`, `SameSite=Lax`, 15 Minuten Leerlauf, höchstens 10 Stunden.
- CSRF-Token auf jedem POST, strikte Content-Security-Policy ohne Inline-Skripte, keine
  externen Ressourcen.
- Der Unterschriftsmodus sperrt serverseitig alles außer den Unterschriftsseiten. Die Sperre
  gilt für den IT-Benutzer, der übergeben hat, auf allen seinen Sitzungen, und endet nur mit der
  IT-PIN (scrypt-Hash, Sperre nach fünf Fehlversuchen).
- Anfragen sind auf 6 MB begrenzt (auch ohne `Content-Length`); der Host-Header muss zu
  `APP_BASE_URL` passen.
- Least Privilege: AssetIT nur lesend, Graph mit `Sites.Selected` (eine Site), `Mail.Send`
  (eine Mailbox) und `User.Read.All` nur lesend für den Personenabgleich.
- Datenminimierung: Unterschrift nur im PDF, lokale PDFs befristet, keine Personendaten in Logs.
- Einmal je Protokoll kann eine Mail doppelt ankommen: wenn der Prozess genau zwischen Versand
  und Vermerk in der Datenbank abstürzt (weder SMTP noch Graph kennen einen Idempotenzschlüssel).

Sicherheitsprobleme bitte direkt an die IT-Leitung bzw. den Owner aus `SPEC.md` melden.

## Offene Punkte

Aus `SPEC.md` §13. Nichts davon ist geraten; alles liegt hinter Konfiguration.

| # | Punkt | Stand im Code |
|---|---|---|
| 1 | Zubehör aus AssetIT | nicht synchronisiert; manuelle Checkliste (`accessories` in `app.yaml`) |
| 2 | Liefert Jira die E-Mail? | Vorgabe Mapping-Tabelle mit Entra-Abgleich über den UPN; Jira hinter `PERSON_RESOLVER=jira` |
| 3 | Reihenfolge Check-out/Check-in | Hinweise am Tablet und Mail-Liste; abschaltbar mit `checkin_reminder_enabled` |
| 4 | Absender-Mailbox | `MAIL_TRANSPORT=graph` oder `smtp`, kein Vorgabewert in Produktion |
| 5 | SharePoint-Site, Bibliothek, Retention Label | IDs in `.env`; Retention Label wird nicht gesetzt |
| 6 | Empfänger, Kopie an Mitarbeiter | Platzhalter in `app.yaml`; `send_copy_to_employee: false` |
| 7 | Texte und Aufbewahrungsfrist | Entwurfstexte, `hr_approved: false` zeigt einen Hinweis im Admin |
| 8 | Tablet, Kiosk-Modus | keine Abhängigkeit im Code; siehe Deployment |
| 9 | Mengengerüst | `sync.full_interval_minutes` |
| 10 | `sort=-updatedAt` | `sync.incremental_enabled: false`, mit automatischem Rückfall |

Bewusste Abweichungen bzw. Auslegungen:

- **Rückgabe protokolliert, Check-in noch offen:** Ein laut Protokoll zurückgegebenes Gerät, das
  in AssetIT noch zugewiesen ist, gilt nicht als neu. Es wird erst wieder vorausgewählt, wenn
  AssetIT einen Check-out (`lastCheckout`) nach der Rückgabe zeigt; von Hand ankreuzen geht immer.
- **Live-Suche beim Tausch:** nutzt `GET /assets?query=` statt `/assets/search`, weil nur dieser
  Endpunkt auch Seriennummern findet.
- **Offboarding ohne Geräte** ist nicht möglich (ein Protokoll braucht mindestens ein Gerät).
- **Mail doppelt** ist in genau einem Absturzfenster möglich (siehe Sicherheit und Datenschutz).
