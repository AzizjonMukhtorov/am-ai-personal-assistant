"""F-36: a question about tasks is answered with a list and its buttons.

`execute_calls` runs `search_tasks` and returns a `TaskList`; the bot shows it as
one message, numbered, with «Выполнено / На завтра» per open task. A press acts on
its task only: its row becomes «Отменить», the other rows stay. «На завтра» changes
the date and keeps the time.
"""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from aiogram.methods import AnswerCallbackQuery, EditMessageReplyMarkup, SendMessage
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.prompts import SYSTEM_PROMPT
from app.config import TASK_LIST_LIMIT
from app.db.models import ActionLog, DialogMessage, Task, TaskStatus
from app.services.assistant import execute_calls
from app.services.clock import FixedClock
from app.services.errors import NotFound
from app.services.results import Result, TaskList
from app.services.tasks.service import move_to_tomorrow
from app.services.undo.service import undo
from app.services.uow import UnitOfWork
from tests.test_search import stranger_id
from tests.test_search_tasks import add
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    DUSHANBE,
    NOW,
    FakeAI,
    Harness,
    call,
    callback_data,
    calls_reply,
    create,
    migrated,
    owner_id,
    session_factory,
)
from tests.test_whitelist import OWNER_ID

Factory = async_sessionmaker[AsyncSession]


async def load(factory: Factory, task_id: int) -> Task:
    async with factory() as session:
        return (await session.scalars(select(Task).where(Task.id == task_id))).one()


async def log_count(factory: Factory) -> int:
    async with factory() as session:
        return await session.scalar(select(func.count()).select_from(ActionLog)) or 0


async def move(factory: Factory, task_id: int, *, now: datetime = NOW) -> Result:
    user_id = await owner_id(factory)
    async with UnitOfWork(factory, user_id, clock=FixedClock(now)) as uow:
        result = await move_to_tomorrow(uow, task_id)
        await uow.commit()
    return result


async def ask(factory: Factory, *calls: Any) -> Harness:
    harness = Harness(factory, FakeAI(calls_reply(*calls)))
    await harness.say("что у меня?")
    return harness


async def press(harness: Harness, message: SendMessage, data: str) -> None:
    """Press a button under a sent message, whose keyboard Telegram sends back."""
    assert isinstance(message.reply_markup, InlineKeyboardMarkup)
    await harness.dispatcher.feed_raw_update(
        harness.bot,
        {
            "update_id": 1000 + len(harness.telegram.requests),
            "callback_query": {
                "id": "cb",
                "from": {"id": OWNER_ID, "is_bot": False, "first_name": "Test"},
                "chat_instance": "ci-1",
                "data": data,
                "message": {
                    "message_id": 1,
                    "date": 1_700_000_000,
                    "chat": {"id": OWNER_ID, "type": "private"},
                    "from": {"id": 1, "is_bot": True, "first_name": "Bot"},
                    "text": "list",
                    "reply_markup": message.reply_markup.model_dump(exclude_none=True),
                },
            },
        },
    )


def last_keyboard(harness: Harness) -> list[list[str]]:
    """Callback data by row after the last keyboard edit."""
    edits = [r for r in harness.telegram.requests if isinstance(r, EditMessageReplyMarkup)]
    markup = edits[-1].reply_markup
    if markup is None:
        return []
    return [[button.callback_data or "" for button in row] for row in markup.inline_keyboard]


def toasts(harness: Harness) -> list[str]:
    return [r.text or "" for r in harness.telegram.requests if isinstance(r, AnswerCallbackQuery)]


# --- execute_calls ----------------------------------------------------------------------------


async def test_search_call_returns_the_found_tasks(
    session_factory: Factory,  # noqa: F811
) -> None:
    overdue = await add(session_factory, "Просрочена", due="2026-03-05")
    done = await add(session_factory, "Сделана", due="2026-03-05T10:00", status=TaskStatus.DONE)
    ahead = await add(session_factory, "Впереди", due="2026-03-09T15:00")
    user_id = await owner_id(session_factory)

    async with UnitOfWork(session_factory, user_id, clock=FixedClock(NOW)) as uow:
        [outcome] = await execute_calls(uow, [call("search_tasks")])

    assert outcome.error is None
    assert isinstance(outcome.result, TaskList)
    assert [(t.id, t.overdue) for t in outcome.result.tasks] == [
        (done, False),
        (overdue, True),
        (ahead, False),
    ]
    assert outcome.result.has_more is False


