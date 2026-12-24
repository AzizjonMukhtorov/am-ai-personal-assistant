"""F-40 and F-42: reminders are planned with the task, sent in time and follow its changes.

A task with a time is reminded of 30 minutes before (`default_reminder_minutes`), an explicit
«напомни…» replaces that rule. Reminders of closed and deleted tasks are not sent.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import AIReply
from app.ai.prompts import SYSTEM_PROMPT
from app.db.models import Reminder, UserSettings
from app.scheduler.jobs import send_due_reminders
from app.services.assistant import CallOutcome, execute_calls
from app.services.clock import FixedClock
from app.services.errors import InvalidInput
from app.services.pending.service import confirm_pending
from app.services.results import Result
from app.services.tasks.service import complete_task, delete_task, move_to_tomorrow
from app.services.undo.service import undo
from app.services.uow import UnitOfWork
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    DUSHANBE,
    NOW,
    FakeAI,
    Harness,
    all_tasks,
    call,
    callback_data,
    create,
    migrated,
    owner_id,
    session_factory,
)
from tests.test_whitelist import OWNER_ID

# NOW is Friday, 2026-03-06, 14:30 in Dushanbe.
Factory = async_sessionmaker[AsyncSession]


async def run(factory: Factory, *calls: Any) -> list[CallOutcome]:
    async with UnitOfWork(factory, await owner_id(factory), clock=FixedClock(NOW)) as uow:
        outcomes = await execute_calls(uow, list(calls))
        await uow.commit()
    return outcomes


async def done(factory: Factory, *calls: Any) -> Result:
    """Run the calls; the result of the last one, which must succeed."""
    outcome = (await run(factory, *calls))[-1]
    assert isinstance(outcome.result, Result), outcome.error
    return outcome.result


async def service(factory: Factory, function: Any, *arguments: Any) -> Any:
    async with UnitOfWork(factory, await owner_id(factory), clock=FixedClock(NOW)) as uow:
        result = await function(uow, *arguments)
        await uow.commit()
    return result


async def planned(factory: Factory, task_id: int | None = None) -> list[tuple[str, bool]]:
    """Unsent reminders: local time and whether the owner asked for it."""
    query = select(Reminder).where(Reminder.sent_at.is_(None)).order_by(Reminder.remind_at)
    if task_id is not None:
        query = query.where(Reminder.task_id == task_id)
    async with factory() as session:
        return [
            (r.remind_at.astimezone(DUSHANBE).strftime("%Y-%m-%dT%H:%M"), r.is_explicit)
            for r in await session.scalars(query)
        ]


def local(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=DUSHANBE).astimezone(UTC)


class Phone:
    """The owner's chat: what the bot sends when the job runs at the given moment."""

    def __init__(self, factory: Factory) -> None:
        self.factory = factory
        self.harness = Harness(factory, FakeAI(AIReply(ok=False)))

    async def at(self, moment: str) -> list[SendMessage]:
        seen = len(self.harness.sent())
        await send_due_reminders(self.harness.bot, self.factory, clock=FixedClock(local(moment)))
        return self.harness.sent()[seen:]


# --- planning ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("due", "expected"),
    [
        ("2026-03-06T18:00", [("2026-03-06T17:30", False)]),
        # Less than 30 minutes left: at the time itself.
        ("2026-03-06T14:40", [("2026-03-06T14:40", False)]),
        ("2026-03-06T10:00", []),  # already past
        ("2026-03-07", []),  # no time: the morning briefing names it
        (None, []),
    ],
)
async def test_task_with_a_time_gets_a_reminder(
    session_factory: Factory,  # noqa: F811
    due: str | None,
    expected: list[tuple[str, bool]],
) -> None:
    await done(session_factory, create("Созвон", due=due))

    assert await planned(session_factory) == expected


