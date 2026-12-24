"""Review of F-43: a daily message survives a network failure; requirements without a test.

A temporary failure (no network, Telegram is down or asks to wait) is tried again every
minute for an hour, with the tasks read anew each time. A refusal is final.
"""

from collections.abc import Callable
from datetime import datetime, time, timedelta
from typing import Any

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.methods import SendMessage
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import DialogMessage, UserSettings
from app.scheduler import jobs
from app.scheduler.jobs import send_deadline_eve, send_morning_briefing
from app.services.clock import FixedClock
from app.services.lists import day_plan
from app.services.tasks.service import complete_task
from app.services.uow import UnitOfWork
from app.services.users import get_or_create_user
from tests.test_morning_briefing import add, assert_order, change_settings, morning
from tests.test_reminders import local, service
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    migrated,
    owner_id,
    session_factory,
)
from tests.test_whitelist import OWNER_ID

# The tasks are created on Friday, 2026-03-06, at 14:30 in Dushanbe; the briefing is on Saturday.
Factory = async_sessionmaker[AsyncSession]
MORNING = "2026-03-07T08:00"
METHOD = SendMessage(chat_id=OWNER_ID, text="")
NO_NETWORK = TelegramNetworkError(METHOD, "no network")


class Line:
    """Telegram behind a bad connection; its clock moves only while the job waits."""

    def __init__(self, moment: str, *failures: Exception, forever: Exception | None = None) -> None:
        self.now_at = local(moment)
        self.failures = list(failures)
        self.forever = forever
        self.attempts: list[datetime] = []
        self.texts: list[str] = []
        self.on_wait: Callable[[], Any] | None = None

    def now(self) -> datetime:
        return self.now_at

    async def sleep(self, seconds: float) -> None:
        assert seconds > 0
        self.now_at += timedelta(seconds=seconds)
        if self.on_wait is not None:
            await self.on_wait()

    async def send_message(self, chat_id: int, text: str, **_: Any) -> None:
        self.attempts.append(self.now_at)
        if self.forever is not None:
            raise self.forever
        if self.failures:
            raise self.failures.pop(0)
        self.texts.append(text)


async def run(factory: Factory, monkeypatch: pytest.MonkeyPatch, job: Any, line: Line) -> None:
    monkeypatch.setattr(jobs, "sleep", line.sleep, raising=False)
    bot: Any = line
    await job(bot, factory, await owner_id(factory), clock=line)


async def remembered(factory: Factory) -> list[str]:
    async with factory() as session:
        return list(await session.scalars(select(DialogMessage.content)))


# --- a temporary failure (finding 1) --------------------------------------------------------------


@pytest.mark.parametrize("job", [send_morning_briefing, send_deadline_eve])
@pytest.mark.parametrize(
    "failure", [NO_NETWORK, TelegramServerError(METHOD, "bad gateway")], ids=["network", "server"]
)
async def test_message_comes_after_the_connection_is_back(
    session_factory: Factory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    job: Any,
    failure: Exception,
) -> None:
    task_id = await add(session_factory, "Отчёт", "2026-03-08")
    await add(session_factory, "Долг", "2026-03-07")
    line = Line("2026-03-07T20:00", failure, failure)

    await run(session_factory, monkeypatch, job, line)

    [text] = line.texts
    assert "Долг" in text if job is send_morning_briefing else "Отчёт" in text
    minute = timedelta(minutes=1)
    start = local("2026-03-07T20:00")
    assert line.attempts == [start, start + minute, start + 2 * minute]
    if job is send_deadline_eve:
        saved = await remembered(session_factory)
        assert sum(f"#{task_id} «Отчёт»" in content for content in saved) == 1


