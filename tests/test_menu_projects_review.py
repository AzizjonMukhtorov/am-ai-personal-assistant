"""Review of F-38d: the projects button between a question of the bot and the answer to it,
and advice to press a button in other words.
"""

import pytest

from app.ai.prompts import claims_action
from app.db.models import TaskStatus
from tests.test_commands import Factory
from tests.test_commands import Harness as CommandsHarness
from tests.test_task_ref import PickHarness, add_task, picked_id, picks, task
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    all_tasks,
    call,
    calls_reply,
    create,
    make_project,
    migrated,
    project_links,
    session_factory,
)
from tests.test_unknown_project import all_projects

PROJECTS = "📁 Проекты"


class Harness(CommandsHarness, PickHarness):
    """The whole bot, with presses of the buttons under its messages."""


# --- the projects button before the choice --------------------------------------------------------


@pytest.mark.parametrize("label", [PROJECTS, "/projects"])
async def test_a_task_is_chosen_after_the_projects_are_shown(
    session_factory: Factory,  # noqa: F811
    label: str,
) -> None:
    march = await add_task(session_factory, "Отчёт за март")
    april = await add_task(session_factory, "Отчёт за апрель")
    harness = Harness(session_factory)
    harness.ai.reply = calls_reply(call("complete_task", task_ref={"query": "отчёт"}))
    await harness.say("закрой отчёт")
    [question] = harness.pick_messages()

    await harness.say(label)
    [button] = [data for data in picks(question) if picked_id(data) == april]
    await harness.press(button)

    assert (await task(session_factory, april)).status == TaskStatus.DONE
    assert (await task(session_factory, march)).status == TaskStatus.TODO
    assert len(harness.ai.requests) == 1


async def test_a_project_is_chosen_after_the_projects_are_shown(
    session_factory: Factory,  # noqa: F811
) -> None:
    await make_project(session_factory, "Рыбалка")
    known = await make_project(session_factory, "SoftClub")
    harness = Harness(session_factory)
    harness.ai.reply = calls_reply(create("Лого", projects=["Юпитер"]))
    await harness.say("лого для Юпитера")

    await harness.say(PROJECTS)
    await harness.press(harness.button("proj:pick:"))
    [choices] = harness.edits()
    assert choices.reply_markup is not None
    [button] = [
        button.callback_data or ""
        for row in choices.reply_markup.inline_keyboard
        for button in row
        if button.text == "SoftClub"
    ]
    await harness.say(PROJECTS)
    await harness.press(button)

    [created] = await all_tasks(session_factory)
    assert await project_links(session_factory, created.id) == [known]


async def test_a_project_is_created_after_the_projects_are_shown(
    session_factory: Factory,  # noqa: F811
) -> None:
    harness = Harness(session_factory)
    harness.ai.reply = calls_reply(create("Лого", projects=["Юпитер"]))
    await harness.say("лого для Юпитера")

    await harness.say(PROJECTS)
    await harness.press(harness.button("proj:new:"))

    [project] = await all_projects(session_factory)
    assert project.name == "Юпитер"
    [created] = await all_tasks(session_factory)
    assert await project_links(session_factory, created.id) == [project.id]


# --- advice to press a button ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "advice",
    [
        "По нажатию кнопки отправка будет отменена.",
        "По нажатии на кнопку отправка будет отменена.",
        "С помощью кнопки под сообщением отправка будет отменена.",  # noqa: RUF001
        "Отправка будет отменена с помощью этой кнопки.",  # noqa: RUF001
        "Отправка будет отменена, когда нажмёшь кнопку.",
        "Как только нажмешь кнопку, отправка будет отменена.",
        "Отправка будет отменена, как только кто-нибудь нажмёт кнопку.",
        "Отправка будет отменена кнопкой «Отменить отправку».",
        "Отправка будет отменена через кнопку под сообщением.",
        "Отправка будет отменена по кнопке ниже.",
    ],
)
def test_advice_in_other_words_is_no_claim(advice: str) -> None:
    assert not claims_action(advice)


@pytest.mark.parametrize(
    "claim",
    [
        "Отправка будет отменена, нажатие кнопки не нужно.",
        "Отправка будет отменена, когда не нажмёшь кнопку.",
        "Отправка будет отменена и без помощи кнопки.",
        "Отправка будет отменена, а кнопка под сообщением исчезнет.",  # noqa: RUF001
        "Отправка отменена с помощью кнопки.",  # noqa: RUF001
        "Отправка отменена по нажатию кнопки.",
        "С помощью кнопки задача будет создана.",  # noqa: RUF001
    ],
)
def test_a_promise_beside_the_button_is_still_a_claim(claim: str) -> None:
    assert claims_action(claim)
