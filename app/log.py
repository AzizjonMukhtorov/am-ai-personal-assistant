"""Structured JSON logging that never writes secrets.

Usage:
    logger.info("task created", extra={"user_id": 7, "action": "create_task", "duration_ms": 12})
"""

import json
import logging
import sys
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import IO, Any

from pydantic import SecretStr

from app.config import Settings

CONTEXT_FIELDS = ("user_id", "telegram_id", "action", "duration_ms")
REDACTED = "***"


class JsonFormatter(logging.Formatter):
    """One JSON object per line; every string value has secrets replaced."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        # Longest first, so a URL is replaced whole before the password inside it.
        self._secrets = sorted({s for s in secrets if s}, key=len, reverse=True)

    def redact(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, REDACTED)
        return text

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for field in CONTEXT_FIELDS:
            if hasattr(record, field):
                payload[field] = getattr(record, field)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        clean = {
            key: self.redact(value) if isinstance(value, str) else value
            for key, value in payload.items()
        }
        return json.dumps(clean, ensure_ascii=False, default=lambda value: self.redact(str(value)))


def configure_logging(
    level: str = "INFO", secrets: Iterable[str] = (), stream: IO[str] | None = None
) -> None:
    """Replace root handlers with a single JSON handler."""
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(JsonFormatter(secrets))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())


def secrets_from_settings(settings: Settings) -> list[str]:
    """Every non-empty SecretStr value in the settings."""
    values = (getattr(settings, name) for name in type(settings).model_fields)
    secrets = [
        value.get_secret_value()
        for value in values
        if isinstance(value, SecretStr) and value.get_secret_value()
    ]
    # A key list is masked whole and key by key, since a log line may hold just one.
    return [*secrets, *settings.groq_api_keys, *settings.gemini_api_keys]
