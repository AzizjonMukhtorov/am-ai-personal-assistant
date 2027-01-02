"""F-38e, the owner's decision of 2 January 2027: a reminder of a prayer whose mark was taken
back with «Отменить» waits for «Прочитал» again, the first one and the second one alike.
"""

from datetime import timedelta

from app.scheduler.jobs import send_prayer_reminders
from app.services.clock import FixedClock
from tests.test_clean_chat import Chat
from tests.test_clean_chat_prayers import open_reminders
from tests.test_clean_chat_review import labels, prayer_chat
from tests.test_prayer_marks import at
from tests.test_prayer_reminders import migrated, real_today, session_factory, today_factory
from tests.test_prayer_table import Factory

__all__ = ["migrated", "session_factory", "today_factory"]


async def run(chat: Chat, clock: str) -> None:
    yesterday = real_today() - timedelta(days=1)
    await send_prayer_reminders(chat.bot, chat.factory, clock=FixedClock(at(clock, yesterday)))


async def talk(chat: Chat) -> None:
    """Two more messages: what does not wait is gone after them."""
    await chat.write("/projects")
    await chat.write("/week")


async def test_a_reminder_taken_back_waits_again(today_factory: Factory) -> None:
    chat = prayer_chat(today_factory)
    await run(chat, "15:35")
    [reminder] = open_reminders(chat)

    for _ in range(2):  # however many times it is taken back
        await chat.press("pray:m:")
        await chat.press("pray:u:")
        await talk(chat)
        assert open_reminders(chat) == [reminder]

    await chat.press("pray:m:")
    await talk(chat)
    assert reminder not in chat.telegram.chat


async def test_the_second_reminder_replaces_the_first_taken_back(today_factory: Factory) -> None:
    chat = prayer_chat(today_factory)
    await run(chat, "15:35")
    [first] = open_reminders(chat)
    await chat.press("pray:m:")
    await chat.press("pray:u:")
    await talk(chat)

    await run(chat, "16:15")
    [second] = open_reminders(chat)
    assert second != first and first not in chat.telegram.chat

    await chat.press("pray:m:")
    await chat.press("pray:u:")
    await talk(chat)
    assert open_reminders(chat) == [second]

    await chat.press("pray:m:")
    await talk(chat)
    assert second not in chat.telegram.chat


async def test_reminders_of_two_prayers_wait_each_for_its_own_press(
    today_factory: Factory,
) -> None:
    chat = prayer_chat(today_factory)
    await run(chat, "15:35")
    await run(chat, "17:15")
    asr, maghrib = open_reminders(chat)

    await chat.press("pray:m:")  # the first in the chat: Asr
    await chat.press("pray:u:")
    await talk(chat)
    assert open_reminders(chat) == [asr, maghrib]

    await chat.press("pray:m:")
    await talk(chat)
    assert open_reminders(chat) == [maghrib]
    assert asr not in chat.telegram.chat


async def test_the_count_under_a_marked_prayer_does_not_make_it_wait(
    today_factory: Factory,
) -> None:
    chat = prayer_chat(today_factory)
    await run(chat, "15:35")
    await chat.press("pray:m:")

    await chat.press("pray:s:")
    await talk(chat)

    assert labels(chat) == []
