"""The buttons under the chat are always there: every answer brings them anew.

Telegram does not tell the bot that the message with the keyboard is gone (the owner has
cleared the chat) or that the keyboard was folded, so what is in the database proves nothing.
"""

from typing import Any

from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMessage
from aiogram.types import ReplyKeyboardMarkup

from app.bot import texts
from tests.test_clean_chat import Chat, Factory, brief, remind
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    all_tasks,
    create,
    migrated,
    session_factory,
)


def brought(chat: Chat) -> int:
    """How many times the keyboard was sent."""
    return sum(isinstance(message.reply_markup, ReplyKeyboardMarkup) for message in chat.sent())


def clear(chat: Chat) -> None:
    """The owner clears the chat by hand."""
    chat.telegram.chat.clear()


async def test_an_answer_brings_the_menu_back(session_factory: Factory) -> None:  # noqa: F811
    chat = Chat(session_factory)
    await chat.write("/projects")
    clear(chat)

    await chat.write("/today")

    assert chat.menus() == [texts.MENU_ANCHOR]
    assert chat.seen() == [texts.LIST_EMPTY["today"]]


async def test_every_answer_brings_the_menu_once(session_factory: Factory) -> None:  # noqa: F811
    # The card and the question about its date are two messages of one answer.
    chat = Chat(session_factory, create("Купить хлеб"))

    await chat.write("купить хлеб")
    assert len(chat.seen()) == 2
    assert brought(chat) == 1

    await chat.write("/today")
    assert brought(chat) == 2
    assert chat.menus() == [texts.MENU_ANCHOR]


async def test_the_answer_is_below_the_menu_message(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    await chat.write("/projects")

    await chat.write("/today")

    assert [content for content, _ in chat.telegram.chat.values()] == [
        texts.MENU_ANCHOR,
        texts.LIST_EMPTY["today"],
    ]


async def test_a_briefing_brings_the_menu_back(session_factory: Factory) -> None:  # noqa: F811
    chat = Chat(session_factory)
    await chat.write("/projects")
    clear(chat)

    await brief(chat)

    assert chat.menus() == [texts.MENU_ANCHOR]
    assert chat.seen() == [texts.MORNING_FREE]


async def test_reminders_that_come_together_bring_one_menu(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    await chat.write("/projects")
    before = brought(chat)

    await remind(chat, "Созвон")
    await remind(chat, "Оплата")

    assert brought(chat) == before + 1
    assert chat.menus() == [texts.MENU_ANCHOR]
    assert len(chat.seen()) == 2


async def test_an_answer_to_a_press_brings_the_menu_back(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory, create("Купить хлеб", due="2030-01-01"))
    await chat.write("купить хлеб")
    for message_id, (content, _) in list(chat.telegram.chat.items()):
        if content == texts.MENU_ANCHOR:
            del chat.telegram.chat[message_id]

    [task] = await all_tasks(session_factory)
    await chat.press(f"card:{task.id}:del")  # asks whether to delete, as a new message

    assert chat.menus() == [texts.MENU_ANCHOR]


async def test_the_menu_comes_without_a_sound(session_factory: Factory) -> None:  # noqa: F811
    chat = Chat(session_factory)

    await chat.write("/today")
    await brief(chat)

    menus = [m for m in chat.sent() if isinstance(m.reply_markup, ReplyKeyboardMarkup)]
    assert len(menus) == 2
    assert all(message.disable_notification for message in menus)


async def test_an_answer_comes_even_if_the_menu_does_not(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    await chat.write("/projects")

    def fail(method: Any) -> Exception | None:
        if isinstance(method, SendMessage) and isinstance(method.reply_markup, ReplyKeyboardMarkup):
            return TelegramNetworkError(method=method, message="no network")
        return None

    chat.telegram.fail = fail
    await chat.write("/today")

    assert chat.seen() == [texts.LIST_EMPTY["today"]]
    assert chat.menus() == [texts.MENU_ANCHOR]  # the previous one is not taken away
