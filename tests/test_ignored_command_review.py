"""Review of the ignored command (ADR-040): an order with a time, more words of an order, an
honest refusal that must not be lost.

Seen by the reviewer: «Перенеси урок на 5 января» was answered with «Пожалуйста, рад помочь!»
by both models, and the owner saw that instead of «Ничего не записал».
"""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai import prompts
from app.ai.client import AIReply
from app.ai.prompts import ignores_command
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

TIMED = [
    "Отметить задачу подготовиться к уроку в 10 как выполненную",
    "Перенеси урок на 5 января",
]
SMALL_TALK = "Пожалуйста, рад помочь!"
REFUSAL = "Такой задачи нет в вашем списке."
DOWN = AIReply(ok=False, error="модель недоступна")
DONE = call("complete_task", task_ref={"query": "подготовиться к уроку"})


# --- an order with a time -------------------------------------------------------------------------


async def test_an_order_with_a_time_goes_to_the_other_provider(
    session_factory: Factory,  # noqa: F811
) -> None:
    ai = TwoProviders(
        calls_reply(create("Подготовиться к уроку")),
        said("Тусуйе… то есть спасибо!"),
        said(SMALL_TALK),
        calls_reply(DONE),
    )
    harness = Harness(session_factory, ai)
    await harness.say("подготовиться к уроку")

    await harness.say(TIMED[0])

    [task] = await all_tasks(session_factory)
    assert task.status == TaskStatus.DONE
    assert ai.avoided == [None, None, None, "groq"]
    assert ai.requests[3][0] == ai.requests[1][0]  # no small talk in the last request
    assert SMALL_TALK not in shown(harness)


@pytest.mark.parametrize("text", TIMED)
@pytest.mark.parametrize("last", [said(SMALL_TALK), said("Запрос понят."), said(""), DOWN])
async def test_an_order_with_a_time_ignored_by_all_is_told_honestly(
    session_factory: Factory,  # noqa: F811
    text: str,
    last: AIReply,
) -> None:
    ai = TwoProviders(said("Тусуйе… то есть спасибо!"), said(SMALL_TALK), last)
    harness = Harness(session_factory, ai)

    await harness.say(text)

    assert shown(harness) == [texts.NOTHING_SAVED]
    assert await dialog(session_factory) == [text, texts.NOTHING_SAVED]


async def test_a_question_about_an_order_with_a_time_is_shown(
    session_factory: Factory,  # noqa: F811
) -> None:
    ai = TwoProviders(said("Спасибо!"), said("Какой урок перенести?"))
    harness = Harness(session_factory, ai)

    await harness.say("Перенеси урок на 5 января")

    assert shown(harness) == ["Какой урок перенести?"]


async def test_models_that_are_down_are_not_asked_a_third_time(
    session_factory: Factory,  # noqa: F811
) -> None:
    ai = TwoProviders(said("Спасибо!"), DOWN)
    harness = Harness(session_factory, ai)

    await harness.say("Перенеси урок на 5 января")

    assert len(ai.requests) == 2
    assert shown(harness) == [texts.NOTHING_SAVED]


# --- the last answer ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        REFUSAL,
        "Спасибо, но задачу «урок» я не нашёл.",
        "Пожалуйста, назовите задачу точнее.",
        "Удалить можно только одну из ваших задач.",
        "Понял, но удаление нужно подтвердить кнопкой под сообщением.",
    ],
)
async def test_an_honest_answer_of_the_second_model_is_shown(
    session_factory: Factory,  # noqa: F811
    answer: str,
) -> None:
    harness = Harness(session_factory, TwoProviders(said("Спасибо!"), said(answer)))

    await harness.say("удали урок")

    assert shown(harness) == [answer]


@pytest.mark.parametrize(
    "answer",
    [SMALL_TALK, "Не за что!", "Хорошо!", "Пожалуйста! Если появится дело — напишите."],  # noqa: RUF001
)
async def test_small_talk_of_the_second_model_is_not_shown(
    session_factory: Factory,  # noqa: F811
    answer: str,
) -> None:
    harness = Harness(session_factory, TwoProviders(said("Спасибо!"), said(answer)))

    await harness.say("удали урок")

    assert shown(harness) == [texts.NOTHING_SAVED]


@pytest.mark.parametrize("again", [DOWN, said(SMALL_TALK), said("Готово!")])
async def test_an_honest_refusal_of_the_first_model_is_not_lost(
    session_factory: Factory,  # noqa: F811
    again: AIReply,
) -> None:
    harness = Harness(session_factory, TwoProviders(said(REFUSAL), again))

    await harness.say("Удали задачу про хлеб")

    assert shown(harness) == [REFUSAL]
    assert await dialog(session_factory) == ["Удали задачу про хлеб", REFUSAL]


# --- more words of an order -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "Пометь урок выполненным",
        "пометить урок как сделанный",
        "Выполни задачу урок",
        "Убери задачу про хлеб",
        "Отмени встречу с Алишером",  # noqa: RUF001
    ],
)
async def test_other_words_of_an_order_are_asked_again(
    session_factory: Factory,  # noqa: F811
    command: str,
) -> None:
    ai = TwoProviders(said("Спасибо!"), said("Какую задачу вы имеете в виду?"))
    harness = Harness(session_factory, ai)

    await harness.say(command)

    assert ai.avoided == [None, "groq"]
    assert shown(harness) == ["Какую задачу вы имеете в виду?"]


@pytest.mark.parametrize(
    ("text", "advice"),
    [
        ("отмени", "Нажмите кнопку «Отменить отправку» под сообщением."),
        ("отмени отправку", "Нажмите «Отменить отправку», и отправка будет отменена."),
        ("Отмени сообщение Алишеру", "Воспользуйтесь кнопкой «Отменить отправку» под ним."),
    ],
)
async def test_advice_to_press_the_button_is_an_answer_to_cancel(
    session_factory: Factory,  # noqa: F811
    text: str,
    advice: str,
) -> None:
    ai = TwoProviders(said(advice))
    harness = Harness(session_factory, ai)

    await harness.say(text)

    assert len(ai.requests) == 1
    assert shown(harness) == [advice]


async def test_a_reminder_is_cancelled_by_a_call(session_factory: Factory) -> None:  # noqa: F811
    cancel = call("update_task", task_ref={"query": "урок"}, changes={"reminders": []})
    ai = TwoProviders(calls_reply(create("Урок")), calls_reply(cancel))
    harness = Harness(session_factory, ai)
    await harness.say("урок")

    await harness.say("Отмени напоминание про урок")

    assert ai.avoided == [None, None]
    assert texts.NOTHING_SAVED not in shown(harness)


def test_a_promise_beside_the_button_is_no_answer() -> None:
    assert ignores_command("отмени", "Отменил. Нажмите кнопку, если нужно вернуть.")


@pytest.mark.parametrize("text", ["Не отменяй встречу", "как отменить отправку", "Урок отменили"])  # noqa: RUF001
def test_talk_about_cancelling_is_no_order(text: str) -> None:
    assert not ignores_command(text, "Спасибо!")


def test_an_unusual_answer_is_not_taken_for_small_talk() -> None:
    assert not prompts.is_small_talk("Задача уже в архиве.")
