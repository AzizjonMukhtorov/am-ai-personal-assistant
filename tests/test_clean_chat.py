"""F-38e: the chat is kept clean: a new message takes the place of the previous ones.

The owner's decisions of 1 January 2027: answers, lists, briefings and the owner's own messages
give way to the next message; reminders and drafts stay till a button under them is pressed;
several tasks of one message come as one list.

Telegram is a fake that keeps the chat as the owner sees it: what is sent, edited and deleted.
"""
# ruff: noqa: RUF003 - Russian button labels in the comments.

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import (
    DeleteMessage,
    DeleteMessages,
    EditMessageReplyMarkup,
    EditMessageText,
    SendMessage,
    TelegramMethod,
)
from aiogram.types import Chat as TelegramChat
from aiogram.types import InlineKeyboardMarkup, Message, ReplyKeyboardMarkup
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import AIReply
from app.ai.stt import Transcript
from app.bot import texts
from app.bot.clean_chat import install
from app.db.models import ChatMessage
from app.main import build, close
from app.scheduler.jobs import (
    send_delayed_messages,
    send_due_reminders,
    send_morning_briefing,
)
from app.services.clock import FixedClock
from app.services.tasks.service import complete_task
from app.services.uow import UnitOfWork
from tests.test_commands import Harness as CommandHarness
from tests.test_drafts import add, draft
from tests.test_main import settings
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    all_tasks,
    calls_reply,
    create,
    make_task,
    migrated,
    owner_id,
    session_factory,
)
from tests.test_voice import HEARD, HEARD_OK, FakeSTT
from tests.test_whitelist import OWNER_ID, STRANGER_ID, FakeTelegram

Factory = async_sessionmaker[AsyncSession]


class Telegram(FakeTelegram):
    """The owner's chat: message ID -> text and buttons, as they are now."""

    def __init__(self) -> None:
        super().__init__()
        self.chat: dict[int, tuple[str, Any]] = {}
        self.next_id = 1
        self.fail: Callable[[TelegramMethod[Any]], Exception | None] = lambda _: None

    def put(self, content: str, markup: Any = None) -> int:
        message_id, self.next_id = self.next_id, self.next_id + 1
        self.chat[message_id] = (content, markup)
        return message_id

    async def make_request(
        self, bot: Bot, method: TelegramMethod[Any], timeout: int | None = None
    ) -> Any:
        error = self.fail(method)
        if error is not None:
            raise error
        self.requests.append(method)
        if isinstance(method, SendMessage):
            mine = int(method.chat_id) == OWNER_ID
            return Message(
                message_id=self.put(method.text, method.reply_markup) if mine else 1,
                date=datetime.now(UTC),
                chat=TelegramChat(id=int(method.chat_id), type="private"),
                text=method.text,
            )
        if isinstance(method, DeleteMessages):
            for message_id in method.message_ids:
                self.chat.pop(message_id, None)
        if isinstance(method, DeleteMessage):
            self.chat.pop(method.message_id, None)
        if isinstance(method, EditMessageReplyMarkup | EditMessageText):
            assert method.message_id is not None
            content, _ = self.chat[method.message_id]
            if isinstance(method, EditMessageText):
                content = method.text
            self.chat[method.message_id] = (content, method.reply_markup)
        return True


