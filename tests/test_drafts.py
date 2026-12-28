"""F-56: `draft_message` gives the owner a text and a link button; the owner sends it.

The bot writes to nobody but the owner. A link to a @username opens that chat with the
text, any other recipient gets the chat chooser of Telegram. A guess about the recipient
is confirmed with a button, «дословно» keeps the owner's characters.
"""
# ruff: noqa: RUF001 - Russian messages of the owner.

import logging
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery, EditMessageReplyMarkup, SendMessage
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import AIReply
from app.ai.prompts import SYSTEM_PROMPT
from app.ai.stt import Transcript
from app.db.models import ActionLog, DialogMessage, NotionOutbox, PendingAction, RecipientKind
from app.services.assistant import CallOutcome, execute_calls
from app.services.errors import InvalidInput
from app.services.messages.service import add_recipient
from app.services.results import Draft, RecipientChoice
from app.services.tools import parse_call, tool_definitions
from app.services.users import get_or_create_user
from tests.test_forwarded import ForwardHarness
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    FakeAI,
    Harness,
    all_tasks,
    call,
    calls_reply,
    create,
    migrated,
    owner_id,
    session_factory,
    uow_for,
)
from tests.test_voice import FakeSTT, VoiceHarness
from tests.test_whitelist import OWNER_ID, STRANGER_ID, FakeTelegram

Factory = async_sessionmaker[AsyncSession]

SPECIAL = 'Привет & пока #1 + 2 = 100% "да" «нет» <b>x</b> 👍?\nвторая строка / a=b;c'


async def add(factory: Factory, **fields: Any) -> None:
    user_id = await owner_id(factory)
    async with uow_for(factory, user_id) as uow:
        await add_recipient(uow, **fields)
        await uow.commit()


def draft(recipient: str = "Алишер", intent: str = "Опоздаю", **arguments: Any) -> Any:
    return call("draft_message", recipient=recipient, intent=intent, **arguments)


async def run(factory: Factory, *calls: Any, said: str | None = None) -> list[CallOutcome]:
    user_id = await owner_id(factory)
    async with uow_for(factory, user_id) as uow:
        outcomes = await execute_calls(uow, calls, said=said)
        await uow.commit()
    return outcomes


async def one_draft(factory: Factory, *calls: Any, said: str | None = None) -> Draft:
    outcomes = await run(factory, *calls, said=said)
    assert outcomes[0].error is None, outcomes[0].error
    result = outcomes[0].result
    assert isinstance(result, Draft)
    return result


class Chat(Harness):
    """The bot with the model prepared to propose `calls`."""

    def __init__(self, factory: Factory, *calls: Any) -> None:
        super().__init__(factory, FakeAI(calls_reply(*calls)))
        self._press_id = 1000

    async def press(self, data: str, *, sender: int = OWNER_ID) -> None:
        self._press_id += 1
        await self.dispatcher.feed_raw_update(
            self.bot,
            {
                "update_id": self._press_id,
                "callback_query": {
                    "id": f"cb-{self._press_id}",
                    "from": {"id": sender, "is_bot": False, "first_name": "Test"},
                    "chat_instance": "ci-1",
                    "data": data,
                    "message": {
                        "message_id": 1,
                        "date": 1_700_000_000,
                        "chat": {"id": sender, "type": "private"},
                        "from": {"id": 1, "is_bot": True, "first_name": "Bot"},
                        "text": "choice",
                    },
                },
            },
        )

    def toasts(self) -> list[str]:
        return [r.text or "" for r in self.telegram.requests if isinstance(r, AnswerCallbackQuery)]


def buttons(message: SendMessage) -> list[InlineKeyboardButton]:
    markup = message.reply_markup
    if not isinstance(markup, InlineKeyboardMarkup):
        return []
    return [button for row in markup.inline_keyboard for button in row]


def urls(harness: Harness) -> list[str]:
    return [button.url for message in harness.sent() for button in buttons(message) if button.url]


def choices(harness: Harness) -> list[str]:
    return [
        button.callback_data
        for message in harness.sent()
        for button in buttons(message)
        if button.callback_data and button.callback_data.startswith("to:")
    ]


def texts_of(harness: Harness) -> str:
    return "\n".join(message.text for message in harness.sent())


def carried(url: str) -> str:
    """The text a link puts into the input field, decoded as Telegram does it."""
    query = urlsplit(url).query
    [value] = parse_qs(query, keep_blank_values=True, strict_parsing=True)["text"]
    return value