async def test_list_is_capped_and_says_there_is_more(
    session_factory: Factory,  # noqa: F811
) -> None:
    for number in range(TASK_LIST_LIMIT + 1):
        await add(session_factory, f"Дело {number}")
    user_id = await owner_id(session_factory)

    async with UnitOfWork(session_factory, user_id) as uow:
        [most, exact, few] = await execute_calls(
            uow,
            [
                call("search_tasks", limit=100),
                call("search_tasks", keywords="дело 1"),
                call("search_tasks", limit=2),
            ],
        )

    assert isinstance(most.result, TaskList)
    assert (len(most.result.tasks), most.result.has_more) == (TASK_LIST_LIMIT, True)
    assert isinstance(exact.result, TaskList)
    assert (len(exact.result.tasks), exact.result.has_more) == (1, False)
    assert isinstance(few.result, TaskList)
    assert (len(few.result.tasks), few.result.has_more) == (2, True)


# --- the list in the bot ----------------------------------------------------------------------


async def test_list_shows_due_dates_status_and_buttons(
    session_factory: Factory,  # noqa: F811
) -> None:
    late = await add(session_factory, "Сдать <отчёт>", due="2026-03-05")
    done = await add(session_factory, "Созвон", due="2026-03-09T15:00", status=TaskStatus.DONE)
    undated = await add(session_factory, "Купить хлеб", status=TaskStatus.IN_PROGRESS)

    harness = await ask(session_factory, call("search_tasks"))

    [message] = harness.sent()
    assert message.parse_mode == "HTML"
    text = message.text
    assert text.index("1. ") < text.index("2. ") < text.index("3. ")
    first, second, third = text[text.index("1. ") :].split("\n\n")
    assert "Сдать &lt;отчёт&gt;" in first
    assert "5 марта 2026" in first
    assert "просрочено" in first
    assert "Созвон" in second
    assert "9 марта 2026, 15:00" in second
    assert "выполнена" in second
    assert "Купить хлеб" in third
    assert "без срока" in third
    assert "в работе" in third
    # A closed task has nothing to complete or move.
    assert isinstance(message.reply_markup, InlineKeyboardMarkup)
    rows = message.reply_markup.inline_keyboard
    assert [[b.callback_data for b in row] for row in rows] == [
        [f"done:{late}", f"move:{late}:tomorrow"],
        [f"done:{undated}", f"move:{undated}:tomorrow"],
    ]
    assert [b.text for b in rows[0]] == ["1. Выполнено", "1. На завтра"]
    assert [b.text for b in rows[1]] == ["3. Выполнено", "3. На завтра"]
    assert not any(str(done) in data.split(":")[1:2] for data in callback_data(message))


