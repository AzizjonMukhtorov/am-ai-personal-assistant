"""Review fix: empty or weak secrets are rejected at startup, not silently accepted."""

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.web import create_app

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

REQUIRED_SECRETS = [
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_WEBHOOK_SECRET",
    "GROQ_API_KEY",
    "GEMINI_API_KEY",
    "POSTGRES_PASSWORD",
    "DATABASE_URL",
]

# What `openssl rand -hex 32` produces (the command .env.example suggests).
# pragma: allowlist nextline secret
HEX_SECRET = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in [*REQUIRED, "NOTION_TOKEN", "NOTION_PARENT_PAGE_ID"]:
        monkeypatch.delenv(name, raising=False)
    for name, value in REQUIRED.items():
        monkeypatch.setenv(name, value)


def load() -> Settings:
    return Settings(_env_file=None)  # type: ignore[call-arg]


@pytest.mark.parametrize("name", REQUIRED_SECRETS)
def test_empty_required_secret_is_rejected(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv(name, "")
    with pytest.raises(ValidationError) as exc_info:
        load()
    assert name.lower() in str(exc_info.value).lower()


@pytest.mark.parametrize(
    "secret",
    [
        "short",  # too short to resist guessing
        "spaces are not allowed here!",  # Telegram allows only A-Z, a-z, 0-9, _ and -
        "x" * 257,  # Telegram limit is 256
    ],
)
def test_invalid_webhook_secret_is_rejected(monkeypatch: pytest.MonkeyPatch, secret: str) -> None:
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", secret)
    with pytest.raises(ValidationError) as exc_info:
        load()
    assert "telegram_webhook_secret" in str(exc_info.value).lower()
    assert secret not in str(exc_info.value)  # the rejected value is not echoed


def test_generated_webhook_secret_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", HEX_SECRET)
    assert load().telegram_webhook_secret.get_secret_value() == HEX_SECRET


def test_empty_optional_notion_token_means_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    # .env.example ships `NOTION_TOKEN=` empty.
    monkeypatch.setenv("NOTION_TOKEN", "")
    monkeypatch.setenv("NOTION_PARENT_PAGE_ID", "0123456789abcdef0123456789abcdef")
    settings = load()
    assert settings.notion_token is None
    assert settings.notion_enabled is False


async def _accept(update: dict[str, object]) -> None:
    pass


async def _healthy() -> bool:
    return True


def test_create_app_refuses_empty_webhook_secret() -> None:
    with pytest.raises(ValueError):
        create_app(webhook_secret="", handle_update=_accept, check_database=_healthy)
