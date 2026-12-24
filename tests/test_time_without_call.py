"""A message that names a clock time or a reminder is almost surely about a task: a reply
without a tool call is asked for once more, so the task is not lost. Small talk and a day
alone cost no second request.
"""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import AIReply
from tests.test_corrections import ScriptedAI, said
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    Harness,
    all_tasks,
    calls_reply,
    create,
    migrated,
    session_factory,
)

Factory = async_sessionmaker[AsyncSession]


@pytest.mark.parametrize(
    "text",
    [
        "добавь напоминание в 10 проверить домашнее задание, нет, передумал, в 12",
        "Напомни проверить домашнее задание",
        "проверить домашнее задание завтра до 9",
        "передумал, проверить домашнее задание в пятницу",
        "лучше в 12:30",
    ],
)
async def test_message_with_a_time_is_asked_again(
    session_factory: Factory,  # noqa: F811
    text: str,
) -> None:
    ai = ScriptedAI(
        said("Добавьте напоминание на 12:00."), calls_reply(create("Проверить домашнее задание"))
    )
    harness = Harness(session_factory, ai)

    await harness.say(text)

    assert len(ai.requests) == 2
    assert len(await all_tasks(session_factory)) == 1


@pytest.mark.parametrize("first", [said("Когда именно?"), AIReply(ok=True, provider="groq")])
async def test_second_plain_answer_is_shown(
    session_factory: Factory,  # noqa: F811
    first: AIReply,
) -> None:
    ai = ScriptedAI(first, said("Какое дело записать?"))
    harness = Harness(session_factory, ai)

    await harness.say("завтра в 9")

    assert [message.text for message in harness.sent()] == ["Какое дело записать?"]


async def test_first_answer_stays_if_the_model_is_gone(
    session_factory: Factory,  # noqa: F811
) -> None:
    ai = ScriptedAI(said("Какое дело записать?"), AIReply(ok=False, error="модель недоступна"))
    harness = Harness(session_factory, ai)

    await harness.say("завтра в 9")

    assert [message.text for message in harness.sent()] == ["Какое дело записать?"]


@pytest.mark.parametrize("text", ["как дела?", "спасибо!", "что ты умеешь?", "до завтра!"])
async def test_small_talk_is_asked_once(
    session_factory: Factory,  # noqa: F811
    text: str,
) -> None:
    ai = ScriptedAI(said("Помогаю вести задачи."))
    harness = Harness(session_factory, ai)

    await harness.say(text)

    assert len(ai.requests) == 1
