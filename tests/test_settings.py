from pathlib import Path

import pytest
from pydantic import ValidationError

from app.settings import Settings

PROD = {
    "env": "prod",
    "session_secret": "s" * 48,
    "app_base_url": "https://uebergabe.example.test",
    "oidc_tenant_id": "tenant",
    "oidc_client_id": "client",
    "oidc_client_secret": "secret",
    "auth_allowed_group_id": "group-id",
    "it_pin_hash": "scrypt:" + "0" * 32 + ":" + "0" * 64,
    "assetit_client_id": "cid",
    "assetit_client_secret": "csecret",
    "graph_tenant_id": "tenant",
    "graph_client_id": "gclient",
    "graph_client_secret": "gsecret",
    "sharepoint_site_id": "site",
    "sharepoint_drive_id": "drive",
    "mail_transport": "graph",
    "mail_sender": "it-uebergabe@example.test",
}


def make(**overrides: object) -> Settings:
    return Settings(_env_file=None, **{**PROD, **overrides})  # type: ignore[arg-type]


def test_complete_prod_settings_are_accepted() -> None:
    assert make().env == "prod"


def test_dev_bypass_is_rejected_outside_dev() -> None:
    with pytest.raises(ValidationError, match="AUTH_DEV_USER"):
        make(auth_dev_user="dev@example.test")


def test_dev_bypass_is_allowed_in_dev() -> None:
    settings = Settings(_env_file=None, env="dev", auth_dev_user="dev@example.test")  # type: ignore[call-arg]
    assert settings.auth_dev_user == "dev@example.test"


def test_dev_defaults_to_console_mail_and_generates_a_session_secret() -> None:
    settings = Settings(_env_file=None, env="dev")  # type: ignore[call-arg]
    assert settings.mail_transport == "console"
    assert len(settings.session_secret.get_secret_value()) >= 32


@pytest.mark.parametrize(
    "missing",
    [
        "session_secret",
        "oidc_client_secret",
        "auth_allowed_group_id",
        "it_pin_hash",
        "assetit_client_secret",
        "sharepoint_site_id",
        "mail_transport",
        "mail_sender",
    ],
)
def test_prod_refuses_to_start_without_required_setting(missing: str) -> None:
    with pytest.raises(ValidationError, match=missing.upper()):
        make(**{missing: None})


def test_prod_rejects_short_session_secret() -> None:
    with pytest.raises(ValidationError, match="SESSION_SECRET"):
        make(session_secret="short")


@pytest.mark.parametrize("field", ["mail_transport", "sharepoint_dry_run"])
def test_dev_only_fakes_are_rejected_in_prod(field: str) -> None:
    value: object = "console" if field == "mail_transport" else True
    with pytest.raises(ValidationError, match=field.upper()):
        make(**{field: value})


def test_smtp_transport_requires_a_host() -> None:
    with pytest.raises(ValidationError, match="SMTP_HOST"):
        make(mail_transport="smtp")


def test_graph_needs_secret_or_certificate() -> None:
    with pytest.raises(ValidationError, match="GRAPH_CLIENT_SECRET"):
        make(graph_client_secret=None)
    assert make(
        graph_client_secret=None,
        graph_client_cert_path="/run/secrets/graph.pem",
        graph_client_cert_thumbprint="AB12",
    )


def test_jira_resolver_requires_jira_credentials() -> None:
    with pytest.raises(ValidationError, match="JIRA_API_TOKEN"):
        make(
            person_resolver="jira", jira_base_url="https://x.atlassian.net", jira_user_email="a@b.c"
        )


def test_validation_errors_never_echo_secret_values() -> None:
    with pytest.raises(ValidationError) as excinfo:
        make(session_secret="tooshort-secret-value")
    assert "tooshort-secret-value" not in str(excinfo.value)


@pytest.mark.parametrize("value", ["scrypt", "scrypt:00:00", "0000", "scrypt$00$00"])
def test_malformed_pin_hash_is_rejected_at_start(value: str) -> None:
    with pytest.raises(ValidationError, match="IT_PIN_HASH"):
        make(it_pin_hash=value)


@pytest.mark.parametrize(
    ("overrides", "name"),
    [
        ({"assetit_base_url": "http://assetit.example.test"}, "ASSETIT_BASE_URL"),
        (
            {
                "person_resolver": "jira",
                "jira_base_url": "http://jira.example.test",
                "jira_user_email": "svc@example.test",
                "jira_api_token": "t",
            },
            "JIRA_BASE_URL",
        ),
        (
            {
                "mail_transport": "smtp",
                "smtp_host": "relay",
                "smtp_username": "u",
                "smtp_password": "p",
            },
            "SMTP_STARTTLS",
        ),
    ],
)
def test_secrets_are_never_sent_over_plain_connections(
    overrides: dict[str, object], name: str
) -> None:
    with pytest.raises(ValidationError, match=name):
        make(**overrides)


def test_smtp_login_with_starttls_is_accepted() -> None:
    assert make(
        mail_transport="smtp",
        smtp_host="relay",
        smtp_username="u",
        smtp_password="p",
        smtp_starttls=True,
    )


def test_copied_env_example_starts_in_dev_and_names_what_is_missing_in_prod(tmp_path: Path) -> None:
    example = Path(".env.example").read_text(encoding="utf-8")
    dev = tmp_path / "dev.env"
    dev.write_text(example.replace("ENV=prod", "ENV=dev"), encoding="utf-8")
    prod = tmp_path / "prod.env"
    prod.write_text(example, encoding="utf-8")

    assert Settings(_env_file=dev).mail_transport == "console"  # type: ignore[call-arg]
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=prod)  # type: ignore[call-arg]
    message = str(excinfo.value)
    assert "SESSION_SECRET is required" in message
    assert "MAIL_TRANSPORT is required" in message
    assert "valid boolean" not in message  # blanks are "not set", not type errors


def test_smtp_in_production_needs_an_explicit_decision_about_starttls() -> None:
    with pytest.raises(ValidationError, match="SMTP_STARTTLS"):
        make(mail_transport="smtp", smtp_host="relay")
    assert make(mail_transport="smtp", smtp_host="relay", smtp_starttls=False)
    assert make(mail_transport="smtp", smtp_host="relay", smtp_starttls=True)


def test_entra_reconciliation_is_off_unless_configured() -> None:
    from app.settings import AppConfig, load_app_config

    assert AppConfig().persons.entra_enrichment == "off"
    assert load_app_config(Path("config")).persons.entra_enrichment == "full"
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"persons": {"entra_enrichment": "everything"}})