async def test_list_of_closed_tasks_has_no_buttons(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add(session_factory, "Созвон", status=TaskStatus.DONE)

    harness = await ask(session_factory, call("search_tasks"))

    [message] = harness.sent()
    assert callback_data(message) == []


async def test_nothing_found_is_said_plainly(session_factory: Factory) -> None:  # noqa: F811
    harness = await ask(session_factory, call("search_tasks", keywords="юпитер"))

    [message] = harness.sent()
    assert "ничего не наш" in message.text.lower()
    assert callback_data(message) == []


async def test_longest_list_fits_one_telegram_message(
    session_factory: Factory,  # noqa: F811
) -> None:
    for number in range(TASK_LIST_LIMIT + 1):
        await add(
            session_factory,
            f"{number} " + "я" * 500,
            due="2026-03-04T15:00",
            status=TaskStatus.IN_PROGRESS,
        )

    harness = await ask(session_factory, call("search_tasks"))

    [message] = harness.sent()
    assert len(message.text) <= 4096
    assert f"{TASK_LIST_LIMIT}. " in message.text
    assert f"первые {TASK_LIST_LIMIT}" in message.text
    assert len(callback_data(message)) == TASK_LIST_LIMIT * 2


async def test_unknown_project_is_named_as_the_reason(
    session_factory: Factory,  # noqa: F811
) -> None:
    harness = await ask(session_factory, call("search_tasks", projects=["Юпитер"]))

    [message] = harness.sent()
    assert "найти задачи: не знаю такой проект" in message.text


async def test_search_runs_next_to_other_calls(session_factory: Factory) -> None:  # noqa: F811
    harness = await ask(session_factory, create("Купить хлеб"), call("search_tasks"))

    texts = [message.text for message in harness.sent()]
    assert len(harness.cards()) == 1
    assert any("1. " in text and "Купить хлеб" in text for text in texts)


async def test_found_tasks_are_remembered_with_ids(
    session_factory: Factory,  # noqa: F811
) -> None:
    first = await add(session_factory, "Отчёт", due="2026-03-09")
    second = await add(session_factory, "Хлеб")

    await ask(session_factory, call("search_tasks"), call("search_tasks", keywords="юпитер"))

    async with session_factory() as session:
        saved = await session.scalar(
            select(DialogMessage.content).where(DialogMessage.role == "tool")
        )
    assert saved is not None
    found, nothing = saved.split("\n")
    assert found.startswith("search_tasks: ")
    assert found.index(f"#{first} «Отчёт»") < found.index(f"#{second} «Хлеб»")
    assert nothing == "search_tasks: ничего не найдено"


def test_prompt_sends_questions_about_tasks_to_search() -> None:
    assert "search_tasks" in SYSTEM_PROMPT


# --- «На завтра» ------------------------------------------------------------------------------


async def test_move_keeps_the_time_and_changes_the_date(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await add(session_factory, "Созвон", due="2026-03-02T15:00")

    result = await move(session_factory, task_id)

    task = await load(session_factory, task_id)
    assert task.due_at == datetime(2026, 3, 7, 15, 0, tzinfo=DUSHANBE)
    assert task.due_has_time is True
    assert result.ok and result.entity_ids == [task_id]
    assert result.action_log_id is not None


@pytest.mark.parametrize("due", ["2026-03-06", "2026-03-20", None])
async def test_move_without_time_is_the_whole_day(
    session_factory: Factory,  # noqa: F811
    due: str | None,
) -> None:
    task_id = await add(session_factory, "Отчёт", due=due)

    await move(session_factory, task_id)

    task = await load(session_factory, task_id)
    assert task.due_at == datetime(2026, 3, 7, 23, 59, 59, tzinfo=DUSHANBE)
    assert task.due_has_time is False


async def test_tomorrow_is_counted_in_the_users_time_zone(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await add(session_factory, "Созвон", due="2026-03-06T15:00")

    # 21:00 UTC on the 6th is already the 7th in Dushanbe.
    await move(session_factory, task_id, now=datetime(2026, 3, 6, 21, 0, tzinfo=UTC))

    task = await load(session_factory, task_id)
    assert task.due_at == datetime(2026, 3, 8, 15, 0, tzinfo=DUSHANBE)


async def test_second_move_changes_nothing(session_factory: Factory) -> None:  # noqa: F811
    task_id = await add(session_factory, "Созвон", due="2026-03-06T15:00")
    await move(session_factory, task_id)
    logged = await log_count(session_factory)

    result = await move(session_factory, task_id)

    assert result.ok and result.action_log_id is None
    assert await log_count(session_factory) == logged


@pytest.mark.parametrize("status", [TaskStatus.DONE, TaskStatus.CANCELLED])
async def test_closed_task_is_not_moved(
    session_factory: Factory,  # noqa: F811
    status: TaskStatus,
) -> None:
    task_id = await add(session_factory, "Созвон", due="2026-03-06T15:00", status=status)

    result = await move(session_factory, task_id)

    assert result.action_log_id is None
    task = await load(session_factory, task_id)
    assert task.due_at == datetime(2026, 3, 6, 15, 0, tzinfo=DUSHANBE)


async def test_foreign_and_archived_tasks_are_not_found(
    session_factory: Factory,  # noqa: F811
) -> None:
    foreign = await add(session_factory, "Чужая", user_id=await stranger_id(session_factory))
    archived = await add(session_factory, "Архив", archived=True)

    for task_id in (foreign, archived, 999_999, 2**70):
        with pytest.raises(NotFound):
            await move(session_factory, task_id)


async def test_move_can_be_undone(session_factory: Factory) -> None:  # noqa: F811
    task_id = await add(session_factory, "Созвон", due="2026-03-02T15:00")
    result = await move(session_factory, task_id)
    assert result.action_log_id is not None

    async with UnitOfWork(session_factory, await owner_id(session_factory)) as uow:
        await undo(uow, result.action_log_id)
        await uow.commit()

    task = await load(session_factory, task_id)
    assert task.due_at == datetime(2026, 3, 2, 15, 0, tzinfo=DUSHANBE)


# --- pressing the buttons ---------------------------------------------------------------------


async def test_move_button_moves_the_task_and_offers_undo(
    session_factory: Factory,  # noqa: F811
) -> None:
    first = await add(session_factory, "Созвон", due="2026-03-05T15:00")
    second = await add(session_factory, "Отчёт", due="2026-03-05")
    harness = await ask(session_factory, call("search_tasks"))
    [message] = harness.sent()

    await press(harness, message, f"move:{first}:tomorrow")

    task = await load(session_factory, first)
    assert task.due_at is not None
    local = task.due_at.astimezone(DUSHANBE)
    assert local.date() == datetime.now(DUSHANBE).date() + timedelta(days=1)
    assert (local.hour, local.minute) == (15, 0)
    assert "завтра" in toasts(harness)[-1].lower()
    [undo_row, other_row] = last_keyboard(harness)
    assert len(undo_row) == 1 and undo_row[0].startswith("undo:")
    assert other_row == [f"done:{second}", f"move:{second}:tomorrow"]


async def test_done_button_keeps_the_other_rows(
    session_factory: Factory,  # noqa: F811
) -> None:
    first = await add(session_factory, "Созвон", due="2026-03-05T15:00")
    second = await add(session_factory, "Отчёт", due="2026-03-05")
    harness = await ask(session_factory, call("search_tasks"))
    [message] = harness.sent()

    await press(harness, message, f"done:{second}")

    assert (await load(session_factory, second)).status == TaskStatus.DONE
    assert (await load(session_factory, first)).status == TaskStatus.TODO
    [other_row, undo_row] = last_keyboard(harness)
    assert other_row == [f"done:{first}", f"move:{first}:tomorrow"]
    assert len(undo_row) == 1 and undo_row[0].startswith("undo:")
    edits = [r for r in harness.telegram.requests if isinstance(r, EditMessageReplyMarkup)]
    assert edits[-1].reply_markup is not None
    assert edits[-1].reply_markup.inline_keyboard[1][0].text == "2. Отменить"


@pytest.mark.parametrize(
    "data", ["move:", "move:abc:tomorrow", "move:1", "move:1:yesterday", "move:1:tomorrow:x"]
)
async def test_malformed_move_data_changes_nothing(
    session_factory: Factory,  # noqa: F811
    data: str,
) -> None:
    await add(session_factory, "Созвон", due="2026-03-05T15:00")
    harness = await ask(session_factory, call("search_tasks"))
    logged = await log_count(session_factory)

    await press(harness, harness.sent()[0], data)

    assert await log_count(session_factory) == logged
    assert len(toasts(harness)) == 1


async def test_move_of_a_missing_task_is_answered(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add(session_factory, "Созвон")
    harness = await ask(session_factory, call("search_tasks"))

    await press(harness, harness.sent()[0], "move:999999:tomorrow")

    assert "не найден" in toasts(harness)[-1].lower()
