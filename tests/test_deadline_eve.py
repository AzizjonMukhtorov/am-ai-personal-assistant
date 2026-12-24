"""F-41: in the evening the owner is told which tasks are due tomorrow.

One message a day at `evening_briefing_time`, read from the tasks at that moment, so moved
and closed ones need no care. Meetings have their own reminder, and a task the owner asked
to be reminded of follows that wish instead.
"""

from datetime import UTC, time
from typing import Any

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import AIReply
from app.db.models import UserSettings
from app.scheduler.jobs import schedule_user_jobs, send_deadline_eve
from app.scheduler.service import create_scheduler
from app.services.clock import FixedClock
from app.services.pending.service import confirm_pending
from app.services.tasks.service import complete_task, delete_task, move_to_tomorrow
from app.services.undo.service import undo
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

# The tasks are created on Friday, 2026-03-06, at 14:30 in Dushanbe.
Factory = async_sessionmaker[AsyncSession]
EVENING = "2026-03-06T20:00"


async def evening(factory: Factory, moment: str = EVENING) -> list[SendMessage]:
    harness = Harness(factory, FakeAI(AIReply(ok=False)))
    await send_deadline_eve(
        harness.bot, factory, await owner_id(factory), clock=FixedClock(local(moment))
    )
    return harness.sent()


async def add(factory: Factory, title: str, due: str | None, **fields: Any) -> int:
    return (await done(factory, create(title, due=due, **fields))).entity_ids[0]


# --- the message ------------------------------------------------------------------------------


async def test_tasks_due_tomorrow_come_in_one_message(
    session_factory: Factory,  # noqa: F811
) -> None:
    report = await add(session_factory, "Отчёт <важный>", "2026-03-07")
    call_id = await add(session_factory, "Звонок", "2026-03-07T10:00")
    await add(session_factory, "Сегодняшняя", "2026-03-06")
    await add(session_factory, "Послезавтра", "2026-03-08")
    await add(session_factory, "Когда-нибудь", None)

    [message] = await evening(session_factory)

    assert message.chat_id == OWNER_ID
    assert "Завтра" in message.text
    assert "Отчёт &lt;важный&gt;" in message.text and "Звонок" in message.text
    for other in ("Сегодняшняя", "Послезавтра", "Когда-нибудь"):
        assert other not in message.text
    data = callback_data(message)
    assert {f"done:{report}", f"done:{call_id}"} <= set(data)
    # Moving to tomorrow would change nothing here.
    assert f"move:{report}:pick" in data and f"move:{report}:tomorrow" not in data


async def test_nothing_due_means_no_message(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, "Послезавтра", "2026-03-08")

    assert await evening(session_factory) == []


async def test_done_and_deleted_tasks_are_silent(
    session_factory: Factory,  # noqa: F811
) -> None:
    closed = await add(session_factory, "Закрытая", "2026-03-07")
    deleted = await add(session_factory, "Удалённая", "2026-03-07")
    completed = await service(session_factory, complete_task, closed)
    question = await service(session_factory, delete_task, deleted)
    await service(session_factory, confirm_pending, question.id)

    assert await evening(session_factory) == []

    await service(session_factory, undo, completed.action_log_id)
    [message] = await evening(session_factory)
    assert "Закрытая" in message.text


async def test_moved_task_is_named_on_its_new_eve(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await add(session_factory, "Отчёт", "2026-03-10")
    assert await evening(session_factory) == []

    await service(session_factory, move_to_tomorrow, task_id)

    assert len(await evening(session_factory)) == 1
    assert await evening(session_factory, "2026-03-09T20:00") == []


async def test_meetings_and_explicit_reminders_are_left_out(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add(session_factory, "Планёрка", "2026-03-07T10:00", kind="meeting")
    await add(session_factory, "Звонок", "2026-03-07T12:00", reminders=["2026-03-07T11:00"])

    assert await evening(session_factory) == []


async def test_tomorrow_is_the_users_local_day(session_factory: Factory) -> None:  # noqa: F811
    await owner_id(session_factory)
    async with session_factory() as session:
        await session.execute(update(UserSettings).values(timezone="America/New_York"))
        await session.commit()
    await add(session_factory, "Отчёт", "2026-03-07")

    # 20:00 in New York is already the 7th in UTC and in Dushanbe.
    assert len(await evening(session_factory, "2026-03-07T06:00")) == 1


async def test_refused_message_does_not_break_the_job(
    session_factory: Factory,  # noqa: F811
) -> None:
    class BrokenBot:
        async def send_message(self, chat_id: int, text: str, **_: Any) -> None:
            raise TelegramBadRequest(SendMessage(chat_id=chat_id, text=text), "refused")

    await add(session_factory, "Отчёт", "2026-03-07")
    bot: Any = BrokenBot()

    await send_deadline_eve(
        bot, session_factory, await owner_id(session_factory), clock=FixedClock(local(EVENING))
    )


# --- the schedule -----------------------------------------------------------------------------


@pytest.fixture
async def scheduler(database_url: str):  # type: ignore[no-untyped-def]
    scheduler = create_scheduler(database_url)
    scheduler.start(paused=True)
    yield scheduler
    scheduler.remove_all_jobs()
    scheduler.shutdown(wait=False)


async def test_job_runs_in_the_evening_of_the_user(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,
) -> None:
    user_id = await owner_id(session_factory)

    await schedule_user_jobs(scheduler, session_factory)

    [job] = scheduler.get_jobs()
    assert job.args == (user_id,)
    assert job.next_run_time.astimezone(UTC).time() == time(15, 0)  # 20:00 in Dushanbe


async def test_changed_settings_are_used_after_a_restart(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,
) -> None:
    await owner_id(session_factory)
    await schedule_user_jobs(scheduler, session_factory)
    async with session_factory() as session:
        await session.execute(
            update(UserSettings).values(evening_briefing_time=time(21, 30), timezone="UTC")
        )
        await session.commit()

    await schedule_user_jobs(scheduler, session_factory)

    [job] = scheduler.get_jobs()
    assert job.next_run_time.astimezone(UTC).time() == time(21, 30)


async def test_restart_does_not_lose_a_run_missed_just_now(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,
) -> None:
    await owner_id(session_factory)
    await schedule_user_jobs(scheduler, session_factory)
    [job] = scheduler.get_jobs()
    missed = local("2026-03-06T20:00")
    job.modify(next_run_time=missed)

    await schedule_user_jobs(scheduler, session_factory)

    [job] = scheduler.get_jobs()
    assert job.next_run_time == missed
