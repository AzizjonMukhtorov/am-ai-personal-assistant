"""A command answered with small talk is asked again, not left undone.

Seen on 2026-12-29: the voice message «Отметить задачу подготовиться к уроку как
выполнение.» got «Тусуйе… то есть спасибо! Запрос понят.» without a tool call, so the task
stayed open while the owner was told it was understood.
"""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import AIReply
from app.ai.prompts import SYSTEM_PROMPT, claims_action
from app.bot import texts
from app.db.models import TaskStatus
from tests.test_broken_reply import TwoProviders, shown
from tests.test_corrections import dialog, said
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    Harness,
    all_tasks,
    call,
    calls_reply,
    create,
    migrated,
    session_factory,
)

Factory = async_sessionmaker[AsyncSession]

HEARD = "Отметить задачу подготовиться к уроку как выполнение."
GARBAGE = "Тусуйе… то есть спасибо! Запрос понят."
DONE = call("complete_task", task_ref={"query": "подготовиться к уроку"})


async def test_ignored_command_is_carried_out_by_the_other_provider(
    session_factory: Factory,  # noqa: F811
) -> None:
    ai = TwoProviders(
        calls_reply(create("Подготовиться к уроку")), said(GARBAGE), calls_reply(DONE)
    )
    harness = Harness(session_factory, ai)
    await harness.say("подготовиться к уроку")

    await harness.say(HEARD)

    [task] = await all_tasks(session_factory)
    assert task.status == TaskStatus.DONE
    assert ai.avoided == [None, None, "groq"]
    assert ai.requests[2][0] == ai.requests[1][0]  # the garbage is not repeated to the model
    assert GARBAGE not in shown(harness)
    assert GARBAGE not in await dialog(session_factory)


@pytest.mark.parametrize("first", [GARBAGE, "Спасибо!", ""])
@pytest.mark.parametrize(
    "again", [said(GARBAGE), AIReply(ok=False, error="модель недоступна")], ids=["same", "down"]
)
async def test_command_ignored_twice_is_told_honestly(
    session_factory: Factory,  # noqa: F811
    first: str,
    again: AIReply,
) -> None:
    harness = Harness(session_factory, TwoProviders(said(first), again))

    await harness.say(HEARD)

    assert shown(harness) == [texts.NOTHING_SAVED]
    assert await dialog(session_factory) == [HEARD, texts.NOTHING_SAVED]


@pytest.mark.parametrize(
    "command",
    [
        "отметь урок как сделанный",
        "Закрой задачу про отчёт",
        "заверши отчёт",
        "Удали задачу про хлеб",
        "перенеси урок на завтра",
        "добавь купить хлеб",
        "Создай проект Дом",
    ],
)
async def test_every_command_is_asked_again(
    session_factory: Factory,  # noqa: F811
    command: str,
) -> None:
    ai = TwoProviders(said("Спасибо!"), said("Какую задачу вы имеете в виду?"))
    harness = Harness(session_factory, ai)

    await harness.say(command)

    assert ai.avoided == [None, "groq"]
    assert shown(harness) == ["Какую задачу вы имеете в виду?"]


@pytest.mark.parametrize(
    ("text", "answer"),
    [
        ("Отметь задачу", "Какую задачу отметить?"),
        ("Отметь задачу", "Уточните, пожалуйста, название задачи."),
        ("Как добавить задачу?", "Напишите её одним сообщением."),
        ("как удалить задачу", "Напишите: «удали хлеб»."),
        ("Спасибо, ты молодец", "Пожалуйста!"),
    ],
)
async def test_question_and_small_talk_are_asked_once(
    session_factory: Factory,  # noqa: F811
    text: str,
    answer: str,
) -> None:
    ai = TwoProviders(said(answer))
    harness = Harness(session_factory, ai)

    await harness.say(text)

    assert len(ai.requests) == 1
    assert shown(harness) == [answer]


@pytest.mark.parametrize("claim", ["Запрос понят.", "Запрос принят!", "Задача выполнена."])
def test_acknowledgement_is_a_claim(claim: str) -> None:
    assert claims_action(claim)


def test_misunderstanding_is_not_a_claim() -> None:
    assert not claims_action("Запрос не понят, повторите.")


def test_prompt_names_marking_a_task_as_done() -> None:
    assert "отметь X как выполненную" in SYSTEM_PROMPT
