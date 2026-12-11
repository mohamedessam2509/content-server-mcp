"""Configuration parsing, validation and redaction."""

from __future__ import annotations

import pytest

from content_server_mcp.config import Settings, normalize_base_url
from content_server_mcp.errors import ConfigError

BASE = {
    "CSM_BASE_URL": "https://cs.example.com/otcs/cs.exe",
    "CSM_USERNAME": "svc",
    "CSM_PASSWORD": "secret",
}


def test_defaults_are_conservative() -> None:
    settings = Settings.from_env(BASE)
    assert settings.auth_mode == "ticket"
    assert settings.permission_mode == "passthrough"
    assert settings.verify_tls is True
    assert settings.sync_roots == (2000,)
    assert settings.sync_strategy == "search"
    assert settings.ticket_header == "OTCSTicket"


def test_base_url_trailing_slash_is_stripped() -> None:
    settings = Settings.from_env({**BASE, "CSM_BASE_URL": "https://cs.example.com/otcs/cs.exe/"})
    assert settings.base_url == "https://cs.example.com/otcs/cs.exe"


def test_base_url_must_not_include_api_suffix() -> None:
    with pytest.raises(ConfigError) as excinfo:
        normalize_base_url("https://cs.example.com/otcs/cs.exe/api")
    assert "/api" in str(excinfo.value)


def test_base_url_must_be_http_or_https() -> None:
    with pytest.raises(ConfigError):
        normalize_base_url("cs.example.com/otcs/cs.exe")


def test_missing_base_url_names_the_variable() -> None:
    with pytest.raises(ConfigError) as excinfo:
        Settings.from_env({"CSM_USERNAME": "svc"})
    assert "CSM_BASE_URL" in str(excinfo.value)


def test_ticket_auth_requires_credentials() -> None:
    with pytest.raises(ConfigError) as excinfo:
        Settings.from_env({"CSM_BASE_URL": BASE["CSM_BASE_URL"]})
    assert "CSM_USERNAME" in str(excinfo.value)


def test_bearer_accepts_client_credentials_without_token() -> None:
    settings = Settings.from_env(
        {
            "CSM_BASE_URL": BASE["CSM_BASE_URL"],
            "CSM_AUTH_MODE": "bearer",
            "CSM_OTDS_URL": "https://otds.example.com",
            "CSM_OTDS_CLIENT_ID": "id",
            "CSM_OTDS_CLIENT_SECRET": "secret",
        }
    )
    assert settings.auth_mode == "bearer"


def test_bearer_without_any_credential_fails() -> None:
    with pytest.raises(ConfigError) as excinfo:
        Settings.from_env({"CSM_BASE_URL": BASE["CSM_BASE_URL"], "CSM_AUTH_MODE": "bearer"})
    assert "CSM_BEARER_TOKEN" in str(excinfo.value)


def test_mirror_mode_requires_identity() -> None:
    with pytest.raises(ConfigError) as excinfo:
        Settings.from_env({**BASE, "CSM_PERMISSION_MODE": "mirror"})
    assert "CSM_IDENTITY_USER" in str(excinfo.value)


def test_mirror_mode_with_identity_is_accepted() -> None:
    settings = Settings.from_env(
        {**BASE, "CSM_PERMISSION_MODE": "mirror", "CSM_IDENTITY_USER": "alice"}
    )
    assert settings.identity.user == "alice"


def test_lag_thresholds_must_be_ordered() -> None:
    with pytest.raises(ConfigError):
        Settings.from_env(
            {
                **BASE,
                "CSM_SYNC_LAG_WARN_SECONDS": "7200",
                "CSM_SYNC_LAG_FAIL_SECONDS": "3600",
            }
        )


def test_boolean_parsing_is_strict() -> None:
    with pytest.raises(ConfigError):
        Settings.from_env({**BASE, "CSM_VERIFY_TLS": "maybe"})
    settings = Settings.from_env({**BASE, "CSM_VERIFY_TLS": "false"})
    assert settings.verify_tls is False


def test_sync_roots_are_parsed_as_ints() -> None:
    settings = Settings.from_env({**BASE, "CSM_SYNC_ROOTS": "2000, 2001 ,2002"})
    assert settings.sync_roots == (2000, 2001, 2002)


def test_sync_roots_reject_junk() -> None:
    with pytest.raises(ConfigError):
        Settings.from_env({**BASE, "CSM_SYNC_ROOTS": "2000,enterprise"})


def test_redacted_hides_secrets() -> None:
    settings = Settings.from_env(
        {**BASE, "CSM_PASSWORD": "hunter2", "CSM_BEARER_TOKEN": "tok_live_123"}
    )
    payload = settings.redacted()
    assert payload["password"] == "<set>"
    assert payload["bearer_token"] == "<set>"
    assert "hunter2" not in repr(payload)
    assert "tok_live_123" not in repr(payload)


def test_unknown_strategy_is_rejected() -> None:
    with pytest.raises(ConfigError):
        Settings.from_env({**BASE, "CSM_SYNC_STRATEGY": "audit"})


def test_with_overrides_returns_a_copy() -> None:
    settings = Settings.from_env(BASE)
    other = settings.with_overrides(db_path="/tmp/other.db")
    assert settings.db_path != other.db_path
    assert other.base_url == settings.base_url


def test_load_settings_reads_a_toml_file(tmp_path: object) -> None:
    from pathlib import Path

    from content_server_mcp.config import load_settings

    path = Path(str(tmp_path)) / "connector.toml"
    path.write_text(
        'BASE_URL = "https://cs.example.com/otcs/cs.exe"\n'
        'USERNAME = "svc"\n'
        'PASSWORD = "from-file"\n'
        "SYNC_ROOTS = [2000, 2001]\n"
        "VERIFY_TLS = false\n"
    )
    settings = load_settings(env={}, config_file=str(path))
    assert settings.sync_roots == (2000, 2001)
    assert settings.verify_tls is False
    assert settings.password == "from-file"


def test_environment_wins_over_the_file(tmp_path: object) -> None:
    from pathlib import Path

    from content_server_mcp.config import load_settings

    path = Path(str(tmp_path)) / "connector.toml"
    path.write_text(
        'BASE_URL = "https://file.example.com/otcs/cs.exe"\n'
        'USERNAME = "svc"\n'
        'PASSWORD = "from-file"\n'
    )
    settings = load_settings(
        env={
            "CSM_BASE_URL": "https://env.example.com/otcs/cs.exe",
            "CSM_USERNAME": "svc",
            "CSM_PASSWORD": "from-env",
        },
        config_file=str(path),
    )
    assert settings.base_url == "https://env.example.com/otcs/cs.exe"
    assert settings.password == "from-env"


def test_flat_config_reader_handles_comments_and_quotes(tmp_path: object) -> None:
    from pathlib import Path

    from content_server_mcp.config import _read_flat_config

    path = Path(str(tmp_path)) / "flat.toml"
    path.write_text(
        '# a comment\nBASE_URL = "https://cs.example.com/otcs/cs.exe"\n\nSYNC_ROOTS = 2000\n'
    )
    flat = _read_flat_config(path)
    assert flat["CSM_BASE_URL"] == "https://cs.example.com/otcs/cs.exe"
    assert flat["CSM_SYNC_ROOTS"] == "2000"