async def test_minutes_come_from_the_settings(session_factory: Factory) -> None:  # noqa: F811
    await owner_id(session_factory)
    async with session_factory() as session:
        await session.execute(update(UserSettings).values(default_reminder_minutes=60))
        await session.commit()

    await done(session_factory, create("Созвон", due="2026-03-06T18:00"))

    assert await planned(session_factory) == [("2026-03-06T17:00", False)]


async def test_explicit_reminder_replaces_the_rule(
    session_factory: Factory,  # noqa: F811
) -> None:
    await done(
        session_factory,
        create("Созвон", due="2026-03-06T18:00", reminders=["2026-03-06T16:00"]),
    )

    assert await planned(session_factory) == [("2026-03-06T16:00", True)]


async def test_reminder_without_a_due_date_sets_it(
    session_factory: Factory,  # noqa: F811
) -> None:
    await done(session_factory, create("Проверить", reminders=["2026-03-06T16:00"]))

    [task] = await all_tasks(session_factory)
    assert task.due_at == local("2026-03-06T16:00") and task.due_has_time
    assert await planned(session_factory) == [("2026-03-06T16:00", True)]


async def test_past_reminder_is_refused(session_factory: Factory) -> None:  # noqa: F811
    [outcome] = await run(session_factory, create("Проверить", reminders=["2026-03-06T10:00"]))

    assert isinstance(outcome.error, InvalidInput)
    assert await all_tasks(session_factory) == []


def test_prompt_tells_how_to_remind() -> None:
    assert "reminders" in SYSTEM_PROMPT


# --- sending ----------------------------------------------------------------------------------


async def test_owner_gets_the_message_in_time_and_once(
    session_factory: Factory,  # noqa: F811
) -> None:
    result = await done(session_factory, create("Созвон: <Алишер>", due="2026-03-06T18:00"))
    phone = Phone(session_factory)

    assert await phone.at("2026-03-06T17:29") == []
    [message] = await phone.at("2026-03-06T17:30")
    assert await phone.at("2026-03-06T17:31") == []

    assert message.chat_id == OWNER_ID
    assert "Напоминание" in message.text and "Созвон: &lt;Алишер&gt;" in message.text
    assert "18:00" in message.text
    assert f"card:{result.entity_ids[0]}:done" in callback_data(message)


async def test_short_downtime_does_not_lose_a_reminder_a_long_one_does(
    session_factory: Factory,  # noqa: F811
) -> None:
    await done(session_factory, create("Первая", due="2026-03-06T18:00"))
    await done(session_factory, create("Вторая", due="2026-03-06T21:00"))
    phone = Phone(session_factory)

    [message] = await phone.at("2026-03-06T20:45")

    assert "Вторая" in message.text


async def test_closed_and_deleted_tasks_are_silent(
    session_factory: Factory,  # noqa: F811
) -> None:
    closed = await done(session_factory, create("Закрытая", due="2026-03-06T18:00"))
    deleted = await done(session_factory, create("Удалённая", due="2026-03-06T18:00"))
    await service(session_factory, complete_task, closed.entity_ids[0])
    question = await service(session_factory, delete_task, deleted.entity_ids[0])
    await service(session_factory, confirm_pending, question.id)

    assert await Phone(session_factory).at("2026-03-06T17:30") == []


class PickyBot:
    """Telegram refuses the messages about one task."""

    def __init__(self, refused: str) -> None:
        self.refused: str | None = refused
        self.texts: list[str] = []

    async def send_message(self, chat_id: int, text: str, **_: Any) -> None:
        if self.refused is not None and self.refused in text:
            raise TelegramBadRequest(SendMessage(chat_id=chat_id, text=text), "refused")
        self.texts.append(text)


async def test_failed_message_is_tried_again_and_stops_no_other(
    session_factory: Factory,  # noqa: F811
) -> None:
    await done(session_factory, create("Первая", due="2026-03-06T18:00"))
    await done(session_factory, create("Вторая", due="2026-03-06T18:00"))
    bot: Any = PickyBot("Первая")
    clock = FixedClock(local("2026-03-06T17:30"))

    await send_due_reminders(bot, session_factory, clock=clock)
    assert len(bot.texts) == 1 and "Вторая" in bot.texts[0]

    bot.refused = None
    clock.at += timedelta(minutes=1)
    await send_due_reminders(bot, session_factory, clock=clock)
    assert len(bot.texts) == 2 and "Первая" in bot.texts[1]


