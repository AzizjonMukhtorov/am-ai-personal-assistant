"""The review of F-64: reminders of one user never depend on another user or reminder.

The timetable and the clock are those of `test_prayer_reminders`: 30 December 2026 in Dushanbe,
Asr is reminded of at 15:35.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.scheduler import jobs
from app.scheduler.jobs import send_due_reminders, send_prayer_reminders
from app.services.clock import FixedClock
from app.services.prayer import preferences
from app.services.tasks.schemas import CreateTaskData
from app.services.tasks.service import create_task
from app.services.uow import UnitOfWork
from tests.test_prayer_marks import at, days, factory, migrated, session_factory
from tests.test_prayer_reminders import STRANGER, Chat, came, data, rows, set_to
from tests.test_prayer_settings import TODAY, owner
from tests.test_prayer_table import Factory
from tests.test_whitelist import OWNER_ID

__all__ = ["factory", "migrated", "session_factory"]

SECRET = "38.56123 личный текст"
TASK_NOW = datetime(2026, 12, 30, 5, 0, tzinfo=UTC)
TASK_DUE = TASK_NOW + timedelta(hours=3)
TASK_REMINDER = TASK_NOW + timedelta(hours=1)


async def switch_on_stranger(factory: Factory) -> int:
    stranger = await owner(factory, STRANGER)
    async with UnitOfWork(factory, stranger, clock=FixedClock(at("10:00"))) as uow:
        await preferences.set_enabled(uow, True)
        await uow.commit()
    return stranger


def broken_for(function: Any, user_id: int) -> Any:
    """`function` that fails for one user with an error nobody expects."""

    async def call(uow: UnitOfWork, *args: Any) -> Any:
        if uow.user_id == user_id:
            raise RuntimeError(SECRET)
        return await function(uow, *args)

    return call


def check_log(caplog: pytest.LogCaptureFixture) -> None:
    """The error is in the log by its type only: its text may hold personal data."""
    assert "RuntimeError" in caplog.text
    assert SECRET not in caplog.text


# --- requirements that had no test ------------------------------------------------------------


async def test_a_reminder_sent_to_another_user_does_not_cancel_mine(factory: Factory) -> None:
    stranger = await owner(factory, STRANGER)
    async with UnitOfWork(factory, stranger, clock=FixedClock(at("15:35"))) as uow:
        assert await uow.prayer_reminders.claim(TODAY, "asr", at("15:35"))
        await uow.prayer_reminders.set_message(TODAY, "asr", 5)
        await uow.commit()

    [message] = await Chat(factory).at("15:35")

    assert message.chat_id == OWNER_ID and came([message]) == [data("asr")]
    assert sorted(await rows(factory)) == sorted(
        [(stranger, TODAY, "asr", 5), (await owner(factory), TODAY, "asr", 100)]
    )


async def test_two_reminders_due_at_once_both_come(factory: Factory) -> None:
    """Isha of the day before goes on until Fajr, whose reminder comes before its start."""
    await set_to(factory, preferences.jamaat_at_start, "fajr")

    messages = await Chat(factory).at("06:01")

    assert came(messages) == [data("isha", TODAY - days(1)), data("fajr")]


# --- an unexpected error ----------------------------------------------------------------------


@pytest.mark.parametrize("broken", [OWNER_ID, STRANGER])
async def test_an_error_of_one_user_does_not_stop_the_prayers_of_others(
    factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    broken: int,
) -> None:
    await switch_on_stranger(factory)
    caplog.set_level(logging.DEBUG, logger="app")
    found = broken_for(jobs.due_prayer_reminders, await owner(factory, broken))
    monkeypatch.setattr(jobs, "due_prayer_reminders", found)

    [message] = await Chat(factory).at("15:35")

    assert message.chat_id == ({OWNER_ID, STRANGER} - {broken}).pop()
    check_log(caplog)


async def test_an_error_of_one_prayer_does_not_stop_the_next(
    factory: Factory, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await set_to(factory, preferences.jamaat_at_start, "fajr")
    caplog.set_level(logging.DEBUG, logger="app")
    render = jobs.render_prayer_reminder

    def broken(reminder: Any, zone: str) -> str:
        if reminder.prayer == "isha":
            raise RuntimeError(SECRET)
        return render(reminder, zone)

    with monkeypatch.context() as patch:
        patch.setattr(jobs, "render_prayer_reminder", broken)
        assert came(await Chat(factory).at("06:01")) == [data("fajr")]
    check_log(caplog)

    # It was not noted as sent, so the next run tries it again.
    assert came(await Chat(factory).at("06:02")) == [data("isha", TODAY - days(1))]


async def test_an_error_after_the_message_stops_no_other(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The database may fail when the sent reminder is noted."""
    await switch_on_stranger(factory)
    note = broken_for(jobs.note_prayer_message, await owner(factory))
    monkeypatch.setattr(jobs, "note_prayer_message", note)
    chat = Chat(factory)

    await send_prayer_reminders(chat.harness.bot, factory, clock=FixedClock(at("15:35")))

    assert {message.chat_id for message in chat.harness.sent()} == {OWNER_ID, STRANGER}


# --- the same in the reminders of tasks -------------------------------------------------------


async def add_task(factory: Factory, telegram_id: int, title: str) -> int:
    user_id = await owner(factory, telegram_id)
    async with UnitOfWork(factory, user_id, clock=FixedClock(TASK_NOW)) as uow:
        category = (await uow.categories.list_all())[0]
        await create_task(
            uow,
            CreateTaskData(
                title=title,
                due_at=TASK_DUE,
                due_has_time=True,
                category_id=category.id,
                remind_at=[TASK_REMINDER],
            ),
        )
        await uow.commit()
    return user_id


async def task_messages(factory: Factory) -> list[Any]:
    harness = Chat(factory).harness
    await send_due_reminders(harness.bot, factory, clock=FixedClock(TASK_REMINDER))
    return harness.sent()


@pytest.mark.parametrize("broken", [OWNER_ID, STRANGER])
async def test_an_error_of_one_user_does_not_stop_the_tasks_of_others(
    session_factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    broken: int,
) -> None:
    for telegram_id in (OWNER_ID, STRANGER):
        await add_task(session_factory, telegram_id, "Отчёт")
    caplog.set_level(logging.DEBUG, logger="app")
    found = broken_for(jobs.due_reminders, await owner(session_factory, broken))
    monkeypatch.setattr(jobs, "due_reminders", found)

    [message] = await task_messages(session_factory)

    assert message.chat_id == ({OWNER_ID, STRANGER} - {broken}).pop()
    check_log(caplog)


async def test_an_error_of_one_task_does_not_stop_the_next(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    for title in ("Первая", "Вторая"):
        await add_task(session_factory, OWNER_ID, title)
    caplog.set_level(logging.DEBUG, logger="app")
    render = jobs.render_task_card

    def broken(task: Any, **options: Any) -> str:
        if task.title == "Первая":
            raise RuntimeError(SECRET)
        return render(task, **options)

    with monkeypatch.context() as patch:
        patch.setattr(jobs, "render_task_card", broken)
        [message] = await task_messages(session_factory)
        assert "Вторая" in message.text
    check_log(caplog)

    [message] = await task_messages(session_factory)
    assert "Первая" in message.text
