"""«Напомни мне через 10 минут» about a task that already exists: a change of its reminders.

The owner's case of 2026-12-30: the task was marked done by mistake and reopened, then the
reminder was refused with «изменить задачу: неверные данные». Changes had no `reminders`.
"""

import os
from dataclasses import replace
from datetime import datetime
from typing import Any

import httpx
import pytest

from app.ai.client import AIClient
from app.ai.prompts import SYSTEM_PROMPT, build_messages
from app.bot import texts
from app.services.context import AIContext, HistoryMessage
from app.services.errors import InvalidInput
from app.services.tasks.service import complete_task
from app.services.tools import parse_call, tool_definitions
from app.services.undo.service import undo
from tests.phrases import PhraseCase, context_for
from tests.test_reminders import Factory, Phone, done, local, move, planned, run, service
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    DUSHANBE,
    FakeAI,
    Harness,
    all_tasks,
    call,
    calls_reply,
    create,
    make_task,
    migrated,
    session_factory,
)

# NOW is Friday, 2026-03-06, 14:30 in Dushanbe.
SOON = "2026-03-06T14:40"


def change(task_id: int, **changes: Any) -> Any:
    return call("update_task", task_ref={"id": task_id}, changes=changes)


async def new_task(factory: Factory, **arguments: Any) -> int:
    return (await done(factory, create("Снять видео", **arguments))).entity_ids[0]


# --- the reminder is set ----------------------------------------------------------------------


async def test_reopened_task_is_reminded_of(session_factory: Factory) -> None:  # noqa: F811
    task_id = await new_task(session_factory, due="2026-03-06T15:00")
    await done(session_factory, call("complete_task", task_ref={"id": task_id}))
    await done(session_factory, change(task_id, status="todo"))

    await done(session_factory, change(task_id, reminders=[SOON]))

    [task] = await all_tasks(session_factory)
    assert task.due_at == local("2026-03-06T15:00")
    [message] = await Phone(session_factory).at(SOON)
    assert "Снять видео" in message.text


