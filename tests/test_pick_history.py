"""F-28 + F-29 review: a `pick:` press is remembered in the dialog history.

The message that matched several tasks is remembered as «ждёт выбора кнопкой».
The press then runs the call, and its result is saved as one more `tool`
message, so «сделай её срочной» after the pick can name the picked task by ID.
A press that runs nothing (repeated or expired) adds nothing to the history.
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import AIReply
from app.ai.prompts import HISTORY_TOOL_PREFIX
from app.db.models import PendingAction
from tests.test_dialog_history import stored
from tests.test_search import add_task
from tests.test_task_ref import PickHarness, picked_id, picks
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    FakeAI,
    call,
    calls_reply,
    migrated,
    owner_id,
    session_factory,
)


async def ambiguous(
    factory: async_sessionmaker[AsyncSession], tool: str, **arguments: object
) -> tuple[PickHarness, dict[int, str], int, int]:
    """Two tasks match «отчёт»; the bot has shown a pick button for each."""
    first = await add_task(factory, "Отчёт для Алишера")
    second = await add_task(factory, "Отчёт для банка")
    harness = PickHarness(
        factory, FakeAI(calls_reply(call(tool, task_ref={"query": "отчёт"}, **arguments)))
    )
    await harness.say("закрой отчёт")
    [message] = harness.pick_messages()
    return harness, {picked_id(d): d for d in picks(message)}, first, second


async def next_history(harness: PickHarness) -> list[dict[str, str]]:
    """The history the model sees on the owner's next message."""
    harness.ai.reply = AIReply(ok=True, provider="groq", text="Хорошо")
    await harness.say("сделай её срочной")
    messages, _ = harness.ai.requests[-1]
    return messages[1:-1]


def tool_lines(history: list[dict[str, str]]) -> list[str]:
    return [
        m["content"]
        for m in history
        if m["role"] == "assistant" and m["content"].startswith(HISTORY_TOOL_PREFIX)
    ]


async def test_picked_task_is_named_in_the_next_message_history(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness, data, first, second = await ambiguous(session_factory, "complete_task")

    await harness.press(data[second])
    history = await next_history(harness)

    lines = tool_lines(history)
    assert len(lines) == 2
    assert "ждёт выбора" in lines[0]
    assert "complete_task" in lines[1]
    assert f"#{second}" in lines[1] and "банка" in lines[1]
    assert f"#{first}" not in lines[1]


async def test_pick_result_comes_after_the_ambiguous_turn(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness, data, _, second = await ambiguous(session_factory, "complete_task")

    await harness.press(data[second])
    history = await next_history(harness)

    assert history[0] == {"role": "user", "content": "закрой отчёт"}
    assert history[-1]["content"].startswith(HISTORY_TOOL_PREFIX)
    assert "ждёт выбора" not in history[-1]["content"]
    assert f"#{second}" in history[-1]["content"]


async def test_pick_for_delete_is_remembered_as_waiting_for_confirmation(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness, data, first, _ = await ambiguous(session_factory, "delete_task")

    await harness.press(data[first])
    lines = tool_lines(await next_history(harness))

    assert "delete_task" in lines[-1]
    assert "подтвержд" in lines[-1]
    assert f"#{first}" in lines[-1]


async def test_pick_adds_one_tool_message_and_no_user_text(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness, data, _, second = await ambiguous(session_factory, "complete_task")
    before = await stored(session_factory)

    await harness.press(data[second])

    added = (await stored(session_factory))[len(before) :]
    assert [row.role for row in added] == ["tool"]
    assert f"#{second}" in added[0].content


async def test_second_pick_adds_nothing_to_the_history(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness, data, first, second = await ambiguous(session_factory, "complete_task")
    await harness.press(data[first])
    before = await stored(session_factory)

    await harness.press(data[second])

    assert len(await stored(session_factory)) == len(before)


async def test_expired_pick_adds_nothing_to_the_history(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness, data, first, _ = await ambiguous(session_factory, "complete_task")
    async with session_factory() as session:
        await session.execute(
            update(PendingAction).values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
        await session.commit()
    before = await stored(session_factory)

    await harness.press(data[first])

    assert len(await stored(session_factory)) == len(before)