# --- the link -----------------------------------------------------------------------------------


async def test_link_to_a_username_opens_the_chat_with_the_text(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add(session_factory, name="Алишер", username="alisher")
    chat = Chat(session_factory, draft(intent="Встреча переносится на 15:00"))

    await chat.say("напиши Алишеру, что встреча переносится на 15:00")

    [url] = urls(chat)
    assert url.startswith("https://t.me/alisher?text=")
    assert carried(url) == "Встреча переносится на 15:00"
    [message] = chat.sent()
    assert "Алишер" in message.text and "@alisher" in message.text
    assert "Встреча переносится на 15:00" in message.text


async def test_text_is_encoded_whole_and_shown_as_text(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Алишер", username="alisher")
    chat = Chat(session_factory, draft(intent=SPECIAL))

    await chat.say("напиши Алишеру")

    [url] = urls(chat)
    assert url == "https://t.me/alisher?text=" + quote(SPECIAL, safe="")
    assert carried(url) == SPECIAL
    [message] = chat.sent()
    assert "&lt;b&gt;x&lt;/b&gt;" in message.text
    assert "<b>" not in message.text


@pytest.mark.parametrize(
    "fields",
    [
        {"name": "Алишер"},
        {"name": "Алишер", "username": "t.me/+AbCd_123-x", "kind": RecipientKind.GROUP},
    ],
    ids=["no username", "invite link"],
)
async def test_without_a_username_the_link_opens_the_chat_chooser(
    session_factory: Factory,  # noqa: F811
    fields: dict[str, Any],
) -> None:
    await add(session_factory, **fields)

    result = await one_draft(session_factory, draft(intent=SPECIAL))

    assert result.url == "https://t.me/share/url?url=&text=" + quote(SPECIAL, safe="")
    assert result.recipient == "Алишер"
    assert result.username is None


async def test_the_current_username_is_used(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Алишер", username="old_name")
    await add(session_factory, name="Алишер", username="new_name")

    result = await one_draft(session_factory, draft())

    assert result.url is not None and result.url.startswith("https://t.me/new_name?text=")


async def test_a_draft_changes_no_data(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Алишер", username="alisher")
    async with session_factory() as session:
        logged = await session.scalar(select(func.count()).select_from(ActionLog))

    await one_draft(session_factory, draft())

    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(ActionLog)) == logged
        assert await session.scalar(select(func.count()).select_from(NotionOutbox)) == 0


# --- nothing but the owner ----------------------------------------------------------------------


async def test_the_bot_writes_to_the_owner_only(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Алишер", username="alisher")
    await add(session_factory, name="Команда", username="soft_team", kind=RecipientKind.GROUP)
    await add(session_factory, name="Азиза", username="aziza")
    chat = Chat(session_factory, draft(), draft("Команда"), draft("Азиз"))

    await chat.say("напиши Алишеру, команде и Азизу, что опоздаю")
    for data in choices(chat):
        await chat.press(data)

    allowed = (SendMessage, AnswerCallbackQuery, EditMessageReplyMarkup)
    assert all(isinstance(request, allowed) for request in chat.telegram.requests)
    assert {message.chat_id for message in chat.sent()} == {OWNER_ID}


# --- who the message is for ---------------------------------------------------------------------


async def test_an_alias_needs_no_question(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Мадина", username="madina", aliases=["жена"])

    result = await one_draft(session_factory, draft("жена"))

    assert (result.recipient, result.username) == ("Мадина", "madina")


async def test_one_guess_is_confirmed_with_a_button(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Азиза", username="aziza")
    chat = Chat(session_factory, draft("Азиз", "Буду в 5"))

    await chat.say("напиши Азизу, что буду в 5")

    assert urls(chat) == []
    [data] = choices(chat)
    [question] = chat.sent()
    assert "Азиз" in question.text
    assert any("Азиза" in b.text and "@aziza" in b.text for b in buttons(question))

    await chat.press(data)

    [url] = urls(chat)
    assert url.startswith("https://t.me/aziza?text=") and carried(url) == "Буду в 5"
    assert "@aziza" in chat.sent()[-1].text


async def test_several_recipients_are_offered(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Анвар Каримов", username="anvar_k")
    await add(session_factory, name="Анвар Саидов")
    outcomes = await run(session_factory, draft("Анвар"))

    result = outcomes[0].result
    assert isinstance(result, RecipientChoice)
    assert [c.name for c in result.candidates] == ["Анвар Каримов", "Анвар Саидов"]
    chat = Chat(session_factory, draft("Анвар"))
    await chat.say("напиши Анвару")
    assert urls(chat) == []
    second = choices(chat)[1]
    await chat.press(second)
    [url] = urls(chat)
    assert url.startswith("https://t.me/share/url?")
    assert "Анвар Саидов" in chat.sent()[-1].text


async def test_an_unknown_recipient_is_explained(session_factory: Factory) -> None:  # noqa: F811
    chat = Chat(session_factory, draft("Бахтиёр"), create("Остаётся"))

    await chat.say("напиши Бахтиёру, что опоздаю, и запиши задачу")

    assert urls(chat) == [] and choices(chat) == []
    assert "получател" in texts_of(chat) and "добавь" in texts_of(chat)
    assert [task.title for task in await all_tasks(session_factory)] == ["Остаётся"]


async def test_recipients_of_another_user_are_not_seen(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Алишер", username="alisher")
    async with session_factory() as session:
        stranger = await get_or_create_user(session, telegram_id=STRANGER_ID)

    async with uow_for(session_factory, stranger.id) as uow:
        [outcome] = await execute_calls(uow, [draft()])

    assert isinstance(outcome.error, InvalidInput)


# --- the choice buttons -------------------------------------------------------------------------


async def asked(factory: Factory) -> tuple[Chat, str]:
    await add(factory, name="Азиза", username="aziza")
    chat = Chat(factory, draft("Азиз"))
    await chat.say("напиши Азизу, что опоздаю")
    [data] = choices(chat)
    return chat, data


async def test_a_second_press_sends_no_second_draft(session_factory: Factory) -> None:  # noqa: F811
    chat, data = await asked(session_factory)

    await chat.press(data)
    sent = len(chat.sent())
    await chat.press(data)

    assert len(chat.sent()) == sent
    assert "уже" in chat.toasts()[-1]


async def test_an_expired_choice_gives_nothing(session_factory: Factory) -> None:  # noqa: F811
    chat, data = await asked(session_factory)
    async with session_factory() as session:
        await session.execute(
            update(PendingAction).values(expires_at=PendingAction.expires_at - timedelta(days=1))
        )
        await session.commit()

    await chat.press(data)

    assert urls(chat) == []
    assert chat.toasts()[-1]


async def test_a_foreign_or_forged_press_gives_nothing(session_factory: Factory) -> None:  # noqa: F811
    chat, data = await asked(session_factory)
    prefix, pending, _ = data.split(":")
    async with session_factory() as session:
        stranger = await get_or_create_user(session, telegram_id=STRANGER_ID)
    async with uow_for(session_factory, stranger.id) as uow:
        await add_recipient(uow, name="Чужой", username="stranger_x")
        await uow.commit()

    for forged in (
        f"{prefix}:{pending}:999999",
        f"{prefix}:{'0' * 32}:1",
        f"{prefix}:x:1",
        f"{prefix}:{pending}",
    ):
        await chat.press(forged)
    await chat.press(data, sender=STRANGER_ID)

    assert urls(chat) == []


async def test_a_choice_cannot_be_confirmed_as_an_action(session_factory: Factory) -> None:  # noqa: F811
    chat, _ = await asked(session_factory)
    async with session_factory() as session:
        [row] = await session.scalars(select(PendingAction))

    await chat.press(f"confirm:{row.id}")

    assert urls(chat) == []


async def test_a_press_takes_the_username_of_that_moment(session_factory: Factory) -> None:  # noqa: F811
    chat, data = await asked(session_factory)
    await add(session_factory, name="Азиза", username="aziza_new")

    await chat.press(data)

    [url] = urls(chat)
    assert url.startswith("https://t.me/aziza_new?text=")


# --- «дословно» ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "proposed", "expected"),
    [
        (
            "Напиши Алишеру дословно: превет,  буду в 5 :) ёлки",
            "Привет, буду в 5",
            "превет,  буду в 5 :) ёлки",
        ),
        (
            "напиши Алишеру дословно:\nпервая строка\n\n  вторая & 100%",
            "первая строка вторая",
            "первая строка\n\n  вторая & 100%",
        ),
        ("напиши Алишеру дословно: «ок, жду.»", "Ок, жду", "ок, жду."),
        ("напиши Алишеру дословно: «Логотип» готов", "Логотип готов", "«Логотип» готов"),
        ("напиши Алишеру дословно «приду поздно»", "Приду поздно", "приду поздно"),
        ("напиши Алишеру дословно приду поздно!", "Приду поздно.", "приду поздно!"),
        ("напиши Алишеру слово в слово: где ты", "Где ты?", "где ты"),
        ("напиши Алишеру: где ты, дословно", "где ты", "где ты"),
        ("дословно напиши Алишеру: жду внизу", "жду снизу", "жду внизу"),
        (
            "напиши Алишеру дословно встреча в офисе: кабинет 3",
            "Встреча в офисе: кабинет 3",
            "встреча в офисе: кабинет 3",
        ),
    ],
)
async def test_verbatim_keeps_the_owners_characters(
    session_factory: Factory,  # noqa: F811
    said: str,
    proposed: str,
    expected: str,
) -> None:
    await add(session_factory, name="Алишер", username="alisher")

    # The word decides, whatever the model puts into the flag.
    for flag in (True, False):
        result = await one_draft(session_factory, draft(intent=proposed, verbatim=flag), said=said)
        assert result.text == expected
        assert result.verbatim


@pytest.mark.parametrize(
    ("said", "proposed"),
    [
        ("напиши Алишеру дословно то что я говорил утром", "Я буду позже"),
        ("напиши Алишеру дословно приду не поздно", "поздно"),
        ("нет, дословно", "Приду поздно"),
    ],
)
async def test_verbatim_words_that_cannot_be_told_apart_are_refused(
    session_factory: Factory,  # noqa: F811
    said: str,
    proposed: str,
) -> None:
    await add(session_factory, name="Алишер", username="alisher")
    chat = Chat(session_factory, draft(intent=proposed, verbatim=True))

    await chat.say(said)

    assert urls(chat) == []
    assert "дословно:" in texts_of(chat)


async def test_verbatim_among_other_calls_takes_the_quoted_words(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add(session_factory, name="Алишер", username="alisher")
    said = "напиши Алишеру дословно «приду в 5», и запиши задачу купить хлеб"

    outcomes = await run(
        session_factory,
        draft(intent="Приду в 5", verbatim=True),
        create("Купить хлеб"),
        said=said,
    )

    result = outcomes[0].result
    assert isinstance(result, Draft) and result.text == "приду в 5"
    assert outcomes[1].error is None


async def test_without_the_word_the_models_text_is_used(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Алишер", username="alisher")

    result = await one_draft(
        session_factory,
        draft(intent="Встреча переносится на 15:00."),
        said="напиши Алишеру: встреча в 3",
    )

    assert result.text == "Встреча переносится на 15:00."
    assert not result.verbatim


async def test_verbatim_from_a_voice_message_keeps_the_transcript(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add(session_factory, name="Алишер", username="alisher")
    heard = "Напиши Алишеру дословно: я уже еду"
    ai = FakeAI(calls_reply(draft(intent="Я уже в пути", verbatim=True)))
    harness = VoiceHarness(session_factory, ai, FakeSTT(Transcript(ok=True, text=heard)))

    await harness.voice()

    [url] = urls(harness)
    assert carried(url) == "я уже еду"


async def test_verbatim_survives_the_choice_of_a_recipient(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Азиза", username="aziza")
    chat = Chat(session_factory, draft("Азиз", "Привет", verbatim=True))

    await chat.say("напиши Азизу дословно: превет")
    [data] = choices(chat)
    await chat.press(data)

    [url] = urls(chat)
    assert carried(url) == "превет"


# --- long texts ---------------------------------------------------------------------------------


async def test_a_text_too_long_for_a_button_is_sent_whole(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Алишер", username="alisher")
    long = ("длинное сообщение " * 100).strip() + " конец"
    chat = Chat(session_factory, draft(intent=long))

    await chat.say("напиши Алишеру")

    assert urls(chat) == ["https://t.me/alisher"]
    assert any(long in message.text for message in chat.sent())
    assert "длинн" in texts_of(chat).replace(long, "")
    assert all(len(message.text) <= 4096 + len("<pre></pre>") for message in chat.sent())


async def test_header_and_text_over_one_message_are_split(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Алишер", username="alisher")
    long = "a" * 4060
    chat = Chat(session_factory, draft(intent=long))

    await chat.say("напиши Алишеру")

    assert len(chat.sent()) == 2
    assert "@alisher" in chat.sent()[0].text
    assert long in chat.sent()[1].text
    [url] = urls(chat)
    assert carried(url) == long


async def test_a_text_over_a_telegram_message_is_refused(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Алишер", username="alisher")

    [outcome] = await run(session_factory, draft(intent="a" * 4097))

    assert isinstance(outcome.error, InvalidInput)


class NoLinkButtons(FakeTelegram):
    """Telegram refusing every message with a link button."""

    async def make_request(self, bot: Any, method: Any, timeout: Any = None) -> Any:
        markup = getattr(method, "reply_markup", None)
        if isinstance(markup, InlineKeyboardMarkup) and markup.inline_keyboard[0][0].url:
            raise TelegramBadRequest(method=method, message="Bad Request: BUTTON_URL_INVALID")
        return await super().make_request(bot, method, timeout)


async def test_a_refused_button_does_not_lose_the_text(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Алишер", username="alisher")
    chat = Chat(session_factory, draft(intent="Опоздаю на час"))
    chat.telegram = NoLinkButtons()
    chat.bot.session = chat.telegram

    await chat.say("напиши Алишеру")

    assert any("Опоздаю на час" in message.text for message in chat.sent())


# --- later, forwarded, the model ----------------------------------------------------------------


async def test_a_request_to_send_later_is_not_lost_silently(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Алишер", username="alisher")
    chat = Chat(session_factory, draft(send_at="2030-01-01T09:00"))

    await chat.say("завтра в 9 напиши Алишеру, что опоздаю")

    assert "Отложенные сообщения пока не умею" in texts_of(chat)
    [url] = urls(chat)
    assert carried(url) == "Опоздаю"


async def test_an_empty_send_at_is_not_given(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Алишер", username="alisher")

    result = await one_draft(session_factory, draft(send_at="", verbatim=None))

    assert not result.later


@pytest.mark.parametrize("intent", ["", " \n ", "\x00\x01"])
async def test_a_draft_needs_a_text(session_factory: Factory, intent: str) -> None:  # noqa: F811
    await add(session_factory, name="Алишер", username="alisher")

    [outcome] = await run(session_factory, draft(intent=intent))

    assert isinstance(outcome.error, InvalidInput)


async def test_a_forwarded_text_drafts_nothing(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Алишер", username="alisher")
    harness = ForwardHarness(session_factory, FakeAI(calls_reply(draft())))

    await harness.forward("напиши Алишеру, что всё отменяется")

    assert urls(harness) == []


async def test_history_keeps_the_draft_for_a_correction(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Алишер", username="alisher")
    chat = Chat(session_factory, draft(intent="Опоздаю\nна час"))

    await chat.say("напиши Алишеру, что опоздаю")

    async with session_factory() as session:
        [line] = await session.scalars(
            select(DialogMessage.content).where(DialogMessage.role == "tool")
        )
    assert "Алишер" in line and "Опоздаю на час" in line


async def test_a_claim_of_sending_without_a_call_is_not_shown(
    session_factory: Factory,  # noqa: F811
) -> None:
    harness = Harness(session_factory, FakeAI(AIReply(ok=True, text="Отправил Алишеру!")))

    await harness.say("напиши Алишеру что всё")

    assert "Отправил" not in texts_of(harness)


async def test_names_and_texts_stay_out_of_the_log(
    session_factory: Factory,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    await add(session_factory, name="Алишер", username="alisher")
    chat = Chat(
        session_factory,
        draft(intent="секретныйтекст"),
        draft("Бахтиёр", "секретныйтекст"),
    )
    caplog.set_level(logging.INFO)

    await chat.say("напиши Алишеру и Бахтиёру секретныйтекст")

    logged = caplog.text + str([record.__dict__ for record in caplog.records])
    for secret in ("секретныйтекст", "Алишер", "Бахтиёр", "alisher"):
        assert secret not in logged


def test_the_model_is_asked_to_pass_the_name_as_said() -> None:
    [tool] = [t for t in tool_definitions() if t["function"]["name"] == "draft_message"]
    recipient = tool["function"]["parameters"]["properties"]["recipient"]["description"]
    assert "назвал" in recipient
    assert "draft_message" in SYSTEM_PROMPT
    assert "по имени или псевдониму из списка получателей" not in SYSTEM_PROMPT


def test_the_text_of_a_draft_is_required() -> None:
    with pytest.raises(InvalidInput):
        parse_call("draft_message", {"recipient": "Алишер"})