async def test_it_replaces_the_rule_and_the_earlier_wish(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await new_task(session_factory, due="2026-03-06T18:00")

    await done(session_factory, change(task_id, reminders=["2026-03-06T16:00"]))
    assert await planned(session_factory) == [("2026-03-06T16:00", True)]

    await done(session_factory, change(task_id, reminders=["2026-03-06T17:00"]))
    assert await planned(session_factory) == [("2026-03-06T17:00", True)]


async def test_task_without_a_date_stays_without_one(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await new_task(session_factory)

    await done(session_factory, change(task_id, reminders=[SOON]))

    [task] = await all_tasks(session_factory)
    assert task.due_at is None
    assert len(await Phone(session_factory).at(SOON)) == 1


async def test_reminder_named_with_a_new_date_is_not_moved_by_it(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await new_task(
        session_factory, due="2026-03-06T18:00", reminders=["2026-03-06T17:00"]
    )

    await done(
        session_factory,
        change(task_id, due="2026-03-06T20:00", reminders=["2026-03-06T19:00"]),
    )

    assert await planned(session_factory) == [("2026-03-06T19:00", True)]


async def test_again_after_a_sent_one(session_factory: Factory) -> None:  # noqa: F811
    task_id = await new_task(
        session_factory, due="2026-03-06T15:00", reminders=["2026-03-06T14:31"]
    )
    phone = Phone(session_factory)
    assert len(await phone.at("2026-03-06T14:31")) == 1

    await done(session_factory, change(task_id, reminders=[SOON]))

    assert await phone.at("2026-03-06T14:39") == []
    assert len(await phone.at(SOON)) == 1


# --- what the model fills in or gets wrong ----------------------------------------------------


@pytest.mark.parametrize("empty", [[], None])
async def test_empty_list_beside_another_change_is_not_given(
    session_factory: Factory,  # noqa: F811
    empty: Any,
) -> None:
    """Models fill the fields they have nothing for; that must not cost a reminder."""
    task_id = await new_task(
        session_factory, due="2026-03-06T18:00", reminders=["2026-03-06T16:00"]
    )

    await done(session_factory, change(task_id, title="Смонтировать", reminders=empty))

    assert await planned(session_factory) == [("2026-03-06T16:00", True)]


@pytest.mark.parametrize("before", [[], ["2026-03-06T16:00"]])
async def test_empty_list_alone_cancels_the_reminders(
    session_factory: Factory,  # noqa: F811
    before: list[str],
) -> None:
    """«Отмени напоминание»: the task stays, nothing comes; undo brings it back."""
    task_id = await new_task(session_factory, due="2026-03-06T18:00", reminders=before)
    was = await planned(session_factory)

    cancelled = await done(session_factory, change(task_id, reminders=[]))
    assert await planned(session_factory) == []

    await service(session_factory, undo, cancelled.action_log_id)
    assert await planned(session_factory) == was


def test_null_alone_is_no_change() -> None:
    with pytest.raises(InvalidInput):
        parse_call("update_task", {"task_ref": {"id": 1}, "changes": {"reminders": None}})


async def test_past_moment_changes_nothing(session_factory: Factory) -> None:  # noqa: F811
    task_id = await new_task(session_factory, due="2026-03-06T18:00")

    [outcome] = await run(session_factory, change(task_id, reminders=["2026-03-06T10:00"]))

    assert isinstance(outcome.error, InvalidInput)
    assert await planned(session_factory) == [("2026-03-06T17:30", False)]


async def test_closed_task_is_refused_with_the_reason(
    session_factory: Factory,  # noqa: F811
) -> None:
    """A closed task is never reminded of, so «Задача изменена» would be a false promise."""
    task_id = await make_task(session_factory, "Снять видео")
    await service(session_factory, complete_task, task_id)
    moment = datetime.now(DUSHANBE).replace(year=datetime.now(DUSHANBE).year + 1, day=1)
    ai = FakeAI(calls_reply(change(task_id, reminders=[moment.strftime("%Y-%m-%dT%H:%M")])))
    harness = Harness(session_factory, ai)

    await harness.say("напомни мне через год")

    [message] = harness.sent()
    assert texts.REASON_TASK_CLOSED in message.text
    assert texts.REASON_INVALID not in message.text
    assert await planned(session_factory) == []


async def test_task_reopened_by_the_same_call_is_reminded_of(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await new_task(session_factory)
    await done(session_factory, call("complete_task", task_ref={"id": task_id}))

    await done(session_factory, change(task_id, status="todo", reminders=[SOON]))

    assert await planned(session_factory) == [(SOON, True)]


# --- undo and the answer ----------------------------------------------------------------------


@pytest.mark.parametrize("before", [[], ["2026-03-06T16:00"]])
async def test_undo_returns_the_earlier_reminder(
    session_factory: Factory,  # noqa: F811
    before: list[str],
) -> None:
    task_id = await new_task(session_factory, due="2026-03-06T18:00", reminders=before)
    was = await planned(session_factory)
    changed = await done(session_factory, change(task_id, reminders=[SOON]))
    assert await planned(session_factory) == [(SOON, True)]

    await service(session_factory, undo, changed.action_log_id)

    assert await planned(session_factory) == was


async def test_undo_with_a_new_date_returns_both(session_factory: Factory) -> None:  # noqa: F811
    task_id = await new_task(
        session_factory, due="2026-03-06T18:00", reminders=["2026-03-06T17:00"]
    )
    changed = await done(
        session_factory,
        change(task_id, due="2026-03-07T20:00", reminders=["2026-03-07T19:00"]),
    )

    await service(session_factory, undo, changed.action_log_id)

    assert await planned(session_factory) == [("2026-03-06T17:00", True)]


async def test_undo_of_another_change_leaves_the_reminder(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await new_task(session_factory, due="2026-03-06T18:00")
    renamed = await done(session_factory, change(task_id, title="Смонтировать"))
    await done(session_factory, change(task_id, reminders=[SOON]))

    await service(session_factory, undo, renamed.action_log_id)

    assert await planned(session_factory) == [(SOON, True)]


async def test_new_date_later_moves_it(session_factory: Factory) -> None:  # noqa: F811
    task_id = await new_task(session_factory, due="2026-03-06T18:00")
    await done(session_factory, change(task_id, reminders=["2026-03-06T17:00"]))

    await done(session_factory, move(task_id, "2026-03-06T20:00"))

    assert await planned(session_factory) == [("2026-03-06T19:00", True)]


async def test_card_names_the_moment(session_factory: Factory) -> None:  # noqa: F811
    task_id = await make_task(session_factory, "Снять видео")
    year = datetime.now(DUSHANBE).year + 1
    ai = FakeAI(calls_reply(change(task_id, reminders=[f"{year}-01-15T12:41"])))
    harness = Harness(session_factory, ai)

    await harness.say("напомни мне 15 января в 12:41")

    [card] = harness.cards()
    assert "Напомню" in card.text and f"15 января {year}, 12:41" in card.text


async def test_card_says_that_the_reminders_are_off(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await make_task(session_factory, "Снять видео")
    harness = Harness(session_factory, FakeAI(calls_reply(change(task_id, reminders=[]))))

    await harness.say("отмени напоминание про видео")

    [card] = harness.cards()
    assert texts.REMINDERS_OFF in card.text


# --- the model --------------------------------------------------------------------------------


def test_model_is_told_about_the_field() -> None:
    [tool] = [t for t in tool_definitions() if t["function"]["name"] == "update_task"]
    changes = tool["function"]["parameters"]["properties"]["changes"]["properties"]

    assert changes["reminders"]["type"] == "array"
    assert "changes.reminders" in SYSTEM_PROMPT


def owners_case(text: str) -> tuple[AIContext, str]:
    now = datetime(2026, 12, 30, 12, 31, tzinfo=DUSHANBE)
    case = PhraseCase(id="remind_again", text=text, now=now, forwarded=False, expect=())
    history = (
        HistoryMessage(role="user", content="Отметьте снять видео, курсочная как сделана."),
        HistoryMessage(
            role="tool", content="complete_task: Задача выполнена; задачи: #7 «Снять видео курса»"
        ),
        HistoryMessage(role="user", content="Верни обратно."),
        HistoryMessage(
            role="tool", content="update_task: Задача изменена; задачи: #7 «Снять видео курса»"
        ),
    )
    return replace(context_for(case), history=history), text


@pytest.mark.live
@pytest.mark.parametrize(
    "text",
    [
        "Напомню об этой задаче через 10 минут.",  # noqa: RUF001
        "Напомни об этой задаче через 10 минут.",  # noqa: RUF001
    ],
)
async def test_live_owners_phrase(text: str) -> None:
    from app.config import Settings

    try:
        settings = Settings()  # type: ignore[call-arg]
    except Exception:  # noqa: BLE001 - no .env: nothing to run against
        pytest.skip("no settings for the AI providers")
    context, said = owners_case(text)
    async with httpx.AsyncClient(timeout=60) as http:
        ai = AIClient(
            groq_api_key=settings.groq_api_keys,
            gemini_api_key=settings.gemini_api_keys,
            llm_model=os.environ.get("LIVE_LLM_MODEL", settings.llm_model),
            fallback_model=settings.fallback_model,
            http=http,
        )
        reply = await ai.complete(build_messages(context, said), tool_definitions())
    assert reply.ok, reply.error
    [proposed] = reply.tool_calls
    print(reply.provider, proposed)
    assert proposed.name == "update_task"
    assert proposed.arguments["task_ref"] == {"id": 7}
    assert proposed.arguments["changes"] == {"reminders": ["2026-12-30T12:41"]}
