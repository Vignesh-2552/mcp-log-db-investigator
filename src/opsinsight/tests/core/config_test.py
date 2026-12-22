import pytest

from opsinsight.core.config import Settings


def test_server_binds_to_loopback_by_default(monkeypatch):
    monkeypatch.delenv("SERVER_HOST", raising=False)

    assert Settings(_env_file=None).server_host == "127.0.0.1"


def test_platform_port_env_var_used_when_server_port_unset(monkeypatch):
    monkeypatch.delenv("SERVER_PORT", raising=False)
    monkeypatch.setenv("PORT", "10000")

    assert Settings(_env_file=None).server_port == 10000


def test_explicit_server_port_wins_over_platform_port(monkeypatch):
    monkeypatch.setenv("SERVER_PORT", "9000")
    monkeypatch.setenv("PORT", "10000")

    assert Settings(_env_file=None).server_port == 9000


def test_invalid_platform_port_falls_back_to_server_port(monkeypatch):
    monkeypatch.delenv("SERVER_PORT", raising=False)
    monkeypatch.setenv("PORT", "not-a-number")

    assert Settings(_env_file=None).server_port == 8001


def test_lowercase_server_port_env_var_still_wins_over_platform_port(monkeypatch):
    """SettingsConfigDict(case_sensitive=False) means an operator can set
    server_port (lowercase) and have pydantic-settings bind it — the $PORT
    fallback must recognize that as "explicitly set" too, not just the
    all-caps spelling."""
    monkeypatch.delenv("SERVER_PORT", raising=False)
    monkeypatch.setenv("server_port", "9000")
    monkeypatch.setenv("PORT", "10000")

    assert Settings(_env_file=None).server_port == 9000


def test_server_port_from_env_file_wins_over_platform_port(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("SERVER_PORT=9000\n", encoding="utf-8")
    monkeypatch.delenv("SERVER_PORT", raising=False)
    monkeypatch.setenv("PORT", "10000")

    assert Settings(_env_file=env_file).server_port == 9000


def test_dd_site_is_normalized_and_never_blocks_startup():
    assert Settings(_env_file=None, dd_site=" US5.datadoghq.com ").dd_api_url == "https://api.us5.datadoghq.com"
    assert Settings(_env_file=None, dd_site="").dd_site == "datadoghq.com"
    # Also the Datadog Agent's variable, so a host may already export anything.
    assert Settings(_env_file=None, dd_site="https://app.datadoghq.com").dd_configured is False


def test_dd_default_window_must_fit_the_max():
    with pytest.raises(ValueError, match="DD_DEFAULT_WINDOW_HOURS"):
        Settings(_env_file=None, dd_default_window_hours=48, dd_max_window_hours=24)
