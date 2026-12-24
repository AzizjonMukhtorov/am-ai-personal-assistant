"""F-43: in the morning the owner gets the plan of the day.

Overdue tasks come first, then today's deadlines, each by priority, then today's meetings by
their time. The numbers run through the whole message and match the buttons. A free day is a
short message. The job runs at `morning_briefing_time` and is gone when the briefing is off.
"""

from datetime import UTC, time
from types import SimpleNamespace
from typing import Any

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from aiogram.types import InlineKeyboardMarkup
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import AIReply
from app.config import TASK_LIST_LIMIT
from app.db.models import DialogMessage, UserSettings
from app.main import start_scheduler
from app.scheduler.jobs import schedule_briefings, send_morning_briefing
from app.scheduler.service import create_scheduler
from app.services.clock import FixedClock
from app.services.pending.service import confirm_pending
from app.services.tasks.service import complete_task, delete_task
from tests.test_reminders import done, local, service
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    FakeAI,
    Harness,
    callback_data,
    create,
    migrated,
    owner_id,
    session_factory,
)
from tests.test_whitelist import OWNER_ID

# The tasks are created on Friday, 2026-03-06, at 14:30 in Dushanbe; the briefing is on Saturday.
Factory = async_sessionmaker[AsyncSession]
MORNING = "2026-03-07T08:00"


async def morning(factory: Factory, moment: str = MORNING) -> SendMessage:
    harness = Harness(factory, FakeAI(AIReply(ok=False)))
    await send_morning_briefing(
        harness.bot, factory, await owner_id(factory), clock=FixedClock(local(moment))
    )
    [message] = harness.sent()
    return message


async def add(factory: Factory, title: str, due: str | None, **fields: Any) -> int:
    return (await done(factory, create(title, due=due, **fields))).entity_ids[0]


async def change_settings(factory: Factory, **values: Any) -> None:
    await owner_id(factory)
    async with factory() as session:
        await session.execute(update(UserSettings).values(**values))
        await session.commit()


def assert_order(text: str, *parts: str) -> None:
    positions = [text.index(part) for part in parts]
    assert positions == sorted(positions), text


# --- the message ------------------------------------------------------------------------------


async def test_overdue_then_todays_deadlines_then_meetings(
    session_factory: Factory,  # noqa: F811
) -> None:
    # Created in the reverse order, so the order is not that of the IDs.
    await add(session_factory, "Планёрка", "2026-03-07T10:00", kind="meeting")
    await add(session_factory, "Отчёт <важный>", "2026-03-07")
    await add(session_factory, "Старый долг", "2026-03-05")
    for title, due in (("Завтрашняя", "2026-03-08"), ("Когда-нибудь", None)):
        await add(session_factory, title, due)

    message = await morning(session_factory)

    assert message.chat_id == OWNER_ID
    assert_order(message.text, "Старый долг", "Отчёт &lt;важный&gt;", "Планёрка")
    assert "10:00" in message.text
    assert "Завтрашняя" not in message.text and "Когда-нибудь" not in message.text


async def test_each_group_goes_by_priority(session_factory: Factory) -> None:  # noqa: F811
    for priority in ("low", "medium", "high"):
        await add(session_factory, f"Сегодня {priority}", "2026-03-07", priority=priority)
        await add(session_factory, f"Долг {priority}", "2026-03-05", priority=priority)

    message = await morning(session_factory)

    assert_order(
        message.text,
        *(f"Долг {priority}" for priority in ("high", "medium", "low")),
        *(f"Сегодня {priority}" for priority in ("high", "medium", "low")),
    )


