"""Settings come from environment variables alone when there is no .env (as on Render)."""

import pytest

from app.config import ALL_KEYS, ConfigError, Settings, frontend_origins, get_settings

REQUIRED = ("GITHUB_READ_TOKEN", "GITHUB_WRITE_TOKEN", "DEMO_REPO", "DATABASE_URL")


@pytest.fixture
def clean_env(monkeypatch, no_env_file):
    for key in ALL_KEYS:
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


def test_settings_load_from_environment_without_env_file(clean_env):
    clean_env.setenv("GITHUB_READ_TOKEN", "read-token")
    clean_env.setenv("GITHUB_WRITE_TOKEN", "write-token")
    clean_env.setenv("DEMO_REPO", "owner/demo")
    clean_env.setenv("DATABASE_URL", "postgresql://u:p@host/db?sslmode=require")
    clean_env.setenv("FRONTEND_ORIGIN", "http://localhost:3000,https://ci-investigator.vercel.app")

    settings = get_settings(*REQUIRED)

    assert settings.github_read_token.get_secret_value() == "read-token"
    assert settings.github_write_token.get_secret_value() == "write-token"
    assert settings.demo_repo == "owner/demo"
    assert settings.database_url.get_secret_value().startswith("postgresql://")
    assert settings.openai_api_key is None  # optional keys may be absent
    assert frontend_origins(settings) == ["http://localhost:3000", "https://ci-investigator.vercel.app"]


def test_missing_required_setting_names_the_key_without_env_file(clean_env):
    clean_env.setenv("GITHUB_READ_TOKEN", "read-token")
    with pytest.raises(ConfigError) as info:
        get_settings(*REQUIRED)
    message = str(info.value)
    assert "GITHUB_WRITE_TOKEN" in message and "DATABASE_URL" in message
    assert "read-token" not in message


@pytest.mark.parametrize("raw, expected", [
    (None, ["http://localhost:3000"]),
    ("https://app.vercel.app", ["https://app.vercel.app"]),
    (" http://localhost:3000 , https://app.vercel.app/ ,, ", ["http://localhost:3000", "https://app.vercel.app"]),
])
def test_frontend_origins_parses_a_comma_separated_list(raw, expected):
    assert frontend_origins(Settings(frontend_origin=raw)) == expected
