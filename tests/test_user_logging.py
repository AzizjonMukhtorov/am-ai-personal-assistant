"""Every update leaves a log line saying who sent it: owner and strangers alike."""

import io
import json
import logging

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.log import configure_logging
from tests.test_whitelist import (  # noqa: F401 - pytest fixtures
    OWNER_ID,
    STRANGER_ID,
    Harness,
    callback_update,
    message_update,
    migrated,
    session_factory,
)


def update_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "app.bot.middlewares"]


async def test_owner_message_is_logged_with_ids(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    harness = Harness(session_factory)
    await harness.feed(message_update(OWNER_ID))

    [record] = [r for r in update_records(caplog) if r.levelno == logging.INFO]
    assert record.telegram_id == OWNER_ID  # type: ignore[attr-defined]
    assert record.user_id == harness.users[0].id  # type: ignore[attr-defined]
    assert record.action == "message"  # type: ignore[attr-defined]


async def test_owner_callback_is_logged_with_ids(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    harness = Harness(session_factory)
    await harness.feed(callback_update(OWNER_ID))

    [record] = [r for r in update_records(caplog) if r.levelno == logging.INFO]
    assert record.telegram_id == OWNER_ID  # type: ignore[attr-defined]
    assert record.user_id == harness.users[0].id  # type: ignore[attr-defined]
    assert record.action == "callback_query"  # type: ignore[attr-defined]


async def test_stranger_is_logged_with_telegram_id(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    harness = Harness(session_factory)
    await harness.feed(message_update(STRANGER_ID))

    [record] = update_records(caplog)
    assert record.levelno == logging.WARNING
    assert record.action == "access_denied"  # type: ignore[attr-defined]
    assert record.telegram_id == STRANGER_ID  # type: ignore[attr-defined]
    assert not hasattr(record, "user_id")  # strangers never get a database user


async def test_update_log_has_no_message_text(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    harness = Harness(session_factory)
    await harness.feed(message_update(OWNER_ID))
    await harness.feed(message_update(STRANGER_ID, update_id=2))

    for record in update_records(caplog):
        assert "позвонить" not in record.getMessage()


def test_telegram_id_is_written_to_json() -> None:
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    stream = io.StringIO()
    try:
        configure_logging(stream=stream)
        logging.getLogger("app.test").info(
            "update received", extra={"user_id": 1, "telegram_id": OWNER_ID, "action": "message"}
        )
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)

    record = json.loads(stream.getvalue())
    assert record["telegram_id"] == OWNER_ID
    assert record["user_id"] == 1
