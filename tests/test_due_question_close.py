"""F-25 (ADR-020): the question about a due date is open for the next message only.

Any message the model answered closes it (`tasks.due_question_closed_at`), whether
it named the date, declined or was about something else; a new dateless task may
open a new one in the same message. A failed model call leaves it open. Undo does
not reopen it. The service hands the bot the asked task's ID and title at once.
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import UNAVAILABLE_MESSAGE, AIReply
from app.db.models import Task
from app.services.assistant import execute_calls
from app.services.context import AwaitingDue, build_ai_context
from app.services.due_question import ask_due_question, close_due_question
from app.services.users import get_or_create_user
from tests.test_due_question import questions, set_asked, system_prompt
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    NOW,
    FakeAI,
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
from tests.test_unknown_project import ProjectHarness
from tests.test_whitelist import STRANGER_ID


async def asked_task(
    factory: async_sessionmaker[AsyncSession], harness: ProjectHarness, ai: FakeAI
) -> Task:
    ai.reply = calls_reply(create("Купить молоко"))
    await harness.say("купить молоко")
    [task] = [task for task in await all_tasks(factory) if task.title == "Купить молоко"]
    return task


# --- the bot ------------------------------------------------------------------------------------


async def test_declined_question_is_closed(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    ai = FakeAI(calls_reply())
    harness = ProjectHarness(session_factory, ai)
    task = await asked_task(session_factory, harness, ai)

    ai.reply = AIReply(ok=True, provider="groq", text="Хорошо, без срока.")
    await harness.say("пока без срока")
    await harness.say("к пятнице")

    assert f"#{task.id}" in system_prompt(ai, -2)
    assert f"#{task.id}" not in system_prompt(ai)
    [task] = await all_tasks(session_factory)
    assert task.due_question_closed_at is not None


async def test_unrelated_message_closes_the_question(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    ai = FakeAI(calls_reply())
    harness = ProjectHarness(session_factory, ai)
    task = await asked_task(session_factory, harness, ai)

    ai.reply = calls_reply(create("Отчёт", due=tomorrow_local()))
    await harness.say("отчёт до завтра")
    ai.reply = calls_reply()
    await harness.say("к пятнице")

    assert f"#{task.id}" not in system_prompt(ai)
    assert len(questions(harness)) == 1


async def test_new_question_replaces_the_closed_one(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    ai = FakeAI(calls_reply())
    harness = ProjectHarness(session_factory, ai)
    first = await asked_task(session_factory, harness, ai)

    ai.reply = calls_reply(create("Позвонить маме"))
    await harness.say("позвонить маме")
    [second] = [task for task in await all_tasks(session_factory) if task.id != first.id]
    ai.reply = calls_reply()
    await harness.say("к пятнице")

    prompt = system_prompt(ai)
    assert f"#{second.id}" in prompt
    assert f"#{first.id}" not in prompt
    assert len(questions(harness)) == 2


async def test_failed_model_call_keeps_the_question_open(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    ai = FakeAI(calls_reply())
    harness = ProjectHarness(session_factory, ai)
    task = await asked_task(session_factory, harness, ai)

    ai.reply = AIReply(ok=False, error=UNAVAILABLE_MESSAGE)
    await harness.say("к пятнице")
    ai.reply = calls_reply()
    await harness.say("к пятнице")

    assert f"#{task.id}" in system_prompt(ai)


async def test_undo_of_the_answer_does_not_reopen_the_question(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    ai = FakeAI(calls_reply())
    harness = ProjectHarness(session_factory, ai)
    task = await asked_task(session_factory, harness, ai)
    ai.reply = calls_reply(
        call("update_task", task_ref={"id": task.id}, changes={"due": tomorrow_local()})
    )
    await harness.say("к завтра")

    await harness.press(harness.button("undo:", harness.cards()[-1]))
    ai.reply = calls_reply()
    await harness.say("к пятнице")

    [task] = await all_tasks(session_factory)
    assert task.due_at is None
    assert task.due_question_closed_at is not None
    assert f"#{task.id}" not in system_prompt(ai)


# --- the service --------------------------------------------------------------------------------


async def test_ask_due_question_returns_id_and_title(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    user_id = await owner_id(session_factory)
    async with uow_for(session_factory, user_id) as uow:
        outcomes = await execute_calls(uow, [create("Без срока")])
        asked = await ask_due_question(uow, outcomes)
        await uow.commit()

    [task] = await all_tasks(session_factory)
    assert asked == AwaitingDue(task_id=task.id, title="Без срока")
    assert task.due_asked_at == NOW
    assert task.due_question_closed_at is None


async def test_close_due_question_removes_it_from_context(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    task_id = await make_task(session_factory, "Купить молоко")
    await set_asked(session_factory, task_id, NOW - timedelta(minutes=1))
    user_id = await owner_id(session_factory)

    async with uow_for(session_factory, user_id) as uow:
        await close_due_question(uow, task_id)
        await uow.commit()
    async with uow_for(session_factory, user_id) as uow:
        context = await build_ai_context(uow)

    assert context.awaiting_due is None
    [task] = await all_tasks(session_factory)
    assert task.due_question_closed_at == NOW


async def test_closing_keeps_updated_at(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    task_id = await make_task(session_factory, "Купить молоко")
    before = datetime(2026, 1, 1, tzinfo=UTC)
    async with session_factory() as session:
        await session.execute(update(Task).where(Task.id == task_id).values(updated_at=before))
        await session.commit()

    async with uow_for(session_factory, await owner_id(session_factory)) as uow:
        await close_due_question(uow, task_id)
        await uow.commit()

    [task] = await all_tasks(session_factory)
    assert task.updated_at == before


async def test_stranger_cannot_close_a_foreign_question(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    task_id = await make_task(session_factory, "Чужая")
    await set_asked(session_factory, task_id, NOW - timedelta(minutes=1))
    async with session_factory() as session:
        stranger = await get_or_create_user(session, telegram_id=STRANGER_ID)

    async with uow_for(session_factory, stranger.id) as uow:
        await close_due_question(uow, task_id)
        await uow.commit()

    [task] = await all_tasks(session_factory)
    assert task.due_question_closed_at is None