# --- the task changes (F-42) ------------------------------------------------------------------


def move(task_id: int, due: str | None) -> Any:
    return call("update_task", task_ref={"id": task_id}, changes={"due": due})


async def test_new_time_moves_the_reminder(session_factory: Factory) -> None:  # noqa: F811
    task_id = (await done(session_factory, create("Созвон", due="2026-03-06T18:00"))).entity_ids[0]

    await done(session_factory, move(task_id, "2026-03-06T20:00"))

    assert await planned(session_factory) == [("2026-03-06T19:30", False)]


@pytest.mark.parametrize(
    ("remind", "due", "expected"),
    [
        ("2026-03-06T18:00", "2026-03-06T20:00", "2026-03-06T20:00"),
        ("2026-03-06T17:00", "2026-03-06T20:00", "2026-03-06T19:00"),
        ("2026-03-06T17:00", "2026-03-08", "2026-03-08T17:00"),  # only the day is known
    ],
)
async def test_explicit_reminder_keeps_its_distance(
    session_factory: Factory,  # noqa: F811
    remind: str,
    due: str,
    expected: str,
) -> None:
    result = await done(
        session_factory, create("Созвон", due="2026-03-06T18:00", reminders=[remind])
    )

    await done(session_factory, move(result.entity_ids[0], due))

    assert await planned(session_factory) == [(expected, True)]


async def test_other_changes_leave_the_reminder(session_factory: Factory) -> None:  # noqa: F811
    task_id = (await done(session_factory, create("Созвон", due="2026-03-06T18:00"))).entity_ids[0]

    await done(
        session_factory,
        call("update_task", task_ref={"id": task_id}, changes={"title": "Встреча"}),
    )

    assert await planned(session_factory) == [("2026-03-06T17:30", False)]


async def test_cleared_date_drops_the_default_reminder(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = (await done(session_factory, create("Созвон", due="2026-03-06T18:00"))).entity_ids[0]

    await done(session_factory, move(task_id, None))

    assert await planned(session_factory) == []


@pytest.mark.parametrize("reminders", [[], ["2026-03-06T16:00"]])
async def test_undo_of_a_move_returns_the_reminder(
    session_factory: Factory,  # noqa: F811
    reminders: list[str],
) -> None:
    created = await done(
        session_factory, create("Созвон", due="2026-03-06T18:00", reminders=reminders)
    )
    before = await planned(session_factory)
    moved = await service(session_factory, move_to_tomorrow, created.entity_ids[0])
    assert await planned(session_factory) != before

    await service(session_factory, undo, moved.action_log_id)

    assert await planned(session_factory) == before


async def test_undone_completion_is_reminded_of_again(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = (await done(session_factory, create("Созвон", due="2026-03-06T18:00"))).entity_ids[0]
    completed = await service(session_factory, complete_task, task_id)
    await service(session_factory, undo, completed.action_log_id)

    assert len(await Phone(session_factory).at("2026-03-06T17:30")) == 1


@pytest.mark.parametrize(
    ("reminders", "expected"),
    [([], ("2026-03-07T17:30", False)), (["2026-03-06T16:00"], ("2026-03-07T16:00", True))],
)
async def test_next_repeat_has_its_own_reminder(
    session_factory: Factory,  # noqa: F811
    reminders: list[str],
    expected: tuple[str, bool],
) -> None:
    created = await done(
        session_factory,
        create("Зарядка", due="2026-03-06T18:00", recurrence="FREQ=DAILY", reminders=reminders),
    )

    completed = await service(session_factory, complete_task, created.entity_ids[0])

    assert await planned(session_factory, completed.next_task_id) == [expected]