class Chat(CommandHarness):
    """The bot with the clean chat on."""

    def __init__(self, factory: Factory, *calls: Any, heard: Transcript = HEARD_OK) -> None:
        super().__init__(factory)
        self.factory = factory
        self.ai.reply = calls_reply(*calls)
        self.telegram: Telegram = Telegram()
        self.bot = Bot(token="123456:AAH-test-token-for-clean", session=self.telegram)
        self.dispatcher.workflow_data["stt"] = FakeSTT(heard)
        self.restart()

    def restart(self) -> None:
        install(self.bot, self.dispatcher, self.factory, owner_telegram_id=OWNER_ID)

    async def owner(self, *, sender: int = OWNER_ID, **content: Any) -> int:
        """A message of the owner; its ID."""
        message_id = self.telegram.put(content.get("text", "<voice>"))
        await self.dispatcher.feed_raw_update(
            self.bot,
            {
                "update_id": message_id,
                "message": {
                    "message_id": message_id,
                    "date": 1_700_000_000,
                    "chat": {"id": sender, "type": "private"},
                    "from": {"id": sender, "is_bot": False, "first_name": "Test"},
                    **content,
                },
            },
        )
        return message_id

    async def write(self, content: str) -> int:
        return await self.owner(text=content)

    async def voice(self) -> int:
        return await self.owner(
            voice={"file_id": "v", "file_unique_id": "u", "duration": 7, "mime_type": "audio/ogg"}
        )

    async def press(self, prefix: str) -> None:
        """Press the first button in the chat whose data starts with `prefix`."""
        message_id, data = next(
            (message_id, button.callback_data)
            for message_id, (_, markup) in self.telegram.chat.items()
            if isinstance(markup, InlineKeyboardMarkup)
            for row in markup.inline_keyboard
            for button in row
            if (button.callback_data or "").startswith(prefix)
        )
        content, markup = self.telegram.chat[message_id]
        await self.dispatcher.feed_raw_update(
            self.bot,
            {
                "update_id": 10_000 + len(self.telegram.requests),
                "callback_query": {
                    "id": "cb",
                    "from": {"id": OWNER_ID, "is_bot": False, "first_name": "Test"},
                    "chat_instance": "ci",
                    "data": data,
                    "message": {
                        "message_id": message_id,
                        "date": 1_700_000_000,
                        "chat": {"id": OWNER_ID, "type": "private"},
                        "from": {"id": 1, "is_bot": True, "first_name": "Bot"},
                        "text": content,
                        "reply_markup": markup.model_dump(mode="json", exclude_none=True),
                    },
                },
            },
        )

    def seen(self) -> list[str]:
        """The texts in the chat, without the message that holds the menu."""
        return [
            content
            for content, markup in self.telegram.chat.values()
            if not isinstance(markup, ReplyKeyboardMarkup)
        ]

    def menus(self) -> list[str]:
        return [
            content
            for content, markup in self.telegram.chat.values()
            if isinstance(markup, ReplyKeyboardMarkup)
        ]


async def remind(chat: Chat, title: str = "Созвон") -> None:
    """A reminder of a new task reaches the chat."""
    soon = datetime.now(UTC) + timedelta(days=1)
    task_id = await make_task(chat.factory, title)
    user_id = await owner_id(chat.factory)
    async with chat.factory() as session:
        await session.execute(
            text("INSERT INTO reminders (user_id, task_id, remind_at) VALUES (:u, :t, :at)"),
            {"u": user_id, "t": task_id, "at": soon},
        )
        await session.commit()
    await send_due_reminders(chat.bot, chat.factory, clock=FixedClock(soon))


async def brief(chat: Chat) -> None:
    await send_morning_briefing(chat.bot, chat.factory, await owner_id(chat.factory))


# --- one message takes the place of another ---------------------------------------------------


async def test_the_answer_replaces_the_owner_message(session_factory: Factory) -> None:  # noqa: F811
    chat = Chat(session_factory, create("Купить хлеб", due="2030-01-01"))

    await chat.write("купить хлеб")

    [card] = chat.seen()
    assert "Купить хлеб" in card


async def test_voice_and_what_was_heard_give_way_to_the_task(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory, create("Позвонить Фаридуну", due="2030-01-01"))

    await chat.voice()

    [card] = chat.seen()
    assert "Позвонить Фаридуну" in card
    # It was shown while the model was thinking.
    assert any(HEARD in message.text for message in chat.sent())


async def test_the_next_answer_replaces_the_previous_one(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory, create("Купить хлеб", due="2030-01-01"))
    await chat.write("купить хлеб")

    await chat.write("/projects")

    [answer] = chat.seen()
    assert "Купить хлеб" not in answer


async def test_all_answers_to_one_message_stay_together(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory, create("Купить хлеб"))

    await chat.write("купить хлеб")

    card, question = chat.seen()
    assert "Купить хлеб" in card
    assert "срок" in question.lower()