async def test_meetings_go_by_time_whatever_the_priority(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add(session_factory, "Поздняя", "2026-03-07T17:00", kind="meeting", priority="high")
    await add(session_factory, "Ранняя", "2026-03-07T09:00", kind="meeting", priority="low")

    message = await morning(session_factory)

    assert_order(message.text, "Ранняя", "Поздняя")


async def test_numbers_match_the_buttons(session_factory: Factory) -> None:  # noqa: F811
    meeting = await add(session_factory, "Планёрка", "2026-03-07T10:00", kind="meeting")
    today = await add(session_factory, "Отчёт", "2026-03-07")
    overdue = await add(session_factory, "Старый долг", "2026-03-05")

    message = await morning(session_factory)

    markup = message.reply_markup
    assert isinstance(markup, InlineKeyboardMarkup)
    rows = [(row[0].text.split(".")[0], row[0].callback_data) for row in markup.inline_keyboard]
    assert rows == [("1", f"done:{overdue}"), ("2", f"done:{today}"), ("3", f"done:{meeting}")]
    assert f"move:{today}:tomorrow" in callback_data(message)
    for line in ("1. <b>Старый долг", "2. <b>Отчёт", "3. <b>Планёрка"):
        assert line in message.text


async def test_free_day_is_a_short_message(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, "Завтрашняя", "2026-03-08")

    message = await morning(session_factory)

    assert "задач нет" in message.text
    assert len(message.text) < 100
    assert message.reply_markup is None


async def test_done_and_deleted_tasks_are_left_out(
    session_factory: Factory,  # noqa: F811
) -> None:
    closed = await add(session_factory, "Закрытая", "2026-03-07")
    deleted = await add(session_factory, "Удалённая", "2026-03-05")
    await service(session_factory, complete_task, closed)
    question = await service(session_factory, delete_task, deleted)
    await service(session_factory, confirm_pending, question.id)

    assert "задач нет" in (await morning(session_factory)).text


async def test_many_overdue_tasks_do_not_hide_today(
    session_factory: Factory,  # noqa: F811
) -> None:
    for number in range(TASK_LIST_LIMIT + 1):
        await add(session_factory, f"Долг {number}", "2026-03-05")
    await add(session_factory, "Отчёт", "2026-03-07")
    await add(session_factory, "Планёрка", "2026-03-07T10:00", kind="meeting")

    message = await morning(session_factory)

    assert_order(message.text, "Долг", "Отчёт", "Планёрка")
    assert message.text.count("Долг") == TASK_LIST_LIMIT - 2
    assert "есть ещё" in message.text


async def test_today_is_the_users_local_day(session_factory: Factory) -> None:  # noqa: F811
    await change_settings(session_factory, timezone="America/New_York")
    await add(session_factory, "Отчёт", "2026-03-06")

    # 20:00 on the 6th in New York is already the 7th in UTC and in Dushanbe.
    message = await morning(session_factory, "2026-03-07T06:00")

    assert "Отчёт" in message.text


async def test_briefing_is_remembered_in_the_dialog(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await add(session_factory, "Отчёт", "2026-03-07")

    await morning(session_factory)

    async with session_factory() as session:
        saved = (await session.scalars(select(DialogMessage.content))).all()
    assert any(f"#{task_id} «Отчёт»" in content for content in saved)


async def test_refused_message_does_not_break_the_job(
    session_factory: Factory,  # noqa: F811
) -> None:
    class BrokenBot:
        async def send_message(self, chat_id: int, text: str, **_: Any) -> None:
            raise TelegramBadRequest(SendMessage(chat_id=chat_id, text=text), "refused")

    bot: Any = BrokenBot()

    await send_morning_briefing(
        bot, session_factory, await owner_id(session_factory), clock=FixedClock(local(MORNING))
    )


# --- the schedule -----------------------------------------------------------------------------


@pytest.fixture
async def scheduler(database_url: str):  # type: ignore[no-untyped-def]
    scheduler = create_scheduler(database_url)
    scheduler.start(paused=True)
    yield scheduler
    scheduler.remove_all_jobs()
    scheduler.shutdown(wait=False)


async def test_job_runs_at_the_time_from_the_settings(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,
) -> None:
    user_id = await owner_id(session_factory)

    await schedule_briefings(scheduler, session_factory)

    [job] = scheduler.get_jobs()
    assert job.args == (user_id,)
    assert job.next_run_time.astimezone(UTC).time() == time(3, 0)  # 08:00 in Dushanbe

    await change_settings(session_factory, morning_briefing_time=time(7, 30), timezone="UTC")
    await schedule_briefings(scheduler, session_factory)

    [job] = scheduler.get_jobs()
    assert job.next_run_time.astimezone(UTC).time() == time(7, 30)


async def test_switched_off_briefing_has_no_job(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,
) -> None:
    await change_settings(session_factory, morning_briefing_enabled=False)
    await schedule_briefings(scheduler, session_factory)  # nothing to remove yet
    assert scheduler.get_jobs() == []

    await change_settings(session_factory, morning_briefing_enabled=True)
    await schedule_briefings(scheduler, session_factory)
    assert len(scheduler.get_jobs()) == 1

    await change_settings(session_factory, morning_briefing_enabled=False)
    await schedule_briefings(scheduler, session_factory)
    assert scheduler.get_jobs() == []


async def test_briefing_is_scheduled_when_the_bot_starts(
    session_factory: Factory,  # noqa: F811
    database_url: str,
) -> None:
    user_id = await owner_id(session_factory)
    scheduler = create_scheduler(database_url)
    components: Any = SimpleNamespace(
        bot=Harness(session_factory, FakeAI(AIReply(ok=False))).bot,
        session_factory=session_factory,
        scheduler=scheduler,
    )
    settings: Any = SimpleNamespace(owner_telegram_id=OWNER_ID, default_timezone="Asia/Dushanbe")
    try:
        await start_scheduler(components, settings)
        assert f"morning_briefing:{user_id}" in {job.id for job in scheduler.get_jobs()}
    finally:
        scheduler.remove_all_jobs()
        scheduler.shutdown(wait=False)