async def test_wait_asked_by_telegram_is_respected(
    session_factory: Factory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    line = Line(MORNING, TelegramRetryAfter(METHOD, "flood", retry_after=300))

    await run(session_factory, monkeypatch, send_morning_briefing, line)

    assert len(line.texts) == 1
    assert line.attempts[1] - line.attempts[0] >= timedelta(seconds=300)


async def test_retries_stop_after_an_hour(
    session_factory: Factory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await add(session_factory, "Отчёт", "2026-03-07")
    before = await remembered(session_factory)
    line = Line(MORNING, forever=NO_NETWORK)

    await run(session_factory, monkeypatch, send_morning_briefing, line)

    assert line.attempts[-1] - line.attempts[0] == timedelta(hours=1)
    assert await remembered(session_factory) == before


async def test_retry_shows_the_tasks_as_they_are_now(
    session_factory: Factory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task_id = await add(session_factory, "Закрытая", "2026-03-07")
    await add(session_factory, "Отчёт", "2026-03-07")
    line = Line(MORNING, NO_NETWORK)
    line.on_wait = lambda: service(session_factory, complete_task, task_id)

    await run(session_factory, monkeypatch, send_morning_briefing, line)

    [text] = line.texts
    assert "Отчёт" in text and "Закрытая" not in text


async def test_evening_message_keeps_its_day_while_retried(
    session_factory: Factory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await owner_id(session_factory)
    async with session_factory() as session:
        await session.execute(update(UserSettings).values(evening_briefing_time=time(23, 30)))
        await session.commit()
    await add(session_factory, "Отчёт", "2026-03-07")
    await add(session_factory, "Позже", "2026-03-08")
    # The bot was off till 00:20; the last failure is more than an hour after 23:30.
    line = Line("2026-03-07T00:20", *[NO_NETWORK] * 20)

    await run(session_factory, monkeypatch, send_deadline_eve, line)

    [text] = line.texts
    assert "Отчёт" in text and "Позже" not in text
    assert "Сегодня" in text and "Завтра" not in text


async def test_refused_plan_is_neither_repeated_nor_remembered(
    session_factory: Factory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await add(session_factory, "Отчёт", "2026-03-07")
    before = await remembered(session_factory)
    line = Line(MORNING, forever=TelegramBadRequest(METHOD, "refused"))

    await run(session_factory, monkeypatch, send_morning_briefing, line)

    assert len(line.attempts) == 1
    assert await remembered(session_factory) == before


# --- requirements without a test ------------------------------------------------------------------


async def test_groups_have_titles_and_overdue_tasks_a_date(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add(session_factory, "Старый долг", "2026-03-05")
    await add(session_factory, "Отчёт", "2026-03-07")
    await add(session_factory, "Планёрка", "2026-03-07T10:00", kind="meeting")

    text = (await morning(session_factory)).text

    assert_order(
        text, "Просрочено", "Старый долг", "Дедлайны сегодня", "Отчёт", "Встречи", "Планёрка"
    )
    [overdue] = [line for line in text.splitlines() if "Старый долг" in line]
    assert "5 мар" in overdue


async def test_task_whose_time_has_passed_today_is_named_once(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add(session_factory, "Ранний звонок", "2026-03-07T07:00")

    text = (await morning(session_factory)).text

    assert text.count("Ранний звонок") == 1
    assert "Дедлайны сегодня" in text and "Просрочено" not in text


async def test_groups_follow_the_users_time_zone(
    session_factory: Factory,  # noqa: F811
) -> None:
    await change_settings(session_factory, timezone="America/New_York")
    # 20:00 on the 6th in New York; in Dushanbe it is the 7th, and so would be the plan.
    await add(session_factory, "Сегодняшняя", "2026-03-06T10:00")
    await add(session_factory, "Завтрашняя", "2026-03-07T10:00")

    text = (await morning(session_factory, "2026-03-07T06:00")).text

    assert_order(text, "Дедлайны сегодня", "Сегодняшняя")
    assert "Просрочено" not in text and "Завтрашняя" not in text


async def test_plan_has_no_tasks_of_another_user(
    session_factory: Factory,  # noqa: F811
) -> None:
    for due in ("2026-03-05", "2026-03-07"):
        await add(session_factory, "Чужая", due)
    await add(session_factory, "Чужая встреча", "2026-03-07T10:00", kind="meeting")
    async with session_factory() as session:
        stranger = (await get_or_create_user(session, telegram_id=OWNER_ID + 1)).id
        await session.commit()

    async with UnitOfWork(session_factory, stranger, clock=FixedClock(local(MORNING))) as uow:
        assert (await day_plan(uow)).tasks == []
