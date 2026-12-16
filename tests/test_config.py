"""F-02: settings are read from the environment, secrets stay hidden."""

from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from app.config import Settings

REQUIRED = {
    "TELEGRAM_BOT_TOKEN": "123456:test-bot-token",
    "TELEGRAM_WEBHOOK_SECRET": "test-webhook-secret-value",
    "OWNER_TELEGRAM_ID": "424242",
    "GROQ_API_KEY": "gsk_test_groq_key",
    "GEMINI_API_KEY": "test_gemini_key",
    "POSTGRES_USER": "assistant",
    "POSTGRES_PASSWORD": "test-postgres-password",
    "POSTGRES_DB": "assistant",
    "DATABASE_URL": "postgresql+asyncpg://assistant:test-postgres-password@db:5432/assistant",
}

OPTIONAL = [
    "TELEGRAM_WEBHOOK_URL",
    "LLM_MODEL",
    "FALLBACK_MODEL",
    "STT_MODEL",
    "NOTION_TOKEN",
    "NOTION_PARENT_PAGE_ID",
    "DEFAULT_TIMEZONE",
    "LOG_LEVEL",
]

SECRETS = [
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_WEBHOOK_SECRET",
    "GROQ_API_KEY",
    "GEMINI_API_KEY",
    "POSTGRES_PASSWORD",
    "DATABASE_URL",
    "NOTION_TOKEN",
]

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in [*REQUIRED, *OPTIONAL]:
        monkeypatch.delenv(name, raising=False)
    for name, value in REQUIRED.items():
        monkeypatch.setenv(name, value)


def load() -> Settings:
    return Settings(_env_file=None)  # type: ignore[call-arg]


def test_loads_with_required_vars() -> None:
    settings = load()
    assert settings.owner_telegram_id == 424242
    assert settings.telegram_bot_token.get_secret_value() == REQUIRED["TELEGRAM_BOT_TOKEN"]


@pytest.mark.parametrize("name", list(REQUIRED))
def test_missing_required_var_names_it(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.delenv(name)
    with pytest.raises(ValidationError) as exc_info:
        load()
    assert name.lower() in str(exc_info.value).lower()


def test_defaults() -> None:
    settings = load()
    assert settings.default_timezone == "Asia/Dushanbe"
    assert settings.stt_model == "whisper-large-v3"
    assert settings.log_level == "INFO"


@pytest.mark.parametrize("name", SECRETS)
def test_secrets_are_secretstr(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv("NOTION_TOKEN", "secret_test_notion_token")
    settings = load()
    value = getattr(settings, name.lower())
    assert isinstance(value, SecretStr)


def test_secrets_hidden_in_repr_and_str(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOTION_TOKEN", "secret_test_notion_token")
    settings = load()
    rendered = repr(settings) + str(settings)
    for name in SECRETS:
        secret = getattr(settings, name.lower()).get_secret_value()
        assert secret not in rendered, f"{name} leaked"


def test_notion_disabled_without_token() -> None:
    settings = load()
    assert settings.notion_token is None
    assert settings.notion_enabled is False


def test_notion_enabled_with_token_and_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOTION_TOKEN", "secret_test_notion_token")
    monkeypatch.setenv("NOTION_PARENT_PAGE_ID", "0123456789abcdef0123456789abcdef")
    assert load().notion_enabled is True


def test_reads_env_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("OWNER_TELEGRAM_ID")
    env_file = tmp_path / ".env"
    env_file.write_text("OWNER_TELEGRAM_ID=777\n", encoding="utf-8")
    settings = Settings(_env_file=env_file)  # type: ignore[call-arg]
    assert settings.owner_telegram_id == 777


def test_env_example_lists_every_setting() -> None:
    lines = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    keys = {
        line.split("=", 1)[0].strip()
        for line in lines
        if "=" in line and not line.lstrip().startswith("#")
    }
    fields = {name.upper() for name in Settings.model_fields}
    assert keys == fields
    assert set(REQUIRED) | set(OPTIONAL) <= fields
