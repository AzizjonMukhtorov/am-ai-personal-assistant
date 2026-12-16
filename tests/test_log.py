"""F-05: structured JSON logs that never contain secrets."""

import io
import json
import logging
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest

from app.config import Settings
from app.log import configure_logging, secrets_from_settings

BOT_TOKEN = "123456:AAH-test-bot-token-value"
GROQ_KEY = "gsk_test_groq_key_value_0123456789"
DB_PASSWORD = "test-postgres-password"
DB_URL = f"postgresql+asyncpg://assistant:{DB_PASSWORD}@db:5432/assistant"


@pytest.fixture(autouse=True)
def restore_root_logger() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


def setup(level: str = "INFO", secrets: list[str] | None = None) -> io.StringIO:
    stream = io.StringIO()
    configure_logging(level=level, secrets=secrets or [], stream=stream)
    return stream


def records(stream: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


def test_record_is_json_with_context_fields() -> None:
    stream = setup()
    logging.getLogger("app.test").info(
        "task created", extra={"user_id": 7, "action": "create_task", "duration_ms": 12}
    )
    [record] = records(stream)
    assert record["message"] == "task created"
    assert record["level"] == "INFO"
    assert record["logger"] == "app.test"
    assert record["user_id"] == 7
    assert record["action"] == "create_task"
    assert record["duration_ms"] == 12
    timestamp = datetime.fromisoformat(record["timestamp"])
    assert timestamp.utcoffset() == timedelta(0)


def test_record_without_context_is_still_json() -> None:
    stream = setup()
    logging.getLogger("app.test").warning("plain message")
    [record] = records(stream)
    assert record["message"] == "plain message"
    assert record["level"] == "WARNING"


def test_level_is_respected() -> None:
    stream = setup(level="WARNING")
    logger = logging.getLogger("app.test")
    logger.info("hidden")
    logger.warning("shown")
    assert [record["message"] for record in records(stream)] == ["shown"]


def test_secrets_are_redacted_everywhere() -> None:
    stream = setup(secrets=[BOT_TOKEN, GROQ_KEY, DB_PASSWORD, DB_URL])
    logger = logging.getLogger("app.test")

    logger.info(f"calling with {BOT_TOKEN}")
    logger.info("key %s", GROQ_KEY)
    logger.info("connecting", extra={"action": f"connect {DB_URL}"})
    try:
        raise RuntimeError(f"Groq rejected key {GROQ_KEY}")
    except RuntimeError:
        logger.exception("request failed")

    output = stream.getvalue()
    for secret in (BOT_TOKEN, GROQ_KEY, DB_PASSWORD, DB_URL):
        assert secret not in output
    assert len(records(stream)) == 4
    assert "***" in output


def test_empty_secret_does_not_break_logging() -> None:
    stream = setup(secrets=["", BOT_TOKEN])
    logging.getLogger("app.test").info("hello")
    [record] = records(stream)
    assert record["message"] == "hello"


def test_secrets_from_settings_returns_every_secret() -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        telegram_bot_token=BOT_TOKEN,
        telegram_webhook_secret="test-webhook-secret-value",
        owner_telegram_id=1,
        groq_api_key=GROQ_KEY,
        gemini_api_key="test_gemini_key_value",
        notion_token="secret_test_notion_token",
        postgres_user="assistant",
        postgres_password=DB_PASSWORD,
        postgres_db="assistant",
        database_url=DB_URL,
    )
    secrets = set(secrets_from_settings(settings))
    assert {
        BOT_TOKEN,
        "test-webhook-secret-value",
        GROQ_KEY,
        "test_gemini_key_value",
        "secret_test_notion_token",
        DB_PASSWORD,
        DB_URL,
    } <= secrets
    assert "assistant" not in secrets  # plain settings are not secrets
