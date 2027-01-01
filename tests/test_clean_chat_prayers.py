"""F-38e with F-64 and F-65: reminders of prayers in the clean chat.

The second reminder of a prayer takes the place of the first. Whatever becomes of the first,
the second keeps its «Прочитал» till it is pressed.
"""

from typing import Any

from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import DeleteMessage, DeleteMessages, SendMessage, TelegramMethod
from aiogram.types import InlineKeyboardMarkup

from app.scheduler.jobs import send_prayer_reminders
from app.services.clock import FixedClock
from tests.test_clean_chat import Chat
from tests.test_prayer_marks import at, factory, migrated, session_factory
from tests.test_prayer_table import Factory

__all__ = ["factory", "migrated", "session_factory"]


async def run(chat: Chat, clock: str) -> None:
    await send_prayer_reminders(chat.bot, chat.factory, clock=FixedClock(at(clock)))


def open_reminders(chat: Chat) -> list[int]:
    """Messages in the chat with the button «Прочитал»."""
    return [
        message_id
        for message_id, (_, markup) in chat.telegram.chat.items()
        if isinstance(markup, InlineKeyboardMarkup)
        and any((b.callback_data or "").startswith("pray:m:") for b in markup.inline_keyboard[0])
    ]


async def test_a_reminder_of_a_prayer_stays_till_it_is_pressed(factory: Factory) -> None:
    chat = Chat(factory)
    await run(chat, "15:35")
    [reminder] = open_reminders(chat)

    await chat.write("/projects")
    await chat.write("/week")

    assert open_reminders(chat) == [reminder]


async def test_the_second_reminder_replaces_the_first(factory: Factory) -> None:
    chat = Chat(factory)
    await run(chat, "15:35")
    [first] = open_reminders(chat)

    await run(chat, "16:15")
    [second] = open_reminders(chat)
    assert second != first and first not in chat.telegram.chat

    await chat.write("/projects")
    assert open_reminders(chat) == [second]


async def test_the_second_waits_although_the_first_could_not_be_deleted(factory: Factory) -> None:
    chat = Chat(factory)
    await run(chat, "15:35")
    [first] = open_reminders(chat)

    def offline(method: TelegramMethod[Any]) -> Exception | None:
        if isinstance(method, DeleteMessage | DeleteMessages):
            return TelegramNetworkError(method=method, message="no network")
        return None

    chat.telegram.fail = offline
    await run(chat, "16:15")
    chat.telegram.fail = lambda _: None
    [second] = open_reminders(chat)  # the buttons of the first are off

    await chat.write("/projects")
    await chat.write("/week")

    assert first not in chat.telegram.chat
    assert open_reminders(chat) == [second]


async def test_reminders_of_two_prayers_both_stay(factory: Factory) -> None:
    chat = Chat(factory)
    await run(chat, "15:35")
    await run(chat, "17:15")

    assert len(open_reminders(chat)) == 2
    assert len([r for r in chat.telegram.requests if isinstance(r, SendMessage)]) == 2
