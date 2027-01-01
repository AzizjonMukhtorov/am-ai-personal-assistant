"""F-25: a task without a due date is saved at once and the bot asks once for the date.

The question is marked on the task (`tasks.due_asked_at`). While it is open, the
AI context names the task, so the model turns the answer into `update_task` for
it. A task is asked about once; a message with several dateless tasks asks nothing.
"""

from datetime import UTC, datetime, timedelta

from aiogram.methods import SendMessage
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.prompts import build_messages, render_context
from app.bot import texts
from app.config import DUE_QUESTION_WINDOW_MINUTES
from app.db.models import Task, TaskStatus
from app.services.assistant import execute_calls
from app.services.context import AIContext, AwaitingDue, build_ai_context
from app.services.due_question import ask_due
from app.services.users import get_or_create_user
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    NOW,
    FakeAI,
    Harness,
    all_tasks,
    call,
    calls_reply,
    create,
    make_task,
    migrated,
    owner_id,
    session_factory,
    tomorrow_local,
    uow_for,
)
from tests.test_whitelist import STRANGER_ID

QUESTION = "к какому сроку?"
BIDI_OVERRIDE = "\u202e"


def questions(harness: Harness) -> list[SendMessage]:
    return [m for m in harness.sent() if QUESTION in m.text.lower()]


def system_prompt(ai: FakeAI, request: int = -1) -> str:
    return str(ai.requests[request][0][0]["content"])


async def set_asked(
    factory: async_sessionmaker[AsyncSession], task_id: int, asked_at: datetime
) -> None:
    async with factory() as session:
        await session.execute(update(Task).where(Task.id == task_id).values(due_asked_at=asked_at))
        await session.commit()


# --- the bot ------------------------------------------------------------------------------------


