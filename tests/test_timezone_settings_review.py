"""Review of F-22: DEFAULT_TIMEZONE is used for new users, settings go through a repository."""

import ast
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from aiogram.types import User as TelegramUser
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot.dispatcher import create_dispatcher
from app.bot.middlewares import UserMiddleware
from app.config import DEFAULT_TIMEZONE, Settings
from app.db.models import UserSettings
from app.db.session import create_engine, create_session_factory
from app.services.clock import FixedClock
from app.services.dates import user_timezone
from app.services.uow import UnitOfWork
from app.services.users import get_or_create_user

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 3, 6, 9, 30, tzinfo=UTC)

ENV = {
    "TELEGRAM_BOT_TOKEN": "123456:test-bot-token",
    "TELEGRAM_WEBHOOK_SECRET": "test-webhook-secret-value",  # pragma: allowlist secret
    "OWNER_TELEGRAM_ID": "424242",
    "GROQ_API_KEY": "gsk_test_groq_key",  # pragma: allowlist secret
    "GEMINI_API_KEY": "test_gemini_key",  # pragma: allowlist secret
    "POSTGRES_USER": "assistant",
    "POSTGRES_PASSWORD": "test-postgres-password",  # pragma: allowlist secret
    "POSTGRES_DB": "assistant",
    "DATABASE_URL": "postgresql+asyncpg://assistant:test@db/assistant",  # pragma: allowlist secret
}


# --- DEFAULT_TIMEZONE in settings ---------------------------------------------------------------


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.delenv("DEFAULT_TIMEZONE", raising=False)
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    return monkeypatch


def load() -> Settings:
    return Settings(_env_file=None)  # type: ignore[call-arg]


def test_default_timezone_from_env(env: pytest.MonkeyPatch) -> None:
    env.setenv("DEFAULT_TIMEZONE", "Europe/Moscow")

    assert load().default_timezone == "Europe/Moscow"


@pytest.mark.parametrize("value", ["Mars/Olympus", "UTC+5", "../../etc/passwd", " "])
def test_unknown_default_timezone_is_rejected(env: pytest.MonkeyPatch, value: str) -> None:
    env.setenv("DEFAULT_TIMEZONE", value)

    with pytest.raises(ValidationError) as error:
        load()
    assert "default_timezone" in str(error.value)


# --- new users get it ---------------------------------------------------------------------------


@pytest.fixture
def migrated(database_url: str) -> Iterator[str]:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(config, "head")
    yield database_url


@pytest.fixture
async def session_factory(migrated: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(migrated)
    try:
        yield create_session_factory(engine)
        async with engine.begin() as connection:
            await connection.execute(text("TRUNCATE users RESTART IDENTITY CASCADE"))
    finally:
        await engine.dispose()


async def stored_timezone(factory: async_sessionmaker[AsyncSession], user_id: int) -> str:
    async with factory() as session:
        value = await session.scalar(
            select(UserSettings.timezone).where(UserSettings.user_id == user_id)
        )
        assert value is not None
        return value


async def test_new_user_gets_given_timezone(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        user = await get_or_create_user(session, 1001, timezone="Europe/Moscow")

    assert await stored_timezone(session_factory, user.id) == "Europe/Moscow"


async def test_new_user_without_timezone_gets_default(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        user = await get_or_create_user(session, 1001)

    assert await stored_timezone(session_factory, user.id) == DEFAULT_TIMEZONE


async def test_existing_user_keeps_own_timezone(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        user = await get_or_create_user(session, 1001, timezone="Europe/Moscow")
    async with session_factory() as session:
        again = await get_or_create_user(session, 1001, timezone="America/New_York")

    assert again.id == user.id
    assert await stored_timezone(session_factory, user.id) == "Europe/Moscow"


async def test_user_middleware_creates_user_with_default_timezone(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    middleware = UserMiddleware(session_factory, default_timezone="Europe/Moscow")
    seen: dict[str, Any] = {}

    async def handler(event: object, data: dict[str, Any]) -> str:
        seen.update(data)
        return "handled"

    sender = TelegramUser(id=1001, is_bot=False, first_name="Владелец")
    result = await middleware(handler, object(), {"event_from_user": sender})  # type: ignore[arg-type]

    assert result == "handled"
    assert await stored_timezone(session_factory, seen["user"].id) == "Europe/Moscow"


def test_dispatcher_passes_default_timezone(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    dispatcher = create_dispatcher(
        owner_telegram_id=1001, session_factory=session_factory, default_timezone="Europe/Moscow"
    )

    users = [m for m in dispatcher.update.outer_middleware if isinstance(m, UserMiddleware)]
    assert [m.default_timezone for m in users] == ["Europe/Moscow"]


def test_dispatcher_default_timezone_defaults_to_dushanbe(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    dispatcher = create_dispatcher(owner_telegram_id=1001, session_factory=session_factory)

    users = [m for m in dispatcher.update.outer_middleware if isinstance(m, UserMiddleware)]
    assert [m.default_timezone for m in users] == [DEFAULT_TIMEZONE]


# --- settings go through the UoW repository ---------------------------------------------------


async def test_settings_repository_reads_own_timezone_only(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        mine = await get_or_create_user(session, 1001, timezone="Europe/Moscow")
        other = await get_or_create_user(session, 1002, timezone="America/New_York")
        await session.execute(
            text("DELETE FROM user_settings WHERE user_id = :id"), {"id": mine.id}
        )
        await session.commit()

    async with UnitOfWork(session_factory, mine.id, clock=FixedClock(NOW)) as uow:
        assert await uow.settings.timezone() is None
        assert await user_timezone(uow) == ZoneInfo(DEFAULT_TIMEZONE)
    async with UnitOfWork(session_factory, other.id, clock=FixedClock(NOW)) as uow:
        assert await uow.settings.timezone() == "America/New_York"
        assert await user_timezone(uow) == ZoneInfo("America/New_York")


def test_dates_module_does_not_query_the_database_itself() -> None:
    source = (ROOT / "app" / "services" / "dates.py").read_text()
    imported = {
        node.module
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom) and node.module
    }

    assert "sqlalchemy" not in imported
    assert "app.db.models" not in imported