async def test_a_briefing_replaces_the_previous_answer(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    await chat.write("/projects")

    await brief(chat)

    assert chat.seen() == [texts.MORNING_FREE]


async def test_it_works_after_a_restart(session_factory: Factory) -> None:  # noqa: F811
    chat = Chat(session_factory)
    await chat.write("/projects")
    again = Chat(session_factory)
    again.telegram.chat, again.telegram.next_id = chat.telegram.chat, chat.telegram.next_id

    await again.write("/today")

    assert again.seen() == [texts.LIST_EMPTY["today"]]


# --- nothing is lost --------------------------------------------------------------------------


async def test_a_message_the_bot_could_not_handle_stays_till_the_next(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    chat.ai.reply = AIReply(ok=False, error="модель недоступна")

    await chat.write("длинный важный текст")
    assert chat.seen() == ["длинный важный текст", "модель недоступна"]

    await chat.write("/today")
    assert chat.seen() == [texts.LIST_EMPTY["today"]]


async def test_an_unrecognized_voice_stays(session_factory: Factory) -> None:  # noqa: F811
    chat = Chat(session_factory, heard=Transcript(ok=False, error="не расслышал"))

    await chat.voice()

    assert chat.seen() == ["<voice>", "не расслышал"]


async def test_a_heard_voice_the_model_did_not_answer_stays(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    chat.ai.reply = AIReply(ok=False, error="модель недоступна")

    await chat.voice()

    assert chat.seen() == ["<voice>", "модель недоступна"]


async def test_nothing_is_deleted_before_the_answer_is_there(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    await chat.write("/projects")
    before = chat.seen()
    chat.telegram.fail = lambda method: (
        TelegramNetworkError(method=method, message="no network")
        if isinstance(method, SendMessage)
        else None
    )

    with pytest.raises(TelegramNetworkError):
        await chat.write("/today")

    assert chat.seen() == [*before, "/today"]


async def test_a_failed_deletion_breaks_nothing_and_is_tried_again(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    chat.telegram.fail = lambda method: (
        TelegramNetworkError(method=method, message="no network")
        if isinstance(method, DeleteMessage | DeleteMessages)
        else None
    )
    await chat.write("/projects")
    assert len(chat.seen()) == 2

    chat.telegram.fail = lambda _: None
    await chat.write("/today")

    assert chat.seen() == [texts.LIST_EMPTY["today"]]


async def test_one_refused_message_does_not_keep_the_others(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    await chat.write("/projects")
    stuck = max(chat.telegram.chat)

    def refuse(method: TelegramMethod[Any]) -> Exception | None:
        ids = (
            method.message_ids
            if isinstance(method, DeleteMessages)
            else [method.message_id]
            if isinstance(method, DeleteMessage)
            else []
        )
        return TelegramBadRequest(method=method, message="can't") if stuck in ids else None

    chat.telegram.fail = refuse
    await chat.write("/today")

    assert len(chat.seen()) == 2  # the refused one and the answer
    assert "/today" not in chat.seen()


async def test_messages_telegram_no_longer_deletes_are_not_asked_for(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    await chat.write("/projects")
    async with session_factory() as session:
        await session.execute(
            update(ChatMessage)
            .where(ChatMessage.kind == "shown")
            .values(sent_at=datetime.now(UTC) - timedelta(hours=49))
        )
        await session.commit()
    old = set(chat.telegram.chat)

    await chat.write("/today")

    asked = {
        message_id
        for request in chat.telegram.requests
        if isinstance(request, DeleteMessages)
        for message_id in request.message_ids
    }
    assert not asked & {message_id for message_id in old if message_id in chat.telegram.chat}
    async with session_factory() as session:
        kinds = list(await session.scalars(select(ChatMessage.kind)))
    assert sorted(kinds) == ["menu", "shown"]


# --- reminders and drafts wait for a press ----------------------------------------------------


async def test_a_reminder_stays_till_it_is_pressed(session_factory: Factory) -> None:  # noqa: F811
    chat = Chat(session_factory)
    await remind(chat)

    await chat.write("/projects")
    await chat.write("/week")
    reminder, _ = chat.seen()
    assert texts.REMINDER in reminder

    await chat.press("card:")  # «Выполнено»
    await chat.write("/week")
    assert chat.seen() == [texts.LIST_EMPTY["week"]]


async def test_a_reminder_replaces_an_answer(session_factory: Factory) -> None:  # noqa: F811
    chat = Chat(session_factory)
    await chat.write("/projects")

    await remind(chat)

    [reminder] = chat.seen()
    assert texts.REMINDER in reminder


async def test_two_reminders_both_stay(session_factory: Factory) -> None:  # noqa: F811
    chat = Chat(session_factory)
    await remind(chat, "Созвон")
    await remind(chat, "Отчёт")

    await brief(chat)

    assert len([t for t in chat.seen() if texts.REMINDER in t]) == 2


async def test_a_reminder_of_a_task_closed_elsewhere_goes(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    await remind(chat)
    [task] = await all_tasks(session_factory)
    async with UnitOfWork(session_factory, await owner_id(session_factory)) as uow:
        await complete_task(uow, task.id)
        await uow.commit()

    await chat.write("/projects")

    assert not any(texts.REMINDER in t for t in chat.seen())


async def test_a_second_reminder_of_a_task_replaces_the_first(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory)
    await remind(chat)
    later = datetime.now(UTC) + timedelta(days=2)
    async with session_factory() as session:
        await session.execute(
            text(
                "INSERT INTO reminders (user_id, task_id, remind_at)"
                " SELECT user_id, id, :at FROM tasks"
            ),
            {"at": later},
        )
        await session.commit()

    await send_due_reminders(chat.bot, session_factory, clock=FixedClock(later))

    [reminder] = chat.seen()
    assert texts.REMINDER in reminder


async def test_a_draft_stays_till_it_is_put_away(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Алишер", username="alisher")
    chat = Chat(session_factory, draft(intent="Отчёт готов"))

    await chat.write("напиши Алишеру, что отчёт готов")
    await chat.write("/projects")
    drafted, answer = chat.seen()
    assert "Отчёт готов" in drafted

    await chat.press("hide:")
    assert chat.seen() == [answer]


async def test_a_delayed_message_stays_and_its_plan_goes(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add(session_factory, name="Алишер", username="alisher")
    chat = Chat(session_factory, draft(intent="Отчёт готов", send_at="2030-01-01T09:00"))
    await chat.write("в девять напиши Алишеру, что отчёт готов")
    await chat.write("/projects")
    plan, _ = chat.seen()  # the only place to cancel it
    assert "Отчёт готов" in plan

    at = FixedClock(datetime(2030, 1, 1, 4, 0, tzinfo=UTC))
    await send_delayed_messages(chat.bot, session_factory, clock=at)
    await chat.write("/week")

    delivered, answer = chat.seen()
    assert "Отчёт готов" in delivered and delivered != plan
    assert answer == texts.LIST_EMPTY["week"]
    await chat.press("hide:")
    assert chat.seen() == [answer]


async def test_the_plan_made_by_a_press_stays(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Азиз Каримов", username="aziz_k")
    await add(session_factory, name="Азиз Рахимов", username="aziz_r")
    chat = Chat(session_factory, draft("Азиз", "Отчёт готов", send_at="2030-01-01T09:00"))
    await chat.write("в девять напиши Азизу, что отчёт готов")

    await chat.press("to:")
    await chat.write("/projects")

    plan, _ = chat.seen()
    assert "aziz_k" in plan
    await chat.press("unsched:")
    await chat.write("/week")
    assert chat.seen() == [texts.LIST_EMPTY["week"]]


# --- buttons ----------------------------------------------------------------------------------


async def test_a_press_that_only_edits_deletes_nothing(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory, create("Купить хлеб", due="2030-01-01"))
    await chat.write("купить хлеб")

    await chat.press("edit:")

    assert len(chat.seen()) == 1


async def test_a_question_keeps_the_message_it_was_asked_under(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat = Chat(session_factory, create("Купить хлеб", due="2030-01-01"))
    await chat.write("купить хлеб")

    [task] = await all_tasks(session_factory)
    await chat.press(f"card:{task.id}:del")

    assert len(chat.seen()) == 2  # «Не надо» leaves the card where it was


# --- the buttons under the chat ---------------------------------------------------------------


async def test_the_menu_is_always_there(session_factory: Factory) -> None:  # noqa: F811
    chat = Chat(session_factory)

    await chat.write("/projects")
    await chat.write("/today")
    await brief(chat)

    assert chat.menus() == [texts.MENU_ANCHOR]


async def test_help_goes_but_its_menu_stays(session_factory: Factory) -> None:  # noqa: F811
    chat = Chat(session_factory)

    await chat.write("/start")
    [help_text] = chat.seen()
    assert "купить хлеб" in help_text
    assert chat.menus() == [texts.MENU_ANCHOR]

    await chat.write("/today")
    assert chat.seen() == [texts.LIST_EMPTY["today"]]
    assert chat.menus() == [texts.MENU_ANCHOR]


async def test_start_brings_the_menu_anew(session_factory: Factory) -> None:  # noqa: F811
    """The owner has cleared the chat by hand: the bot is not told."""
    chat = Chat(session_factory)
    await chat.write("/today")
    chat.telegram.chat.clear()

    await chat.write("/start")

    assert chat.menus() == [texts.MENU_ANCHOR]


# --- several tasks ----------------------------------------------------------------------------


async def test_several_tasks_are_one_message(session_factory: Factory) -> None:  # noqa: F811
    chat = Chat(
        session_factory, create("Купить хлеб", due="2030-01-01"), create("Сон", due="2030-01-02")
    )

    await chat.write("купить хлеб и лечь спать")

    [listed] = chat.seen()
    assert "1. <b>Купить хлеб</b>" in listed and "2. <b>Сон</b>" in listed


async def test_a_task_of_the_list_is_undone_alone(session_factory: Factory) -> None:  # noqa: F811
    chat = Chat(session_factory, create("Купить хлеб"), create("Сон"))
    await chat.write("купить хлеб и лечь спать")

    await chat.press("undo:")

    bread, sleep = await all_tasks(session_factory)
    assert bread.archived_at is not None and sleep.archived_at is None
    [(_, markup)] = [value for value in chat.telegram.chat.values() if "Сон" in value[0]]
    assert [button.text[:2] for row in markup.inline_keyboard for button in row] == ["2.", "2."]


async def test_a_task_of_the_list_opens_as_a_card(session_factory: Factory) -> None:  # noqa: F811
    chat = Chat(session_factory, create("Купить хлеб"), create("Сон"))
    await chat.write("купить хлеб и лечь спать")

    await chat.press("task:")

    listed, card = chat.seen()
    assert "Сон" in listed
    assert "Купить хлеб" in card and "Сон" not in card


# --- who and what is left alone ---------------------------------------------------------------


async def test_a_stranger_leaves_no_trace(session_factory: Factory) -> None:  # noqa: F811
    chat = Chat(session_factory)

    await chat.owner(sender=STRANGER_ID, text="привет")

    async with session_factory() as session:
        assert list(await session.scalars(select(ChatMessage))) == []
    assert not any(isinstance(r, DeleteMessages) for r in chat.telegram.requests)


async def test_no_text_is_stored(session_factory: Factory) -> None:  # noqa: F811
    assert {column.key for column in ChatMessage.__table__.columns} == {
        "user_id",
        "message_id",
        "kind",
        "turn",
        "subject",
        "sent_at",
    }


async def test_build_switches_it_on(monkeypatch: pytest.MonkeyPatch) -> None:
    installed: list[int] = []
    monkeypatch.setattr(
        "app.main.install_clean_chat",
        lambda bot, dispatcher, factory, *, owner_telegram_id: installed.append(owner_telegram_id),
    )
    components = build(settings())
    try:
        assert installed == [settings().owner_telegram_id]
    finally:
        await close(components)
