"""F-22: due dates from the model turned into UTC in the user's time zone."""

import time
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import DEFAULT_TIMEZONE, DUE_MAX_FUTURE_DAYS, DUE_MAX_PAST_DAYS
from app.db.models import UserSettings
from app.db.session import create_engine, create_session_factory
from app.services.clock import FixedClock
from app.services.dates import END_OF_DAY, Due, normalize_due, parse_due, user_timezone
from app.services.errors import InvalidInput
from app.services.uow import UnitOfWork
from app.services.users import get_or_create_user

ROOT = Path(__file__).resolve().parent.parent
# Friday, 2026-03-06, 14:30 in Dushanbe (UTC+5).
NOW = datetime(2026, 3, 6, 9, 30, tzinfo=UTC)
DUSHANBE = ZoneInfo("Asia/Dushanbe")


# --- parse_due: pure, table-driven ------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "zone", "expected_at", "expected_has_time"),
    [
        # A date alone is the end of that day in the user's time zone.
        ("2026-03-06", "Asia/Dushanbe", datetime(2026, 3, 6, 18, 59, 59, tzinfo=UTC), False),
        ("2026-03-10", "Asia/Dushanbe", datetime(2026, 3, 10, 18, 59, 59, tzinfo=UTC), False),
        ("2026-03-06", "Europe/Moscow", datetime(2026, 3, 6, 20, 59, 59, tzinfo=UTC), False),
        # West of UTC the end of the day falls on the next UTC date.
        ("2026-03-06", "America/New_York", datetime(2026, 3, 7, 4, 59, 59, tzinfo=UTC), False),
        # A date with a time is that moment in the user's time zone.
        ("2026-03-06T15:00", "Asia/Dushanbe", datetime(2026, 3, 6, 10, 0, tzinfo=UTC), True),
        ("2026-03-06T00:30", "Asia/Dushanbe", datetime(2026, 3, 5, 19, 30, tzinfo=UTC), True),
        ("2026-03-06T15:00:45", "Asia/Dushanbe", datetime(2026, 3, 6, 10, 0, 45, tzinfo=UTC), True),
        ("2026-03-06T15:00", "Europe/Moscow", datetime(2026, 3, 6, 12, 0, tzinfo=UTC), True),
        # Summer time is taken from the date itself, not from "now".
        ("2026-07-01T09:00", "America/New_York", datetime(2026, 7, 1, 13, 0, tzinfo=UTC), True),
        ("2026-07-01", "America/New_York", datetime(2026, 7, 2, 3, 59, 59, tzinfo=UTC), False),
        # An explicit offset wins over the user's time zone.
        ("2026-03-06T15:00+03:00", "Asia/Dushanbe", datetime(2026, 3, 6, 12, 0, tzinfo=UTC), True),
        ("2026-03-06T15:00Z", "Asia/Dushanbe", datetime(2026, 3, 6, 15, 0, tzinfo=UTC), True),
        # Surrounding spaces are not a reason to fail.
        (" 2026-03-06 ", "Asia/Dushanbe", datetime(2026, 3, 6, 18, 59, 59, tzinfo=UTC), False),
    ],
)
def test_parse_due(value: str, zone: str, expected_at: datetime, expected_has_time: bool) -> None:
    due = parse_due(value, ZoneInfo(zone), NOW)

    assert due == Due(at=expected_at, has_time=expected_has_time)
    assert due.at.utcoffset() == timedelta(0)
    assert due.at.tzinfo is UTC


def test_end_of_day_is_last_second() -> None:
    assert (END_OF_DAY.hour, END_OF_DAY.minute, END_OF_DAY.second) == (23, 59, 59)
    local = parse_due("2026-03-06", DUSHANBE, NOW).at.astimezone(DUSHANBE)
    assert local.date().isoformat() == "2026-03-06"
    assert local.time() == END_OF_DAY


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "завтра",
        "06.03.2026",
        "2026-02-30",
        "2026-13-01",
        "2026-03-06T25:00",
        "2026-03-06T15:00+25:00",
        "x" * 1000,
    ],
)
def test_bad_value_is_invalid_input(value: str) -> None:
    with pytest.raises(InvalidInput) as error:
        parse_due(value, DUSHANBE, NOW)
    # The message does not echo what the model sent.
    assert "x" * 50 not in str(error.value)


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ((NOW - timedelta(days=DUE_MAX_PAST_DAYS)).isoformat(), True),
        ((NOW - timedelta(days=DUE_MAX_PAST_DAYS, seconds=1)).isoformat(), False),
        ((NOW + timedelta(days=DUE_MAX_FUTURE_DAYS)).isoformat(), True),
        ((NOW + timedelta(days=DUE_MAX_FUTURE_DAYS, seconds=1)).isoformat(), False),
        ("1999-01-01", False),
        ("2099-01-01T10:00", False),
        # Yesterday is still a valid due date: an overdue task.
        ("2026-03-05", True),
    ],
)
def test_due_window(value: str, ok: bool) -> None:
    if ok:
        parse_due(value, DUSHANBE, NOW)
    else:
        with pytest.raises(InvalidInput):
            parse_due(value, DUSHANBE, NOW)


