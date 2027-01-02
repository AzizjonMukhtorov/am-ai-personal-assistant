"""F-38e, the review of 2 January 2027: what the clean chat must not take away.

Messages of the schedule that come together stay together, «Завтра дедлайн» is a reminder, a
press that failed is not a press, a group is not the chat of the owner, and a Telegram that
hangs does not bring a reminder twice.
"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    DeleteMessages,
    SendMessage,
    TelegramMethod,
)
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import select, text

from app.ai.client import AIReply
from app.bot import clean_chat, texts
from app.bot.handlers import prayer
from app.bot.notices import ask_deletion
from app.db.models import ChatMessage
from app.scheduler.jobs import (
    send_deadline_eve,
    send_due_reminders,
    send_evening_briefing,
    send_morning_briefing,
    send_prayer_reminders,
)
from app.services.clock import FixedClock
from app.services.errors import InvalidInput
from app.services.pending.service import create_pending
from app.services.results import NotionDeletion
from app.services.tasks.service import complete_task
from app.services.users import get_or_create_user
from tests.test_clean_chat import Chat, Telegram, brief, remind
from tests.test_drafts import add, draft
from tests.test_prayer_marks import at
from tests.test_prayer_reminders import migrated, real_today, session_factory, today_factory
from tests.test_prayer_table import Factory
from tests.test_reminders import local
from tests.test_text_message import all_tasks, create, make_task, owner_id, uow_for
from tests.test_voice import HEARD
from tests.test_whitelist import OWNER_ID, STRANGER_ID

__all__ = ["migrated", "session_factory", "today_factory"]

EVENING = local("2026-03-06T20:00")
GROUP = -100500


async def due(factory: Factory, title: str, day: str) -> int:
    task_id = await make_task(factory, title)
    async with factory() as session:
        await session.execute(
            text("UPDATE tasks SET due_at = :at WHERE id = :id"),
            {"at": local(f"{day}T23:59:59"), "id": task_id},
        )
        await session.commit()
    return task_id


async def eve(chat: Chat, moment: datetime = EVENING) -> None:
    await send_deadline_eve(
        chat.bot, chat.factory, await owner_id(chat.factory), clock=FixedClock(moment)
    )


async def evening(chat: Chat, moment: datetime = EVENING) -> None:
    await send_evening_briefing(
        chat.bot, chat.factory, await owner_id(chat.factory), clock=FixedClock(moment)
    )


def eves(chat: Chat) -> list[str]:
    return [content for content in chat.seen() if content.startswith(texts.DEADLINE_EVE)]


def briefings(chat: Chat) -> list[str]:
    return [content for content in chat.seen() if content.startswith(texts.EVENING_BRIEFING)]


def offline(*kinds: type[TelegramMethod[Any]]) -> Callable[[TelegramMethod[Any]], Any]:
    return lambda method: (
        TelegramNetworkError(method=method, message="no network")
        if isinstance(method, kinds)
        else None
    )


def last_toast(chat: Chat) -> str:
    return [r.text or "" for r in chat.telegram.requests if isinstance(r, AnswerCallbackQuery)][-1]


async def kinds(factory: Factory) -> dict[int, str]:
    async with factory() as session:
        found = await session.scalars(select(ChatMessage))
        return {message.message_id: message.kind for message in found}


# --- the evening: «Завтра дедлайн» and the briefing -------------------------------------------


Job = Callable[[Chat], Awaitable[None]]


@pytest.mark.parametrize("order", [(eve, evening), (evening, eve)])
async def test_both_evening_messages_stay(session_factory: Factory, order: tuple[Job, Job]) -> None:
    chat = Chat(session_factory)
    await due(session_factory, "Отчёт", "2026-03-07")
    await chat.write("/projects")

    for job in order:
        await job(chat)

    assert len(eves(chat)) == 1 and len(briefings(chat)) == 1
    assert len(chat.seen()) == 2


async def test_both_evening_messages_stay_when_sent_at_once(session_factory: Factory) -> None:
    chat = Chat(session_factory)
    await due(session_factory, "Отчёт", "2026-03-07")

    await asyncio.gather(eve(chat), evening(chat))

    assert len(eves(chat)) == 1 and len(briefings(chat)) == 1


async def test_deadlines_of_tomorrow_wait_for_a_press(session_factory: Factory) -> None:
    chat = Chat(session_factory)
    await due(session_factory, "Отчёт", "2026-03-07")
    await due(session_factory, "Договор", "2026-03-07")
    await eve(chat)

    await chat.write("/projects")
    await chat.write("/projects")
    assert len(eves(chat)) == 1

    await chat.press("done:")
    await chat.write("/projects")
    assert eves(chat) == []


async def test_the_next_evening_replaces_the_deadlines(session_factory: Factory) -> None:
    chat = Chat(session_factory)
    await due(session_factory, "Отчёт", "2026-03-07")
    await due(session_factory, "Договор", "2026-03-08")

    await eve(chat)
    await eve(chat, EVENING + timedelta(days=1))

    [message] = eves(chat)
    assert "Договор" in message


async def test_deadlines_go_when_all_their_tasks_are_closed(session_factory: Factory) -> None:
    chat = Chat(session_factory)
    first = await due(session_factory, "Отчёт", "2026-03-07")
    second = await due(session_factory, "Договор", "2026-03-07")
    await eve(chat)

    async def close(task_id: int) -> None:
        async with uow_for(session_factory, await owner_id(session_factory)) as uow:
            await complete_task(uow, task_id)
            await uow.commit()
        await chat.write("/projects")

    await close(first)
    assert len(eves(chat)) == 1

    await close(second)
    assert eves(chat) == []


async def test_a_briefing_gives_way_to_a_later_message_of_the_schedule(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = Chat(session_factory)
    await evening(chat)
    monkeypatch.setattr(clean_chat, "TOGETHER_S", -1, raising=False)

    await send_morning_briefing(chat.bot, session_factory, await owner_id(session_factory))

    assert chat.seen() == [texts.MORNING_FREE]


# --- a press that failed is not a press -------------------------------------------------------


async def two_namesakes(factory: Factory) -> None:
    await add(factory, name="Азиз Каримов", username="aziz_k")
    await add(factory, name="Азиз Рахимов", username="aziz_r")


async def test_a_failed_choice_keeps_the_button_that_cancels(session_factory: Factory) -> None:
    await two_namesakes(session_factory)
    chat = Chat(session_factory, draft("Азиз", "Отчёт готов", send_at="2030-01-01T09:00"))
    await chat.write("в девять напиши Азизу, что отчёт готов")
    [question] = chat.seen()

    chat.telegram.fail = offline(SendMessage)
    await chat.press("to:")
    assert last_toast(chat) == texts.DRAFT_NOT_SHOWN
    chat.telegram.fail = lambda _: None
    await chat.write("/projects")
    assert question in chat.seen()

    await chat.press("to:")  # the same button works again
    await chat.write("/projects")
    plan, _ = chat.seen()
    assert plan != question and "aziz_k" in plan


async def test_a_choice_of_a_recipient_who_is_gone_keeps_the_question(
    session_factory: Factory,
) -> None:
    await two_namesakes(session_factory)
    chat = Chat(session_factory, draft("Азиз", "Отчёт готов", send_at="2030-01-01T09:00"))
    await chat.write("в девять напиши Азизу, что отчёт готов")
    [question] = chat.seen()
    async with session_factory() as session:
        await session.execute(text("DELETE FROM recipients WHERE username = 'aziz_k'"))
        await session.commit()

    await chat.press("to:")
    assert last_toast(chat) == texts.BUTTON_NOT_FOUND
    await chat.write("/projects")
    assert question in chat.seen()

    await chat.press("unsched:")
    await chat.write("/projects")
    assert question not in chat.seen()


async def test_a_refused_button_keeps_the_reminder(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = Chat(session_factory)
    await remind(chat)

    async def refuse(*_: Any) -> None:
        raise InvalidInput("not now")

    with monkeypatch.context() as patch:
        patch.setattr("app.bot.handlers.card.complete_task", refuse)
        await chat.press("card:")
    assert last_toast(chat) == texts.BUTTON_FAILED
    await chat.write("/projects")

    assert any(texts.REMINDER in content for content in chat.seen())


async def test_the_question_who_to_write_to_waits(session_factory: Factory) -> None:
    await two_namesakes(session_factory)
    chat = Chat(session_factory, draft("Азиз", "Отчёт готов"))
    await chat.write("напиши Азизу, что отчёт готов")
    [question] = chat.seen()

    await brief(chat)
    await chat.write("/projects")
    assert question in chat.seen()

    await chat.press("to:")
    drafted = chat.seen()[-1]
    assert "Отчёт готов" in drafted
    assert question not in chat.seen()
    await chat.write("/projects")
    assert drafted in chat.seen()


async def test_an_expired_question_goes_after_a_press(session_factory: Factory) -> None:
    await two_namesakes(session_factory)
    chat = Chat(session_factory, draft("Азиз", "Отчёт готов"))
    await chat.write("напиши Азизу, что отчёт готов")
    [question] = chat.seen()
    async with session_factory() as session:
        await session.execute(text("UPDATE pending_actions SET expires_at = now()"))
        await session.commit()

    await chat.press("to:")
    assert last_toast(chat) == texts.BUTTON_EXPIRED
    await chat.write("/projects")

    assert question not in chat.seen()


# --- a group is not the chat of the owner -----------------------------------------------------


async def test_a_message_in_a_group_leaves_the_chat_alone(session_factory: Factory) -> None:
    chat = Chat(session_factory)
    await remind(chat)
    [reminder] = [n for n, (content, _) in chat.telegram.chat.items() if texts.REMINDER in content]
    noted = await kinds(session_factory)

    for content in ({"text": "/projects"}, {"text": "привет"}):
        await chat.dispatcher.feed_raw_update(
            chat.bot,
            {
                "update_id": 9000,
                "message": {
                    "message_id": reminder,
                    "date": 1_700_000_000,
                    "chat": {"id": GROUP, "type": "supergroup", "title": "Группа"},
                    "from": {"id": OWNER_ID, "is_bot": False, "first_name": "Test"},
                    **content,
                },
            },
        )
    assert await kinds(session_factory) == noted

    await chat.write("/week")
    assert reminder in chat.telegram.chat


async def test_a_press_in_a_group_leaves_the_chat_alone(session_factory: Factory) -> None:
    chat = Chat(session_factory)
    await remind(chat)
    [reminder] = [n for n, (content, _) in chat.telegram.chat.items() if texts.REMINDER in content]

    await chat.dispatcher.feed_raw_update(
        chat.bot,
        {
            "update_id": 9000,
            "callback_query": {
                "id": "cb",
                "from": {"id": OWNER_ID, "is_bot": False, "first_name": "Test"},
                "chat_instance": "ci",
                "data": "undo:999",
                "message": {
                    "message_id": reminder,
                    "date": 1_700_000_000,
                    "chat": {"id": GROUP, "type": "supergroup", "title": "Группа"},
                    "text": "список",
                },
            },
        },
    )
    await chat.write("/week")

    assert reminder in chat.telegram.chat


# --- a Telegram that hangs --------------------------------------------------------------------


class Hanging(Telegram):
    """Takes messages, never answers a deletion."""

    async def make_request(
        self, bot: Bot, method: TelegramMethod[Any], timeout: int | None = None
    ) -> Any:
        if isinstance(method, DeleteMessage | DeleteMessages):
            await asyncio.sleep(3600)
        return await super().make_request(bot, method, timeout)


async def test_a_hanging_deletion_does_not_hold_the_reminder(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(clean_chat, "DELETE_TIMEOUT_S", 0.05, raising=False)
    chat = Chat(session_factory)
    await chat.write("/projects")
    chat.telegram.__class__ = Hanging

    async with asyncio.timeout(20):
        await remind(chat)

    async with session_factory() as session:
        [sent_at] = await session.scalars(text("SELECT sent_at FROM reminders"))
    assert sent_at is not None
    tomorrow = FixedClock(datetime.now(UTC) + timedelta(days=1, minutes=1))
    await send_due_reminders(chat.bot, session_factory, clock=tomorrow)
    assert len([t for t in chat.seen() if texts.REMINDER in t]) == 1

    chat.telegram.__class__ = Telegram
    await chat.write("/week")
    assert len(chat.seen()) == 2  # what was not deleted then goes now


# --- requirements that had no test ------------------------------------------------------------


async def test_turns_that_are_not_over_keep_their_messages(session_factory: Factory) -> None:
    chat = Chat(session_factory, create("Позвонить Фаридуну", due="2030-01-01"))
    thinking, go_on = asyncio.Event(), asyncio.Event()
    answer = chat.ai.complete

    async def slow(*args: Any, **options: Any) -> AIReply:
        thinking.set()
        await go_on.wait()
        return await answer(*args, **options)

    chat.ai.complete = slow  # type: ignore[method-assign]
    voice = asyncio.create_task(chat.voice())
    await thinking.wait()

    await remind(chat)
    await chat.write("/projects")
    assert "<voice>" in chat.seen()
    assert any(HEARD in content for content in chat.seen())

    go_on.set()
    await voice
    seen = chat.seen()
    assert "<voice>" not in seen and not any(HEARD in content for content in seen)
    assert any("Позвонить Фаридуну" in content for content in seen)
    assert any(texts.REMINDER in content for content in seen)


async def test_messages_of_another_user_are_not_touched(session_factory: Factory) -> None:
    async with session_factory() as session:
        stranger = (await get_or_create_user(session, telegram_id=STRANGER_ID)).id
        for message_id in range(1, 40):  # the same numbers the owner's chat has
            session.add(
                ChatMessage(
                    user_id=stranger,
                    message_id=message_id,
                    kind=("waiting", "shown", "menu")[message_id % 3],
                    turn="other",
                    subject="task:1",
                    sent_at=datetime.now(UTC) - timedelta(hours=message_id * 2),
                )
            )
        session.add(
            ChatMessage(
                user_id=stranger,
                message_id=777,
                kind="shown",
                turn="other",
                sent_at=datetime.now(UTC),
            )
        )
        await session.commit()

    async def theirs() -> list[tuple[int, str]]:
        async with session_factory() as session:
            found = await session.scalars(
                select(ChatMessage)
                .where(ChatMessage.user_id == stranger)
                .order_by(ChatMessage.message_id)
            )
            return [(message.message_id, message.kind) for message in found]

    before = await theirs()
    chat = Chat(session_factory)
    await remind(chat)
    await remind(chat, "Отчёт")
    await chat.write("/projects")
    assert chat.menus() == [texts.MENU_ANCHOR]  # the menu of another user does not count
    await chat.press("card:")
    await chat.write("/week")

    assert await theirs() == before
    asked = {
        message_id
        for request in chat.telegram.requests
        if isinstance(request, DeleteMessages)
        for message_id in request.message_ids
    }
    assert 777 not in asked


async def test_putting_a_draft_away_deletes_all_its_parts(session_factory: Factory) -> None:
    await add(session_factory, name="Алишер", username="alisher")
    chat = Chat(session_factory, draft(intent="a" * 4060))
    await chat.write("напиши Алишеру длинный текст")
    assert len(chat.seen()) > 1
    await chat.write("/projects")
    [*_, answer] = chat.seen()

    await chat.press("hide:")

    assert chat.seen() == [answer]


async def test_a_failure_halfway_keeps_what_came_before(session_factory: Factory) -> None:
    chat = Chat(session_factory, create("Купить хлеб"))
    await chat.write("/projects")
    before = chat.seen()

    cards: list[str] = []

    def only_the_card(method: TelegramMethod[Any]) -> Exception | None:
        if isinstance(method, SendMessage) and method.text != texts.MENU_ANCHOR:
            if cards:
                return TelegramNetworkError(method=method, message="no network")
            cards.append(method.text)
        return None

    chat.telegram.fail = only_the_card
    with pytest.raises(TelegramNetworkError):
        await chat.write("купить хлеб")

    assert "Купить хлеб" in cards[0]
    assert chat.seen() == [*before, "купить хлеб", *cards]


async def test_the_question_of_notion_waits(session_factory: Factory) -> None:
    chat = Chat(session_factory)
    user_id = await owner_id(session_factory)
    task_id = await make_task(session_factory, "Отчёт")
    async with uow_for(session_factory, user_id) as uow:
        pending = await create_pending(uow, "delete_task", {"task_id": task_id}, summary="?")
        await uow.commit()
    question = NotionDeletion(pending_id=pending.id, titles=["Отчёт"])
    await ask_deletion(chat.bot, session_factory, user_id, question)
    [asked] = chat.seen()

    await chat.write("/projects")
    await brief(chat)
    assert asked in chat.seen()

    await chat.press("reject:")
    await chat.write("/projects")
    assert asked not in chat.seen()


async def test_a_request_done_in_part_stays(session_factory: Factory) -> None:
    chat = Chat(session_factory, create("Купить хлеб", due="2030-01-01"), draft("Никто", "Привет"))

    await chat.write("купить хлеб и напиши Никто привет")

    assert len(await all_tasks(session_factory)) == 1
    request, *answers = chat.seen()
    assert request == "купить хлеб и напиши Никто привет"
    assert any(content.startswith(texts.CALLS_FAILED) for content in answers)


# --- the buttons of a prayer ------------------------------------------------------------------


def prayer_chat(factory: Factory) -> Chat:
    chat = Chat(factory)
    chat.dispatcher.include_router(prayer.create_router())
    return chat


def labels(chat: Chat) -> list[str]:
    return [
        button.text
        for _, markup in chat.telegram.chat.values()
        if isinstance(markup, InlineKeyboardMarkup)
        for row in markup.inline_keyboard
        for button in row
    ]


async def test_marking_a_prayer_and_taking_it_back(today_factory: Factory) -> None:
    chat = prayer_chat(today_factory)
    yesterday = FixedClock(at("15:35", real_today() - timedelta(days=1)))
    await send_prayer_reminders(chat.bot, today_factory, clock=yesterday)
    await chat.write("/projects")
    assert labels(chat) == ["Прочитал"]

    await chat.press("pray:m:")
    assert labels(chat) == ["✅ Аср, 1 из 5", "Отменить"]  # noqa: RUF001
    await chat.press("pray:u:")
    assert labels(chat) == ["Прочитал"]
    await chat.press("pray:m:")

    await chat.write("/week")
    assert chat.seen() == [texts.LIST_EMPTY["week"]]


async def test_a_prayer_pressed_too_early_still_waits(today_factory: Factory) -> None:
    chat = prayer_chat(today_factory)
    tomorrow = FixedClock(at("15:35", real_today() + timedelta(days=1)))
    await send_prayer_reminders(chat.bot, today_factory, clock=tomorrow)

    await chat.press("pray:m:")
    assert last_toast(chat) == texts.PRAYER_NOT_STARTED
    await chat.write("/projects")

    assert labels(chat) == ["Прочитал"]
