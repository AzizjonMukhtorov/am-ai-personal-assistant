"""Review of F-22: strict date formats and moments (reminders, send_at) in UTC."""

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import DUE_MAX_FUTURE_DAYS
from app.db.models import UserSettings
from app.db.session import create_engine, create_session_factory
from app.services.clock import FixedClock
from app.services.dates import normalize_moment, parse_due, parse_moment
from app.services.errors import InvalidInput
from app.services.tools import parse_call
from app.services.uow import UnitOfWork
from app.services.users import get_or_create_user

ROOT = Path(__file__).resolve().parent.parent
# Friday, 2026-03-06, 14:30 in Dushanbe (UTC+5).
NOW = datetime(2026, 3, 6, 9, 30, tzinfo=UTC)
DUSHANBE = ZoneInfo("Asia/Dushanbe")

# ISO 8601 forms that Python accepts but the prompt never asks for. A date in
# them must not turn into midnight "with a time".
LOOSE_FORMATS = [
    "20260306",
    "2026-W10-5",
    "2026-065",
    "2026-03-06 15:00",
    "2026-03-06T15",
    "2026-03-06T1500",
    "20260306T1500",
    "2026-03-06T15:00:00.123",
    "2026-03-06t15:00",
]


# --- due: only YYYY-MM-DD or YYYY-MM-DDTHH:MM[:SS][offset] ------------------------------------


@pytest.mark.parametrize("value", LOOSE_FORMATS)
def test_due_rejects_loose_iso_forms(value: str) -> None:
    with pytest.raises(InvalidInput):
        parse_due(value, DUSHANBE, NOW)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-03-06T15:00:45+05:00", datetime(2026, 3, 6, 10, 0, 45, tzinfo=UTC)),
        ("2026-03-06T15:00:45Z", datetime(2026, 3, 6, 15, 0, 45, tzinfo=UTC)),
        ("2026-03-06T15:00-03:00", datetime(2026, 3, 6, 18, 0, tzinfo=UTC)),
    ],
)
def test_due_accepts_strict_forms_with_offset(value: str, expected: datetime) -> None:
    due = parse_due(value, DUSHANBE, NOW)

    assert due.at == expected
    assert due.has_time is True


@pytest.mark.parametrize("value", LOOSE_FORMATS)
def test_tool_due_rejects_loose_iso_forms(value: str) -> None:
    with pytest.raises(InvalidInput):
        parse_call("create_task", {"title": "Отчёт", "due": value})


# --- moments: reminders and send_at need a time -----------------------------------------------


@pytest.mark.parametrize("value", ["2026-03-06", *LOOSE_FORMATS])
def test_tool_reminder_and_send_at_need_strict_date_time(value: str) -> None:
    with pytest.raises(InvalidInput):
        parse_call("create_task", {"title": "Отчёт", "reminders": [value]})
    with pytest.raises(InvalidInput):
        parse_call("draft_message", {"recipient": "Алишер", "intent": "привет", "send_at": value})


def test_tool_reminder_accepts_date_time() -> None:
    call = parse_call("create_task", {"title": "Отчёт", "reminders": ["2026-03-06T18:00"]})

    assert call.args.model_dump()["reminders"] == ["2026-03-06T18:00"]


@pytest.mark.parametrize(
    ("value", "zone", "expected"),
    [
        ("2026-03-06T15:00", "Asia/Dushanbe", datetime(2026, 3, 6, 10, 0, tzinfo=UTC)),
        ("2026-03-06T15:00", "Europe/Moscow", datetime(2026, 3, 6, 12, 0, tzinfo=UTC)),
        ("2026-03-07T09:00:30", "Asia/Dushanbe", datetime(2026, 3, 7, 4, 0, 30, tzinfo=UTC)),
        ("2026-03-06T15:00+03:00", "Asia/Dushanbe", datetime(2026, 3, 6, 12, 0, tzinfo=UTC)),
        (" 2026-03-06T15:00 ", "Asia/Dushanbe", datetime(2026, 3, 6, 10, 0, tzinfo=UTC)),
    ],
)
def test_parse_moment(value: str, zone: str, expected: datetime) -> None:
    at = parse_moment(value, ZoneInfo(zone), NOW)

    assert at == expected
    assert at.tzinfo is UTC


@pytest.mark.parametrize("value", ["", "2026-03-06", "завтра", *LOOSE_FORMATS])
def test_moment_needs_strict_date_time(value: str) -> None:
    with pytest.raises(InvalidInput):
        parse_moment(value, DUSHANBE, NOW)


def test_moment_in_the_past_is_rejected() -> None:
    with pytest.raises(InvalidInput):
        parse_moment("2026-03-06T14:29", DUSHANBE, NOW)
    with pytest.raises(InvalidInput):
        parse_moment("2026-03-05T15:00", DUSHANBE, NOW)


def test_moment_in_the_current_minute_is_accepted() -> None:
    # "Remind me now": the model writes the current minute, a few seconds have passed.
    now = NOW + timedelta(seconds=40)

    assert parse_moment("2026-03-06T14:30", DUSHANBE, now) == NOW


def test_moment_too_far_ahead_is_rejected() -> None:
    latest = (NOW + timedelta(days=DUE_MAX_FUTURE_DAYS)).isoformat()
    parse_moment(latest, DUSHANBE, NOW)
    too_late = (NOW + timedelta(days=DUE_MAX_FUTURE_DAYS, seconds=1)).isoformat()
    with pytest.raises(InvalidInput):
        parse_moment(too_late, DUSHANBE, NOW)


def test_moment_error_does_not_echo_input() -> None:
    with pytest.raises(InvalidInput) as error:
        parse_moment("x" * 1000, DUSHANBE, NOW)
    assert "x" * 50 not in str(error.value)


def test_moment_naive_now_is_rejected() -> None:
    with pytest.raises(ValueError):
        parse_moment("2026-03-06T15:00", DUSHANBE, NOW.replace(tzinfo=None))


# --- normalize_moment uses the user's time zone and the UoW clock -----------------------------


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


async def test_normalize_moment_uses_user_timezone_and_clock(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        user = await get_or_create_user(session, 1001)
        await session.execute(
            update(UserSettings)
            .where(UserSettings.user_id == user.id)
            .values(timezone="Europe/Moscow")
        )
        await session.commit()
        user_id = user.id

    async with UnitOfWork(session_factory, user_id, clock=FixedClock(NOW)) as uow:
        at = await normalize_moment(uow, "2026-03-06T15:00")
        with pytest.raises(InvalidInput):
            # 12:00 in Moscow is 09:00 UTC, before NOW.
            await normalize_moment(uow, "2026-03-06T12:00")

    assert at == datetime(2026, 3, 6, 12, 0, tzinfo=UTC)
