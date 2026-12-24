"""Review of F-39 - F-42: reminders of moved tasks, the late evening job, the bot's start.

An explicit «напомни…» keeps its distance to the due date even after it was sent. One that
cannot come any more no longer replaces the default reminder and the evening message.
"""

from datetime import UTC, datetime, time
from types import SimpleNamespace
from typing import Any

import pytest
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import main
from app.db.models import Reminder, UserSettings
from app.scheduler.jobs import (
    REMINDERS_JOB_ID,
    deadline_job,
    reminders_job,
    send_deadline_eve,
    send_due_reminders,
)
from app.scheduler.service import create_scheduler
from app.services.clock import FixedClock
from app.services.reminders.service import due_reminders, take_reminder
from app.services.tasks.schemas import UpdateTaskData
from app.services.tasks.service import complete_task, move_to_tomorrow, update_task
from app.services.undo.service import undo
from app.services.uow import UnitOfWork
from app.services.users import get_or_create_user
from tests.test_reminders import Phone, done, local
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    callback_data,
    create,
    migrated,
    owner_id,
    session_factory,
)
from tests.test_whitelist import OWNER_ID

# The tasks are created on Friday, 2026-03-06, at 14:30 in Dushanbe.
Factory = async_sessionmaker[AsyncSession]


async def add(factory: Factory, title: str, due: str, *reminders: str, **fields: Any) -> int:
    created = await done(factory, create(title, due=due, reminders=list(reminders), **fields))
    return created.entity_ids[0]


async def act(factory: Factory, moment: str, function: Any, *arguments: Any) -> Any:
    """Run a service scenario at the local moment."""
    clock = FixedClock(local(moment))
    async with UnitOfWork(factory, await owner_id(factory), clock=clock) as uow:
        result = await function(uow, *arguments)
        await uow.commit()
    return result


async def move(factory: Factory, moment: str, task_id: int, due: str) -> Any:
    """Move the task at the local moment; a day alone has no time."""
    has_time = "T" in due
    data = UpdateTaskData(
        due_at=local(due if has_time else f"{due}T23:59:59"), due_has_time=has_time
    )
    return await act(factory, moment, update_task, task_id, data)


class Chat(Phone):
    async def evening(self, moment: str) -> list[Any]:
        seen = len(self.harness.sent())
        await send_deadline_eve(
            self.harness.bot,
            self.factory,
            await owner_id(self.factory),
            clock=FixedClock(local(moment)),
        )
        return self.harness.sent()[seen:]


# --- moved after the reminder was sent (findings 1 and 3) ---------------------------------------


