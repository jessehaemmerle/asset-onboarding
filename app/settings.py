"""Configuration: secrets and deployment values from the environment, behaviour from YAML.

- ``Settings``: environment / ``.env`` (pydantic-settings). Everything secret lives here.
- ``AppConfig``: ``config/app.yaml`` (recipients, accessories, folders, intervals).
- ``Texts``: ``config/texts.yaml`` (confirmation texts, policy version).
"""

from __future__ import annotations

import re
import secrets
from pathlib import Path
from typing import Any, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ProtocolTypeName = Literal["ONBOARDING", "ADD", "SWAP", "OFFBOARDING"]
PIN_HASH_PATTERN = re.compile(r"scrypt:[0-9a-f]{32}:[0-9a-f]{64}")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        hide_input_in_errors=True,
        env_ignore_empty=True,  # "NAME=" in .env means "not set"
    )

    env: Literal["dev", "prod"] = "prod"
    app_base_url: str = "http://localhost:8000"
    session_secret: SecretStr | None = None
    data_dir: Path = Path("data")
    config_dir: Path = Path("config")
    scheduler_enabled: bool = True
    log_level: str = "INFO"

    # Login (Entra ID, OIDC authorization code + PKCE)
    auth_dev_user: str | None = None  # dev bypass, only honoured when ENV=dev
    oidc_tenant_id: str | None = None
    oidc_client_id: str | None = None
    oidc_client_secret: SecretStr | None = None
    auth_allowed_group_id: str | None = None  # object id of GG_IT_Geraeteuebergabe
    it_pin_hash: SecretStr | None = None  # see `python -m app.auth.pin`

    # AssetIT (read-only)
    assetit_base_url: str = "https://eu.asset-it.atlas.devsamurai.com"
    assetit_client_id: str | None = None
    assetit_client_secret: SecretStr | None = None

    # Persons: mapping table (default) or Jira lookup (SPEC §13.2, open)
    person_resolver: Literal["mapping", "jira"] = "mapping"
    jira_base_url: str | None = None
    jira_user_email: str | None = None
    jira_api_token: SecretStr | None = None

    # Microsoft Graph (app-only): Sites.Selected + Mail.Send
    graph_tenant_id: str | None = None
    graph_client_id: str | None = None
    graph_client_secret: SecretStr | None = None
    graph_client_cert_path: Path | None = None
    graph_client_cert_thumbprint: str | None = None
    sharepoint_site_id: str | None = None
    sharepoint_drive_id: str | None = None
    sharepoint_dry_run: bool = False  # dev only: skip the upload, pretend success

    # Mail (SPEC §13.4, open: graph or smtp). "console" is a dev-only fake.
    mail_transport: Literal["graph", "smtp", "console"] | None = None
    mail_sender: str | None = None
    smtp_host: str | None = None
    smtp_port: int = 25
    smtp_starttls: bool | None = None  # no default in production: decide per relay
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        problems: list[str] = []

        def need(*names: str) -> None:
            problems.extend(
                f"{name.upper()} is required" for name in names if not getattr(self, name)
            )

        if self.env == "dev":
            if self.session_secret is None:
                self.session_secret = SecretStr(secrets.token_urlsafe(48))
            if self.mail_transport is None:
                self.mail_transport = "console"
            graph_ready = all(
                (
                    self.graph_tenant_id,
                    self.graph_client_id,
                    self.sharepoint_site_id,
                    self.sharepoint_drive_id,
                )
            )
            if not graph_ready:
                self.sharepoint_dry_run = True  # dev runs without SharePoint out of the box
        else:
            if self.auth_dev_user:
                problems.append("AUTH_DEV_USER is only allowed with ENV=dev")
            if self.mail_transport == "console":
                problems.append("MAIL_TRANSPORT=console is only allowed with ENV=dev")
            if self.sharepoint_dry_run:
                problems.append("SHAREPOINT_DRY_RUN is only allowed with ENV=dev")
            need(
                "session_secret",
                "oidc_tenant_id",
                "oidc_client_id",
                "oidc_client_secret",
                "auth_allowed_group_id",
                "it_pin_hash",
                "assetit_client_id",
                "assetit_client_secret",
                "mail_transport",
                "mail_sender",
            )
            if not self.app_base_url.startswith("https://"):
                problems.append("APP_BASE_URL must use https:// outside dev")
            if not self.assetit_base_url.startswith("https://"):
                problems.append("ASSETIT_BASE_URL must use https:// outside dev")
            if self.jira_base_url and not self.jira_base_url.startswith("https://"):
                problems.append("JIRA_BASE_URL must use https:// outside dev")

        if self.it_pin_hash and not PIN_HASH_PATTERN.fullmatch(self.it_pin_hash.get_secret_value()):
            problems.append("IT_PIN_HASH is not a hash created by `python -m app.auth.pin`")
        if self.smtp_username and not self.smtp_starttls:
            problems.append(
                "SMTP_STARTTLS must be true when SMTP_USERNAME is set (no login in clear)"
            )

        if self.session_secret and len(self.session_secret.get_secret_value()) < 32:
            problems.append("SESSION_SECRET must be at least 32 characters")

        if self.env == "prod":  # SharePoint always needs Graph; mail only with transport "graph"
            need("graph_tenant_id", "graph_client_id", "sharepoint_site_id", "sharepoint_drive_id")
            has_cert = self.graph_client_cert_path and self.graph_client_cert_thumbprint
            if not (self.graph_client_secret or has_cert):
                problems.append(
                    "GRAPH_CLIENT_SECRET or GRAPH_CLIENT_CERT_PATH + "
                    "GRAPH_CLIENT_CERT_THUMBPRINT is required"
                )
        if self.mail_transport == "smtp":
            need("smtp_host")
            if self.env == "prod" and self.smtp_starttls is None:
                problems.append(
                    "SMTP_STARTTLS must be set: true, or false for a relay without TLS "
                    "(the signed PDF then travels unencrypted inside the network)"
                )
        if self.person_resolver == "jira":
            need("jira_base_url", "jira_user_email", "jira_api_token")

        if problems:
            raise ValueError("; ".join(problems))
        return self

    @property
    def graph_configured(self) -> bool:
        """Tenant, client and a credential are all there (always true with ENV=prod)."""
        has_cert = self.graph_client_cert_path and self.graph_client_cert_thumbprint
        return bool(
            self.graph_tenant_id and self.graph_client_id and (self.graph_client_secret or has_cert)
        )

    @property
    def is_dev(self) -> bool:
        return self.env == "dev"

    @property
    def database_url(self) -> str:
        return f"sqlite:///{self.data_dir / 'uebergabe.db'}"

    @property
    def pdf_dir(self) -> Path:
        return self.data_dir / "pdf"

    def secret(self, name: str) -> str:
        value = getattr(self, name)
        if value is None:
            raise RuntimeError(f"{name.upper()} is not configured")
        return value.get_secret_value() if isinstance(value, SecretStr) else str(value)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SyncConfig(_Model):
    incremental_enabled: bool = False  # SPEC §13.10: verify sort=-updatedAt first
    full_interval_minutes: int = Field(default=10, ge=1)
    incremental_interval_minutes: int = Field(default=2, ge=1)
    page_size: Literal[10, 20, 50, 100] = 100
    lookup_max_age_hours: int = Field(default=24, ge=1)
    request_interval_seconds: float = Field(default=4.0, ge=4.0)  # AssetIT limit: 1 per 4 s