def test_naive_now_is_rejected() -> None:
    with pytest.raises(ValueError):
        parse_due("2026-03-06", DUSHANBE, NOW.replace(tzinfo=None))


# --- time zone from the user's settings -------------------------------------------------------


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


@pytest.fixture
def server_in_los_angeles(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The server's own time zone must not matter."""
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


async def make_user(
    factory: async_sessionmaker[AsyncSession], telegram_id: int, zone: str | None = None
) -> int:
    async with factory() as session:
        user = await get_or_create_user(session, telegram_id)
        if zone is not None:
            await session.execute(
                update(UserSettings).where(UserSettings.user_id == user.id).values(timezone=zone)
            )
            await session.commit()
        return user.id


def uow_for(factory: async_sessionmaker[AsyncSession], user_id: int) -> UnitOfWork:
    return UnitOfWork(factory, user_id, clock=FixedClock(NOW))


async def test_default_timezone_is_dushanbe(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    assert DEFAULT_TIMEZONE == "Asia/Dushanbe"
    user_id = await make_user(session_factory, 1001)

    async with uow_for(session_factory, user_id) as uow:
        assert await user_timezone(uow) == DUSHANBE
        due = await normalize_due(uow, "2026-03-06T15:00")

    assert due == Due(at=datetime(2026, 3, 6, 10, 0, tzinfo=UTC), has_time=True)


@pytest.mark.usefixtures("server_in_los_angeles")
async def test_timezone_comes_from_user_settings_not_server(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1001, "Europe/Moscow")

    async with uow_for(session_factory, user_id) as uow:
        assert await user_timezone(uow) == ZoneInfo("Europe/Moscow")
        with_time = await normalize_due(uow, "2026-03-06T15:00")
        date_only = await normalize_due(uow, "2026-03-06")

    assert with_time == Due(at=datetime(2026, 3, 6, 12, 0, tzinfo=UTC), has_time=True)
    assert date_only == Due(at=datetime(2026, 3, 6, 20, 59, 59, tzinfo=UTC), has_time=False)


@pytest.mark.usefixtures("server_in_los_angeles")
async def test_server_timezone_does_not_leak_into_default(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1001)

    async with uow_for(session_factory, user_id) as uow:
        due = await normalize_due(uow, "2026-03-06")

    assert due == Due(at=datetime(2026, 3, 6, 18, 59, 59, tzinfo=UTC), has_time=False)


async def test_each_user_gets_own_timezone(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    moscow = await make_user(session_factory, 1001, "Europe/Moscow")
    new_york = await make_user(session_factory, 1002, "America/New_York")

    async with uow_for(session_factory, moscow) as uow:
        assert await user_timezone(uow) == ZoneInfo("Europe/Moscow")
    async with uow_for(session_factory, new_york) as uow:
        due = await normalize_due(uow, "2026-03-06T09:00")

    assert due == Due(at=datetime(2026, 3, 6, 14, 0, tzinfo=UTC), has_time=True)


async def test_window_uses_uow_clock(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1001)

    async with uow_for(session_factory, user_id) as uow:
        with pytest.raises(InvalidInput):
            await normalize_due(uow, "2025-01-01")
        await normalize_due(uow, "2030-01-01")


async def test_user_without_settings_row_gets_default(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1001)
    async with session_factory() as session:
        delete = text("DELETE FROM user_settings WHERE user_id = :id")
        await session.execute(delete, {"id": user_id})
        await session.commit()

    async with uow_for(session_factory, user_id) as uow:
        assert await user_timezone(uow) == DUSHANBE


async def test_broken_stored_timezone_falls_back_to_default(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1001, "Mars/Olympus")

    async with uow_for(session_factory, user_id) as uow:
        assert await user_timezone(uow) == DUSHANBE
