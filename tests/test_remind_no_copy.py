"""A reminder for a task that is already there makes no copy of it.

The owner's case of 2026-12-30: «напомни в 14:35», the bot asked which one,
the owner named it, and the model proposed `create_task` with the same title and the reminder.
The list then had «Снять видео курса HTML» twice.
"""

import os
from dataclasses import replace
from datetime import datetime
from typing import Any

import httpx
import pytest

from app.ai.client import AIClient
from app.ai.prompts import build_messages
from app.db.models import TaskStatus
from app.services.assistant import Forwarded, execute_calls
from app.services.clock import FixedClock
from app.services.context import HistoryMessage
from app.services.results import Ambiguous
from app.services.tools import tool_definitions
from app.services.undo.service import undo
from app.services.uow import UnitOfWork
from tests.phrases import PhraseCase, context_for
from tests.test_reminders import Factory, done, local, planned, run, service
from tests.test_task_ref import set_status
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    DUSHANBE,
    NOW,
    FakeAI,
    Harness,
    all_tasks,
    calls_reply,
    create,
    make_task,
    migrated,
    owner_id,
    session_factory,
)

# NOW is Friday, 2026-03-06, 14:30 in Dushanbe.
TITLE = "Снять видео курса HTML"
SOON = "2026-03-06T14:35"
LATER = "2026-03-06T16:00"


def remind(title: str = TITLE, at: str = SOON, **arguments: Any) -> Any:
    """The call the model makes for «напомни в …»: the time is the due date too."""
    return create(title, **{"due": at, "reminders": [at], **arguments})


@pytest.mark.parametrize("title", [TITLE, "снять видео курса html."])
@pytest.mark.parametrize("due", [SOON, None])
async def test_existing_task_gets_the_reminder(
    session_factory: Factory,  # noqa: F811
    title: str,
    due: str | None,
) -> None:
    await done(session_factory, create(TITLE, due="2026-03-06T18:00"))

    await done(session_factory, remind(title, due=due))

    [task] = await all_tasks(session_factory)
    assert (task.title, task.due_at) == (TITLE, local("2026-03-06T18:00"))
    assert await planned(session_factory) == [(SOON, True)]


async def test_overdue_task_gets_it_too(session_factory: Factory) -> None:  # noqa: F811
    await done(session_factory, create(TITLE, due="2026-03-06T13:00"))

    await done(session_factory, remind())

    [task] = await all_tasks(session_factory)
    assert task.due_at == local("2026-03-06T13:00")
    assert await planned(session_factory) == [(SOON, True)]


async def test_an_earlier_wish_stays_beside_it(session_factory: Factory) -> None:  # noqa: F811
    """«Напомни в 16 выпить таблетки», later «напомни в 14:35 выпить таблетки»: both come."""
    await done(session_factory, remind("Выпить таблетки", LATER))
    was = await planned(session_factory)

    added = await done(session_factory, remind("Выпить таблетки", SOON))

    assert len(await all_tasks(session_factory)) == 1
    assert await planned(session_factory) == [(SOON, True), (LATER, True)]
    await service(session_factory, undo, added.action_log_id)
    assert await planned(session_factory) == was
    assert len(await all_tasks(session_factory)) == 1


async def test_two_namesakes_are_asked_about(session_factory: Factory) -> None:  # noqa: F811
    first = (await done(session_factory, create(TITLE))).entity_ids[0]
    second = (await done(session_factory, create(TITLE))).entity_ids[0]

    [outcome] = await run(session_factory, remind())

    assert isinstance(outcome.result, Ambiguous) and not outcome.result.similar
    assert {task.id for task in outcome.result.candidates} == {first, second}
    assert len(await all_tasks(session_factory)) == 2


@pytest.mark.parametrize(
    "new",
    [
        create(TITLE),  # no reminder was asked for
        create(TITLE, due=LATER),
        create(TITLE, due="2026-03-07T18:00", reminders=["2026-03-07T17:00"]),  # its own date
        remind(recurrence="FREQ=DAILY"),
        remind(kind="meeting"),
        remind("Снять видео курса CSS"),
        remind("Снять видео"),
    ],
)
async def test_a_new_task_is_still_made(session_factory: Factory, new: Any) -> None:  # noqa: F811
    await done(session_factory, create(TITLE, due="2026-03-06T18:00"))

    await done(session_factory, new)

    assert len(await all_tasks(session_factory)) == 2


async def test_closed_task_is_not_reminded_of(session_factory: Factory) -> None:  # noqa: F811
    closed = (await done(session_factory, create(TITLE))).entity_ids[0]
    await set_status(session_factory, closed, TaskStatus.DONE)

    await done(session_factory, remind())

    assert len(await all_tasks(session_factory)) == 2


async def test_two_reminders_of_one_message_stay_two(
    session_factory: Factory,  # noqa: F811
) -> None:
    await run(session_factory, remind("Выпить таблетки", SOON), remind("Выпить таблетки", LATER))

    assert await planned(session_factory) == [(SOON, True), (LATER, True)]
    assert len(await all_tasks(session_factory)) == 2


async def test_forwarded_text_changes_no_task(session_factory: Factory) -> None:  # noqa: F811
    await done(session_factory, create(TITLE, due="2026-03-06T18:00"))
    async with UnitOfWork(
        session_factory, await owner_id(session_factory), clock=FixedClock(NOW)
    ) as uow:
        await execute_calls(uow, [remind()], forwarded=Forwarded(source_ref=None))
        await uow.commit()

    assert len(await all_tasks(session_factory)) == 2


async def test_the_card_shows_the_task_and_the_moment(
    session_factory: Factory,  # noqa: F811
) -> None:
    await make_task(session_factory, TITLE)
    moment = f"{datetime.now(DUSHANBE).year + 1}-01-15T12:41"
    harness = Harness(session_factory, FakeAI(calls_reply(remind(at=moment))))

    await harness.say(TITLE)

    [card] = harness.cards()
    assert TITLE in card.text and "без срока" in card.text
    assert "Напомню" in card.text and "12:41" in card.text
    assert len(await all_tasks(session_factory)) == 1


@pytest.mark.live
async def test_live_answer_to_which_task() -> None:
    """The model carries on the request it asked about, it does not start a new task."""
    from app.config import Settings

    try:
        settings = Settings()  # type: ignore[call-arg]
    except Exception:  # noqa: BLE001 - no .env: nothing to run against
        pytest.skip("no settings for the AI providers")
    now = datetime(2026, 12, 30, 14, 35, tzinfo=DUSHANBE)
    case = PhraseCase(id="which", text=f"{TITLE}.", now=now, forwarded=False, expect=())
    history = (
        HistoryMessage(role="user", content="Напомню про эту задачу через 5 минут."),
        HistoryMessage(role="assistant", content="Какую именно задачу нужно напомнить?"),
    )
    async with httpx.AsyncClient(timeout=60) as http:
        ai = AIClient(
            groq_api_key=settings.groq_api_keys,
            gemini_api_key=settings.gemini_api_keys,
            llm_model=os.environ.get("LIVE_LLM_MODEL", settings.llm_model),
            fallback_model=settings.fallback_model,
            http=http,
        )
        context = replace(context_for(case), history=history)
        reply = await ai.complete(build_messages(context, case.text), tool_definitions())
    assert reply.ok, reply.error
    [proposed] = reply.tool_calls
    assert proposed.name == "update_task"
    assert proposed.arguments["changes"] == {"reminders": ["2026-12-30T14:40"]}