class OutboxConfig(_Model):
    retry_interval_minutes: int = Field(default=5, ge=1)
    max_backoff_minutes: int = Field(default=60, ge=1)
    give_up_after_hours: int = Field(default=24, ge=1)


class CleanupConfig(_Model):
    local_pdf_retention_days: int = Field(default=30, ge=0)
    draft_max_age_hours: int = Field(default=24, ge=1)


class SignatureConfig(_Model):
    min_points: int = Field(default=30, ge=1)
    min_ink_pixels: int = Field(default=300, ge=1)


class SessionConfig(_Model):
    idle_timeout_minutes: int = Field(default=15, ge=1)
    max_lifetime_hours: int = Field(default=10, ge=1)


class SharePointConfig(_Model):
    base_folder: str = "Geraeteuebergabe"


class PersonsConfig(_Model):
    # Entra ID reconciliation for mapped UPNs (SPEC §6.2 B). Needs a Graph application
    # permission beyond Sites.Selected / Mail.Send:
    #   basic -> User.ReadBasic.All (name, mail)   full -> User.Read.All (plus department)
    entra_enrichment: Literal["off", "basic", "full"] = "off"


class BrandingConfig(_Model):
    logo_path: str | None = None  # relative to the config directory, PNG or SVG


class AppConfig(_Model):
    organization: str = "Mohrenbrauerei"
    signing_location: str = "Götzis"
    timezone: str = "Europe/Vienna"
    branding: BrandingConfig = BrandingConfig()
    mail_recipients: dict[ProtocolTypeName, list[str]] = Field(default_factory=dict)
    send_copy_to_employee: bool = False  # SPEC §13.6, open
    alert_recipients: list[str] = Field(default_factory=list)
    checkin_reminder_enabled: bool = True  # SPEC §13.3, open
    accessories: list[str] = Field(default_factory=list)
    persons: PersonsConfig = PersonsConfig()
    sharepoint: SharePointConfig = SharePointConfig()
    sync: SyncConfig = SyncConfig()
    outbox: OutboxConfig = OutboxConfig()
    cleanup: CleanupConfig = CleanupConfig()
    signature: SignatureConfig = SignatureConfig()
    session: SessionConfig = SessionConfig()

    def placeholder_recipients(self) -> list[str]:
        """Addresses that still carry the shipped ``.invalid`` placeholder domain."""
        everyone = [a for group in self.mail_recipients.values() for a in group]
        everyone += self.alert_recipients
        return sorted({a for a in everyone if a.strip().lower().endswith(".invalid")})


