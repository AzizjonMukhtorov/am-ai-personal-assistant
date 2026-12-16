"""F-04: users get default settings and see the 10 MVP categories."""

from collections.abc import AsyncIterator, Iterator
from datetime import time
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import User, UserSettings
from app.db.session import create_engine, create_session_factory
from app.services.users import get_or_create_user, list_categories

ROOT = Path(__file__).resolve().parent.parent

CATEGORIES = [
    "Teaching",
    "Team Management",
    "Development",
    "Education Projects",
    "Startup & Business",
    "Family",
    "Finance",
    "Health & Fitness",
    "Self-development",
    "Personal",
]


@pytest.fixture
def migrated(database_url: str) -> Iterator[str]:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(config, "head")
    yield database_url


@pytest.fixture
async def session(migrated: str) -> AsyncIterator[AsyncSession]:
    engine = create_engine(migrated)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            yield session
        async with engine.begin() as connection:
            await connection.execute(text("TRUNCATE users RESTART IDENTITY CASCADE"))
    finally:
        await engine.dispose()


async def settings_of(session: AsyncSession, user_id: int) -> UserSettings:
    result = await session.execute(select(UserSettings).where(UserSettings.user_id == user_id))
    return result.scalar_one()


async def test_new_user_gets_default_settings(session: AsyncSession) -> None:
    user = await get_or_create_user(session, telegram_id=424242)
    assert user.telegram_id == 424242

    settings = await settings_of(session, user.id)
    assert settings.timezone == "Asia/Dushanbe"
    assert settings.storage_language == "ru"
    assert settings.morning_briefing_enabled is True
    assert settings.morning_briefing_time == time(8, 0)
    assert settings.evening_briefing_enabled is True
    assert settings.evening_briefing_time == time(20, 0)
    assert settings.weekly_report_enabled is True
    assert settings.weekly_report_weekday == 7  # ISO weekday: Sunday
    assert settings.weekly_report_time >= time(17, 0)  # "Sunday evening"
    assert settings.monthly_report_enabled is True
    assert settings.monthly_report_day == 1
    assert settings.monthly_report_time == time(9, 0)
    assert settings.default_reminder_minutes == 30
    assert settings.notion_enabled is False


async def test_get_or_create_is_idempotent(session: AsyncSession) -> None:
    first = await get_or_create_user(session, telegram_id=424242)
    second = await get_or_create_user(session, telegram_id=424242)
    assert first.id == second.id

    users = await session.scalar(select(func.count()).select_from(User))
    settings = await session.scalar(select(func.count()).select_from(UserSettings))
    assert users == 1
    assert settings == 1


async def test_users_are_separate(session: AsyncSession) -> None:
    owner = await get_or_create_user(session, telegram_id=1)
    other = await get_or_create_user(session, telegram_id=2)
    assert owner.id != other.id
    assert (await settings_of(session, owner.id)).user_id == owner.id
    assert (await settings_of(session, other.id)).user_id == other.id


async def test_user_sees_ten_categories_in_order(session: AsyncSession) -> None:
    user = await get_or_create_user(session, telegram_id=424242)
    await get_or_create_user(session, telegram_id=424242)

    categories = await list_categories(session, user.id)
    assert [category.name for category in categories] == CATEGORIES
    assert all(category.description for category in categories)