async def test_sent_explicit_reminder_comes_again_for_the_new_date(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    task_id = await add(session_factory, "Отчёт", "2026-03-10", "2026-03-09T10:00")
    assert len(await chat.at("2026-03-09T10:00")) == 1

    await move(session_factory, "2026-03-09T12:00", task_id, "2026-03-20")

    assert await chat.at("2026-03-09T12:01") == []
    assert len(await chat.at("2026-03-19T10:00")) == 1
    assert await chat.at("2026-03-19T10:01") == []
    # The owner's wish still replaces the evening message.
    assert await chat.evening("2026-03-19T20:00") == []


async def test_undone_move_does_not_repeat_a_sent_reminder(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    task_id = await add(session_factory, "Созвон", "2026-03-06T18:00", "2026-03-06T17:00")
    assert len(await chat.at("2026-03-06T17:00")) == 1

    moved = await act(session_factory, "2026-03-06T17:05", move_to_tomorrow, task_id)
    await act(session_factory, "2026-03-06T17:06", undo, moved.action_log_id)

    for moment in ("2026-03-06T17:07", "2026-03-06T17:30", "2026-03-06T18:00"):
        assert await chat.at(moment) == []


async def test_repeat_after_a_move_is_reminded_of_on_its_own_day(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    task_id = await add(
        session_factory,
        "Уборка",
        "2026-03-06T18:00",
        "2026-03-06T17:00",
        recurrence="FREQ=WEEKLY;BYDAY=FR",
    )
    assert len(await chat.at("2026-03-06T17:00")) == 1
    await act(session_factory, "2026-03-06T17:05", move_to_tomorrow, task_id)
    assert len(await chat.at("2026-03-07T17:00")) == 1

    await act(session_factory, "2026-03-07T17:10", complete_task, task_id)

    assert await chat.at("2026-03-12T17:00") == []
    assert len(await chat.at("2026-03-13T17:00")) == 1


# --- moved so that the reminder is in the past (finding 2) ---------------------------------------


async def test_reminder_moved_into_the_past_gives_way_to_the_rules(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    task_id = await add(session_factory, "Отчёт", "2026-03-10T18:00", "2026-03-08T10:00")

    moved = await move(session_factory, "2026-03-06T14:31", task_id, "2026-03-07T18:00")

    assert await chat.at("2026-03-06T14:32") == []
    assert len(await chat.evening("2026-03-06T20:00")) == 1
    assert len(await chat.at("2026-03-07T17:30")) == 1

    # Undo returns the owner's reminder.
    await act(session_factory, "2026-03-07T17:31", undo, moved.action_log_id)
    assert len(await chat.at("2026-03-08T10:00")) == 1
    assert await chat.at("2026-03-10T17:30") == []


async def test_sent_reminder_of_an_earlier_date_does_not_silence_the_evening(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    task_id = await add(session_factory, "Отчёт", "2026-03-10", "2026-03-08T10:00")
    assert len(await chat.at("2026-03-08T10:00")) == 1

    await move(session_factory, "2026-03-08T14:30", task_id, "2026-03-09")

    assert len(await chat.evening("2026-03-08T20:00")) == 1


async def test_sent_reminder_still_replaces_the_evening_message(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    await add(session_factory, "Отчёт", "2026-03-10", "2026-03-08T10:00")
    assert len(await chat.at("2026-03-08T10:00")) == 1

    assert await chat.evening("2026-03-09T20:00") == []


async def test_new_date_after_a_cleared_one_gets_the_default_reminder(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    task_id = await add(session_factory, "Созвон", "2026-03-06T18:00", "2026-03-06T17:00")
    assert len(await chat.at("2026-03-06T17:00")) == 1
    cleared = UpdateTaskData(due_at=None, due_has_time=False)
    await act(session_factory, "2026-03-06T17:05", update_task, task_id, cleared)

    await move(session_factory, "2026-03-06T17:10", task_id, "2026-03-20T18:00")

    assert len(await chat.at("2026-03-20T17:30")) == 1


# --- changed while the reminders are being sent (finding 4) --------------------------------------


async def test_task_changed_during_the_sending_is_skipped(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add(session_factory, "Первая", "2026-03-06T18:00")
    moved = await add(session_factory, "Вторая", "2026-03-06T18:00", "2026-03-06T17:30")
    closed = await add(session_factory, "Третья", "2026-03-06T18:00", "2026-03-06T17:30")

    class SlowBot:
        def __init__(self) -> None:
            self.texts: list[str] = []

        async def send_message(self, chat_id: int, text: str, **_: Any) -> None:
            self.texts.append(text)
            if len(self.texts) == 1:
                await act(session_factory, "2026-03-06T17:30", move_to_tomorrow, moved)
                await act(session_factory, "2026-03-06T17:30", complete_task, closed)

    bot: Any = SlowBot()
    await send_due_reminders(bot, session_factory, clock=FixedClock(local("2026-03-06T17:30")))

    assert len(bot.texts) == 1 and "Первая" in bot.texts[0]
    [message] = await Chat(session_factory).at("2026-03-07T17:30")
    assert "Вторая" in message.text


# --- the evening job after midnight (finding 5) --------------------------------------------------


async def set_evening(factory: Factory, at: time) -> None:
    await owner_id(factory)
    async with factory() as session:
        await session.execute(update(UserSettings).values(evening_briefing_time=at))
        await session.commit()


async def test_evening_job_run_after_midnight_names_the_planned_day(
    session_factory: Factory,  # noqa: F811
) -> None:
    await set_evening(session_factory, time(23, 30))
    task_id = await add(session_factory, "Отчёт", "2026-03-07")
    await add(session_factory, "Позже", "2026-03-08")

    [message] = await Chat(session_factory).evening("2026-03-07T00:10")

    assert "Отчёт" in message.text and "Позже" not in message.text
    # Midnight has passed: the deadline is today, and moving to tomorrow makes sense.
    assert "Сегодня" in message.text and "Завтра" not in message.text
    assert isinstance(message.reply_markup, InlineKeyboardMarkup)
    assert f"move:{task_id}:tomorrow" in callback_data(message)


@pytest.mark.parametrize("moment", ["2026-03-06T23:30", "2026-03-06T23:59"])
async def test_evening_job_before_midnight_names_tomorrow(
    session_factory: Factory,  # noqa: F811
    moment: str,
) -> None:
    await set_evening(session_factory, time(23, 30))
    await add(session_factory, "Отчёт", "2026-03-07")

    [message] = await Chat(session_factory).evening(moment)

    assert "Отчёт" in message.text and "Завтра" in message.text


# --- requirements without a test -----------------------------------------------------------------


async def test_start_schedules_reminders_and_the_evening_message(
    session_factory: Factory,  # noqa: F811
    database_url: str,
) -> None:
    user_id = await owner_id(session_factory)
    scheduler = create_scheduler(database_url)
    components: Any = SimpleNamespace(
        bot=Chat(session_factory).harness.bot, session_factory=session_factory, scheduler=scheduler
    )
    settings: Any = SimpleNamespace(owner_telegram_id=OWNER_ID, default_timezone="Asia/Dushanbe")
    try:
        await main.start_scheduler(components, settings)
        jobs = {job.id: job.func for job in scheduler.get_jobs()}
    finally:
        scheduler.remove_all_jobs()
        scheduler.shutdown(wait=False)

    assert jobs[REMINDERS_JOB_ID] is reminders_job
    assert jobs[f"deadline_eve:{user_id}"] is deadline_job


@pytest.mark.parametrize("mode", ["polling", "webhook"])
async def test_bot_starts_the_scheduler_in_both_modes(
    monkeypatch: pytest.MonkeyPatch, mode: Any
) -> None:
    steps: list[str] = []

    def step(name: str) -> Any:
        async def run(*_: Any) -> None:
            steps.append(name)

        return run

    components = SimpleNamespace(bot=None)
    monkeypatch.setattr(main, "build", lambda _: components)
    monkeypatch.setattr(main, "create_web_app", lambda *_: None)
    monkeypatch.setattr(main.uvicorn.Server, "serve", step("serve"))
    for name in ("set_command_menu", "start_scheduler", "run_polling", "start_webhook", "close"):
        monkeypatch.setattr(main, name, step(name))
    settings: Any = None

    await main.run(mode, settings)

    serving = ["run_polling"] if mode == "polling" else ["start_webhook", "serve"]
    assert steps == ["set_command_menu", "start_scheduler", *serving, "close"]


async def test_reminders_of_another_user_are_out_of_reach(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await add(session_factory, "Созвон", "2026-03-06T18:00", "2026-03-06T17:00")
    plain_id = await add(session_factory, "Обед", "2026-03-06T17:30")
    async with session_factory() as session:
        stranger = (await get_or_create_user(session, telegram_id=OWNER_ID + 1)).id
        reminder_ids = list(await session.scalars(select(Reminder.id).order_by(Reminder.id)))
    clock = FixedClock(local("2026-03-06T17:00"))

    async with UnitOfWork(session_factory, stranger, clock=clock) as uow:
        assert await due_reminders(uow) == []
        assert [await take_reminder(uow, reminder_id) for reminder_id in reminder_ids] == [
            None,
            None,
        ]
        assert await uow.reminders.explicit(task_id) == []
        await uow.reminders.delete_default(plain_id)
        await uow.commit()

    messages = await Chat(session_factory).at("2026-03-06T17:00")
    assert [message.chat_id for message in messages] == [OWNER_ID, OWNER_ID]
    async with session_factory() as session:
        sent = list(await session.scalars(select(Reminder.sent_at)))
    assert sent == [datetime(2026, 3, 6, 12, 0, tzinfo=UTC)] * 2