async def test_task_without_due_is_saved_and_bot_asks_for_due(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness = Harness(session_factory, FakeAI(calls_reply(create("Купить молоко"))))

    await harness.say("купить молоко")

    [task] = await all_tasks(session_factory)
    assert task.title == "Купить молоко"
    assert task.due_at is None
    assert task.due_asked_at is not None
    assert len(harness.cards()) == 1
    [question] = questions(harness)
    assert "Купить молоко" in question.text
    assert harness.sent()[-1] == question


async def test_task_with_due_gets_no_question(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness = Harness(session_factory, FakeAI(calls_reply(create("Отчёт", due=tomorrow_local()))))

    await harness.say("отчёт до завтра")

    [task] = await all_tasks(session_factory)
    assert task.due_asked_at is None
    assert questions(harness) == []


async def test_answer_goes_to_the_asked_task(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    other = await make_task(session_factory, "Другая задача")
    ai = FakeAI(calls_reply(create("Купить молоко")))
    harness = Harness(session_factory, ai)
    await harness.say("купить молоко")
    asked = next(task for task in await all_tasks(session_factory) if task.id != other)

    day = tomorrow_local()
    ai.reply = calls_reply(call("update_task", task_ref={"id": asked.id}, changes={"due": day}))
    await harness.say("к завтра")

    prompt = system_prompt(ai)
    assert f"#{asked.id}" in prompt
    assert "Купить молоко" in prompt
    tasks = {task.id: task for task in await all_tasks(session_factory)}
    assert tasks[asked.id].due_at is not None
    assert tasks[asked.id].due_has_time is False
    assert tasks[other].due_at is None
    assert len(questions(harness)) == 1


async def test_answered_question_leaves_the_context(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    ai = FakeAI(calls_reply(create("Купить молоко")))
    harness = Harness(session_factory, ai)
    await harness.say("купить молоко")
    [task] = await all_tasks(session_factory)
    ai.reply = calls_reply(
        call("update_task", task_ref={"id": task.id}, changes={"due": tomorrow_local()})
    )
    await harness.say("к завтра")

    ai.reply = calls_reply()
    await harness.say("спасибо")

    assert f"#{task.id}" not in system_prompt(ai)


async def test_bot_does_not_ask_twice_about_the_same_task(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    ai = FakeAI(calls_reply(create("Купить молоко")))
    harness = Harness(session_factory, ai)
    await harness.say("купить молоко")
    [task] = await all_tasks(session_factory)

    ai.reply = calls_reply(
        call("update_task", task_ref={"id": task.id}, changes={"title": "Купить молоко 2 л"})
    )
    await harness.say("не знаю, просто 2 литра")
    ai.reply = calls_reply()
    await harness.say("пока без срока")

    [task] = await all_tasks(session_factory)
    assert task.due_at is None
    assert len(questions(harness)) == 1


async def test_several_tasks_without_due_get_no_question(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness = Harness(
        session_factory, FakeAI(calls_reply(create("Купить хлеб"), create("Позвонить маме")))
    )

    await harness.say("купить хлеб и позвонить маме")

    [message] = harness.sent()
    assert "Купить хлеб" in message.text and "Позвонить маме" in message.text
    assert questions(harness) == []
    assert all(task.due_asked_at is None for task in await all_tasks(session_factory))


async def test_one_dateless_task_among_dated_ones_is_asked_about(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness = Harness(
        session_factory,
        FakeAI(calls_reply(create("Отчёт", due=tomorrow_local()), create("Купить хлеб"))),
    )

    await harness.say("отчёт до завтра и купить хлеб")

    [question] = questions(harness)
    assert "Купить хлеб" in question.text
    assert "Отчёт" not in question.text


async def test_question_escapes_the_title(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness = Harness(session_factory, FakeAI(calls_reply(create("<b>жирно</b>"))))

    await harness.say("жирно")

    [question] = questions(harness)
    assert "<b>жирно</b>" not in question.text
    assert "&lt;b&gt;" in question.text


async def test_update_without_due_asks_nothing(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    task_id = await make_task(session_factory, "Старая")
    harness = Harness(
        session_factory,
        FakeAI(
            calls_reply(call("update_task", task_ref={"id": task_id}, changes={"title": "Новая"}))
        ),
    )

    await harness.say("переименуй")

    assert questions(harness) == []


async def test_failed_create_asks_nothing(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness = Harness(session_factory, FakeAI(calls_reply(create("Плохая", priority="urgent"))))

    await harness.say("плохая")

    assert await all_tasks(session_factory) == []
    assert questions(harness) == []


# --- the service: ask_due ----------------------------------------------------------------------


async def test_ask_due_marks_the_task_and_returns_its_id(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    user_id = await owner_id(session_factory)
    async with uow_for(session_factory, user_id) as uow:
        outcomes = await execute_calls(uow, [create("Без срока")])
        asked = await ask_due(uow, outcomes)
        await uow.commit()

    [task] = await all_tasks(session_factory)
    assert asked == task.id
    assert task.due_asked_at == NOW


async def test_ask_due_skips_a_task_already_asked_about(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    user_id = await owner_id(session_factory)
    async with uow_for(session_factory, user_id) as uow:
        outcomes = await execute_calls(uow, [create("Без срока")])
        assert await ask_due(uow, outcomes) is not None
        assert await ask_due(uow, outcomes) is None
        await uow.commit()


# --- the context and the prompt ----------------------------------------------------------------


async def test_context_names_the_open_question(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    task_id = await make_task(session_factory, "Купить молоко")
    await set_asked(session_factory, task_id, NOW - timedelta(minutes=5))

    async with uow_for(session_factory, await owner_id(session_factory)) as uow:
        context = await build_ai_context(uow)

    assert context.awaiting_due == AwaitingDue(task_id=task_id, title="Купить молоко")


async def test_context_has_no_question_without_one(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    await make_task(session_factory, "Купить молоко")

    async with uow_for(session_factory, await owner_id(session_factory)) as uow:
        context = await build_ai_context(uow)

    assert context.awaiting_due is None


async def test_question_expires_after_the_window(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    task_id = await make_task(session_factory, "Купить молоко")
    old = NOW - timedelta(minutes=DUE_QUESTION_WINDOW_MINUTES + 1)
    await set_asked(session_factory, task_id, old)

    async with uow_for(session_factory, await owner_id(session_factory)) as uow:
        context = await build_ai_context(uow)

    assert context.awaiting_due is None


async def test_latest_question_wins(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    first = await make_task(session_factory, "Первая")
    second = await make_task(session_factory, "Вторая")
    await set_asked(session_factory, first, NOW - timedelta(minutes=10))
    await set_asked(session_factory, second, NOW - timedelta(minutes=2))

    async with uow_for(session_factory, await owner_id(session_factory)) as uow:
        context = await build_ai_context(uow)

    assert context.awaiting_due == AwaitingDue(task_id=second, title="Вторая")


async def test_closed_or_archived_task_is_not_awaited(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    done = await make_task(session_factory, "Сделано")
    archived = await make_task(session_factory, "Убрана")
    for task_id in (done, archived):
        await set_asked(session_factory, task_id, NOW - timedelta(minutes=1))
    async with session_factory() as session:
        await session.execute(update(Task).where(Task.id == done).values(status=TaskStatus.DONE))
        await session.execute(update(Task).where(Task.id == archived).values(archived_at=NOW))
        await session.commit()

    async with uow_for(session_factory, await owner_id(session_factory)) as uow:
        context = await build_ai_context(uow)

    assert context.awaiting_due is None


async def test_foreign_question_is_not_in_context(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    task_id = await make_task(session_factory, "Чужая")
    await set_asked(session_factory, task_id, NOW - timedelta(minutes=1))
    async with session_factory() as session:
        stranger = await get_or_create_user(session, telegram_id=STRANGER_ID)

    async with uow_for(session_factory, stranger.id) as uow:
        context = await build_ai_context(uow)

    assert context.awaiting_due is None


def bare_context(awaiting: AwaitingDue | None) -> AIContext:
    return AIContext(
        now=datetime(2026, 3, 6, 14, 30, tzinfo=UTC),
        timezone="UTC",
        projects=(),
        categories=(),
        recipients=(),
        history=(),
        awaiting_due=awaiting,
    )


def test_prompt_names_the_awaited_task_by_id_and_clean_title() -> None:
    rendered = render_context(
        bare_context(AwaitingDue(task_id=42, title="Купить" + "\n" + "молоко" + BIDI_OVERRIDE))
    )

    assert "#42" in rendered
    assert "Купить молоко" in rendered
    assert BIDI_OVERRIDE not in rendered
    assert "update_task" in rendered


def test_prompt_without_question_has_no_such_section() -> None:
    assert "update_task" not in render_context(bare_context(None))


def test_ask_due_text_has_the_question() -> None:
    assert QUESTION in texts.ASK_DUE.format(title="x").lower()


def test_awaited_task_reaches_the_model() -> None:
    messages = build_messages(bare_context(AwaitingDue(task_id=7, title="Молоко")), "к пятнице")

    assert "#7" in messages[0]["content"]
    assert messages[-1] == {"role": "user", "content": "к пятнице"}
