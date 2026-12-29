"""F-38b: the persistent keyboard under the chat opens the same lists as the commands.

A press arrives as an ordinary text message with the button's label. The labels carry an
emoji, so the bare word «Сегодня» still reaches the model: it may answer «к какому сроку?».
"""

import pytest
from aiogram.types import ReplyKeyboardMarkup

from app.bot.texts import MENU_BUTTONS
from app.services.lists import ListName
from tests.test_commands import Factory, Harness, day
from tests.test_search_tasks import add
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    all_tasks,
    calls_reply,
    create,
    migrated,
    session_factory,
)
from tests.test_whitelist import STRANGER_ID

LABELS = {
    "today": "📅 Сегодня",
    "week": "🗓 Неделя",
    "overdue": "⏰ Просрочено",
    "tasks": "📋 Все задачи",
}


def test_every_list_has_a_button() -> None:
    assert dict(MENU_BUTTONS) == LABELS
    assert set(MENU_BUTTONS) == set(ListName)


@pytest.mark.parametrize("command", ["/start", "/help"])
async def test_help_brings_the_keyboard(
    session_factory: Factory,  # noqa: F811
    command: str,
) -> None:
    harness = Harness(session_factory)

    await harness.say(command)

    [message] = harness.sent()
    markup = message.reply_markup
    assert isinstance(markup, ReplyKeyboardMarkup)
    assert [[button.text for button in row] for row in markup.keyboard] == [
        [LABELS["today"], LABELS["week"]],
        [LABELS["overdue"], LABELS["tasks"]],
        ["📁 Проекты"],
    ]
    assert markup.is_persistent and markup.resize_keyboard
    assert not markup.one_time_keyboard


@pytest.mark.parametrize("name", list(LABELS))
@pytest.mark.parametrize("empty", [True, False])
async def test_button_answers_like_the_command(
    session_factory: Factory,  # noqa: F811
    name: str,
    empty: bool,
) -> None:
    if not empty:
        await add(session_factory, "Вчерашняя", due=day(-1))
        await add(session_factory, "Сегодняшняя", due=day(0))
        await add(session_factory, "Через три", due=day(3))
        await add(session_factory, "Бессрочная")
    harness = Harness(session_factory)

    await harness.say(f"/{name}")
    await harness.say(LABELS[name])

    by_command, by_button = harness.sent()
    assert by_button.text == by_command.text
    assert by_button.reply_markup == by_command.reply_markup
    assert by_button.parse_mode == by_command.parse_mode
    assert harness.ai.requests == []


@pytest.mark.parametrize("text", ["Сегодня", "сегодня", "Просрочено", "📅 Сегодня купить хлеб"])
async def test_similar_text_still_goes_to_the_model(
    session_factory: Factory,  # noqa: F811
    text: str,
) -> None:
    harness = Harness(session_factory)
    harness.ai.reply = calls_reply(create("Хлеб"))

    await harness.say(text)

    assert len(harness.ai.requests) == 1
    assert [task.title for task in await all_tasks(session_factory)] == ["Хлеб"]


async def test_forwarded_label_is_data(session_factory: Factory) -> None:  # noqa: F811
    harness = Harness(session_factory)
    origin = {"type": "hidden_user", "sender_user_name": "Анвар", "date": 1_700_000_000}

    await harness.send(text=LABELS["today"], forward_origin=origin)

    assert len(harness.ai.requests) == 1


async def test_stranger_gets_no_list(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, "Секрет", due=day(0))
    harness = Harness(session_factory)

    await harness.say(LABELS["today"], sender=STRANGER_ID)

    assert [message.text for message in harness.sent()] == ["Бот закрыт."]