class ConfirmationTexts(_Model):
    ISSUE: str  # ONBOARDING / ADD, may contain {v}
    SWAP: str
    RETURN: str  # OFFBOARDING


class Texts(_Model):
    policy_version: str
    hr_approved: bool = False  # SPEC §13.7, open
    confirmation: ConfirmationTexts

    def confirmation_for(self, protocol_type: str, policy_version: str | None = None) -> str:
        """Confirmation text; ``policy_version`` is the one stored with the protocol."""
        key = {"ONBOARDING": "ISSUE", "ADD": "ISSUE", "SWAP": "SWAP", "OFFBOARDING": "RETURN"}[
            protocol_type
        ]
        text: str = getattr(self.confirmation, key)
        return text.replace("{v}", policy_version or self.policy_version)


def _read_yaml(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a mapping")
    return data


def load_app_config(config_dir: Path) -> AppConfig:
    return AppConfig.model_validate(_read_yaml(config_dir / "app.yaml"))


def load_texts(config_dir: Path) -> Texts:
    return Texts.model_validate(_read_yaml(config_dir / "texts.yaml"))


def production_problems(settings: Settings, config: AppConfig) -> list[str]:
    """Checks that need both sources; the app refuses to start in prod if any are returned."""
    if settings.is_dev:
        return []
    problems = []
    placeholders = config.placeholder_recipients()
    if placeholders:
        problems.append(
            "config/app.yaml still contains placeholder recipients: " + ", ".join(placeholders)
        )
    missing = [
        t for t in ("ONBOARDING", "ADD", "SWAP", "OFFBOARDING") if not config.mail_recipients.get(t)
    ]
    if missing:
        problems.append("config/app.yaml has no mail_recipients for: " + ", ".join(missing))
    if not config.alert_recipients:
        problems.append("config/app.yaml has no alert_recipients")
    return problems
