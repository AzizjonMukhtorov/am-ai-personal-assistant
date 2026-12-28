"""Review of F-56: a «дословно» draft has exactly the owner's words, and no draft is lost.

Where the owner's words start or end is not clear, the bot asks to repeat instead of
guessing. A draft with the model's words never says «дословно».
"""
# ruff: noqa: RUF001 - Russian messages of the owner.

import asyncio
import re
from datetime import timedelta
from typing import Any

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMessage
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import AIReply
from app.ai.stt import Transcript
from app.bot import texts
from app.db.models import DialogMessage, PendingAction, Recipient
from app.services.messages.service import add_recipient
from app.services.pending.service import create_pending
from app.services.results import Draft
from app.services.users import get_or_create_user
from tests.test_drafts import (
    Chat,
    NoLinkButtons,
    add,
    asked,
    carried,
    choices,
    draft,
    one_draft,
    run,
    texts_of,
    urls,
)
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    FakeAI,
    Harness,
    all_tasks,
    calls_reply,
    create,
    migrated,
    owner_id,
    session_factory,
    uow_for,
)
from tests.test_voice import FakeSTT, VoiceHarness
from tests.test_whitelist import STRANGER_ID, FakeTelegram

Factory = async_sessionmaker[AsyncSession]


async def people(factory: Factory, *names: str) -> None:
    for number, name in enumerate(names):
        await add(factory, name=name, username=f"person_{number}")


def drafts(outcomes: list[Any]) -> list[str]:
    """The texts of the drafts; every one of them must be verbatim."""
    found = []
    for outcome in outcomes:
        if isinstance(outcome.result, Draft):
            assert outcome.result.verbatim
            found.append(outcome.result.text)
    return found


# --- «дословно»: the owner's words or a question ------------------------------------------------


@pytest.mark.parametrize(
    ("said", "proposed", "expected"),
    [
        # The colon is inside the text.
        (
            "дословно напиши Алишеру встреча в офисе: кабинет 3",
            "Встреча в офисе: кабинет 3",
            "встреча в офисе: кабинет 3",
        ),
        ("напиши Алишеру дословно: адрес: Рудаки 5: вход слева", "Рудаки", None),
        # The minus and the marks of a list belong to the text.
        ("напиши Алишеру дословно -5 градусов", "-5 градусов", "-5 градусов"),
        ("напиши Алишеру дословно -5 градусов", "5 градусов", "-5 градусов"),
        ("напиши Алишеру дословно\n- хлеб\n- молоко", "- хлеб\n- молоко", "- хлеб\n- молоко"),
        ("напиши Алишеру дословно: - хлеб\n- молоко", "- хлеб\n- молоко", "- хлеб\n- молоко"),
        ("напиши Алишеру дословно — приду поздно", "Приду поздно", "приду поздно"),
        # Quotes inside the text are a part of it.
        ("напиши Алишеру дословно: он сказал «да» и ушёл", "да", "он сказал «да» и ушёл"),
        ("напиши Алишеру дословно: «он сказал «да» и ушёл»", "да", "он сказал «да» и ушёл"),
        # Other ways to say it.
        ("дословно напиши Алишеру: превет", "Привет", "превет"),
        ("завтра в 9:00 напиши Алишеру дословно: превет", "Привет", "превет"),
        ("напиши ему дословно: превет", "Привет", "превет"),
        ("напиши дословно «превет» Алишеру", "Привет", "превет"),
        ("напиши Алишеру: превет, дословно", "превет", "превет"),
    ],
)
async def test_the_whole_text_is_taken(
    session_factory: Factory,  # noqa: F811
    said: str,
    proposed: str,
    expected: str | None,
) -> None:
    await people(session_factory, "Алишер")
    expected = expected or said.split("дословно: ")[1]

    for flag in (True, False):
        result = await one_draft(session_factory, draft(intent=proposed, verbatim=flag), said=said)
        assert (result.text, result.verbatim) == (expected, True)


@pytest.mark.parametrize(
    ("said", "proposed"),
    [
        ("дословно напиши Алишеру встреча в офисе: кабинет 3", "кабинет 3"),
        ("напиши Алишеру, что нужно перевести дословно: договор и акт", "договор и акт"),
        ("напиши Алишеру: переведи дословно: договор и акт", "договор и акт"),
        ("напиши Алишеру дословно встреча «Логотип» готова", "Логотип"),
        ("напиши Алишеру дословно завтра в 9: встреча", "встреча"),
    ],
)
async def test_a_part_of_the_text_never_passes_for_all_of_it(
    session_factory: Factory,  # noqa: F811
    said: str,
    proposed: str,
) -> None:
    await people(session_factory, "Алишер")
    chat = Chat(session_factory, draft(intent=proposed, verbatim=True))

    await chat.say(said)

    assert urls(chat) == []
    assert "дословно:" in texts_of(chat) and "кавычки" in texts_of(chat)


@pytest.mark.parametrize("flag", [True, False])
async def test_two_drafts_do_not_swap_their_words(
    session_factory: Factory,  # noqa: F811
    flag: bool,
) -> None:
    await people(session_factory, "Анвар", "Алишер")
    said = "напиши Анвару дословно «готово?», а Алишеру дословно «готово»"

    outcomes = await run(
        session_factory,
        draft("Анвар", "Готово?", verbatim=flag),
        draft("Алишер", "Готово", verbatim=flag),
        said=said,
    )

    assert drafts(outcomes) == ["готово?", "готово"]


@pytest.mark.parametrize("flag", [True, False])
async def test_one_text_for_two_recipients(session_factory: Factory, flag: bool) -> None:  # noqa: F811
    await people(session_factory, "Анвар", "Алишер")

    outcomes = await run(
        session_factory,
        draft("Анвар", "Привет", verbatim=flag),
        draft("Алишер", "Привет", verbatim=flag),
        said="напиши Анвару и Алишеру дословно: превет",
    )

    assert drafts(outcomes) == ["превет", "превет"]


@pytest.mark.parametrize("flag", [True, False])
async def test_quoted_words_among_other_calls_do_not_need_the_flag(
    session_factory: Factory,  # noqa: F811
    flag: bool,
) -> None:
    await people(session_factory, "Алишер")

    outcomes = await run(
        session_factory,
        draft(intent="Привет, буду в 5", verbatim=flag),
        create("Купить хлеб"),
        said="напиши Алишеру дословно: «превет, буду в 5», и запиши задачу купить хлеб",
    )

    assert drafts(outcomes) == ["превет, буду в 5"]
    assert outcomes[1].error is None


async def test_words_with_no_clear_end_among_other_calls_are_asked_for(
    session_factory: Factory,  # noqa: F811
) -> None:
    await people(session_factory, "Алишер")
    chat = Chat(session_factory, draft(intent="Привет, буду в 5"), create("Купить хлеб"))

    await chat.say("напиши Алишеру дословно: превет, буду в 5, и запиши задачу купить хлеб")

    assert urls(chat) == []
    assert "кавычки" in texts_of(chat)
    assert [task.title for task in await all_tasks(session_factory)] == ["Купить хлеб"]


@pytest.mark.parametrize(
    "said",
    [
        "напиши Алишеру, чтобы перевёл договор дословно",
        "запиши задачу перевести текст дословно, и напиши Алишеру, что жду договор",
    ],
)
async def test_the_models_words_are_not_called_verbatim(
    session_factory: Factory,  # noqa: F811
    said: str,
) -> None:
    await people(session_factory, "Алишер")
    chat = Chat(session_factory, draft(intent="Жду договор"), create("Перевести текст"))

    await chat.say(said)

    [url] = urls(chat)
    assert carried(url) == "Жду договор"
    shown = next(m.text for m in chat.sent() if "Жду договор" in m.text)
    assert "Черновик для Алишер (@person_0) —" in shown  # not «…, дословно —»
    assert "Текст составил я" in shown


async def test_the_header_says_that_the_words_are_the_owners(
    session_factory: Factory,  # noqa: F811
) -> None:
    await people(session_factory, "Алишер")
    chat = Chat(session_factory, draft(intent="Привет", verbatim=True))

    await chat.say("напиши Алишеру дословно: превет")

    [message] = chat.sent()
    assert ", дословно —" in message.text


async def test_the_header_keeps_it_after_the_choice(session_factory: Factory) -> None:  # noqa: F811
    await people(session_factory, "Азиза")
    chat = Chat(session_factory, draft("Азиз", "Привет", verbatim=True))
    await chat.say("напиши Азизу дословно: превет")

    [data] = choices(chat)
    await chat.press(data)

    assert ", дословно —" in chat.sent()[-1].text


# --- the time to send ---------------------------------------------------------------------------


@pytest.mark.parametrize("send_at", ["2030-01-01", "09:00", "завтра", "2030-01-01 09:00", 9])
async def test_a_wrong_time_does_not_cost_the_text(
    session_factory: Factory,  # noqa: F811
    send_at: Any,
) -> None:
    await people(session_factory, "Алишер")
    chat = Chat(session_factory, draft(send_at=send_at))

    await chat.say("завтра напиши Алишеру, что опоздаю")

    assert "Опоздаю" in texts_of(chat)
    assert "неверные данные" not in texts_of(chat)


# --- the choice of a recipient ------------------------------------------------------------------


class Broken(FakeTelegram):
    """Telegram that is out of reach for a new message, the `skip`-th and later ones."""

    def __init__(self, skip: int = 0) -> None:
        super().__init__()
        self.down = True
        self.skip = skip

    async def make_request(self, bot: Any, method: Any, timeout: Any = None) -> Any:
        if self.down and isinstance(method, SendMessage):
            if self.skip == 0:
                raise TelegramNetworkError(method=method, message="connection lost")
            self.skip -= 1
        return await super().make_request(bot, method, timeout)


def through(chat: Chat, telegram: FakeTelegram) -> None:
    chat.telegram = telegram
    chat.bot.session = telegram


@pytest.mark.parametrize(
    ("text", "sent_first"), [("Опоздаю", 0), ("б" * 3000, 1)], ids=["one message", "second part"]
)
async def test_a_draft_not_delivered_comes_with_the_next_press(
    session_factory: Factory,  # noqa: F811
    text: str,
    sent_first: int,
) -> None:
    await people(session_factory, "Азиза")
    chat = Chat(session_factory, draft("Азиз", text))
    await chat.say("напиши Азизу")
    [data] = choices(chat)
    broken = Broken(skip=sent_first)
    through(chat, broken)

    await chat.press(data)
    assert "ещё раз" in chat.toasts()[-1]
    assert text not in texts_of(chat)
    broken.down = False
    await chat.press(data)

    assert text in texts_of(chat)


async def test_presses_at_once_give_one_draft(session_factory: Factory) -> None:  # noqa: F811
    chat, data = await asked(session_factory)

    await asyncio.gather(*(chat.press(data) for _ in range(5)))

    assert len(urls(chat)) == 1


async def saved(factory: Factory) -> str:
    async with factory() as session:
        return str([row.arguments for row in await session.scalars(select(PendingAction))])


async def test_the_text_is_not_kept_after_the_choice(session_factory: Factory) -> None:  # noqa: F811
    chat, data = await asked(session_factory)
    assert "Опоздаю" in await saved(session_factory)

    await chat.press(data)

    assert "Опоздаю" not in await saved(session_factory)


async def test_the_text_of_an_expired_choice_is_not_kept(session_factory: Factory) -> None:  # noqa: F811
    chat, data = await asked(session_factory)
    await Chat(session_factory, create("Пока не истекло")).say("запиши")
    assert "Опоздаю" in await saved(session_factory)
    async with session_factory() as session:
        await session.execute(
            update(PendingAction).values(expires_at=PendingAction.expires_at - timedelta(days=1))
        )
        await session.commit()

    await Chat(session_factory, create("Купить хлеб")).say("купить хлеб")

    assert "Опоздаю" not in await saved(session_factory)
    await chat.press(data)
    assert chat.toasts()[-1] == texts.BUTTON_EXPIRED


async def test_a_recipient_that_was_not_offered_is_refused(session_factory: Factory) -> None:  # noqa: F811
    chat, data = await asked(session_factory)
    await add(session_factory, name="Бахтиёр", username="bakhtiyor")
    async with session_factory() as session:
        other = await session.scalar(select(Recipient.id).where(Recipient.name == "Бахтиёр"))

    await chat.press(f"{data.rsplit(':', 1)[0]}:{other}")

    assert urls(chat) == []
    assert chat.toasts()[-1] == texts.BUTTON_NOT_FOUND


async def test_a_recipient_of_another_user_is_refused(session_factory: Factory) -> None:  # noqa: F811
    chat, data = await asked(session_factory)
    async with session_factory() as session:
        stranger = await get_or_create_user(session, telegram_id=STRANGER_ID)
    async with uow_for(session_factory, stranger.id) as uow:
        await add_recipient(uow, name="Чужой", username="stranger_x")
        await uow.commit()
    async with session_factory() as session:
        foreign = await session.scalar(select(Recipient.id).where(Recipient.name == "Чужой"))
        [row] = await session.scalars(select(PendingAction))
        row.arguments = {**row.arguments, "candidates": [foreign]}
        await session.commit()

    await chat.press(f"{data.rsplit(':', 1)[0]}:{foreign}")

    assert urls(chat) == []
    assert chat.toasts()[-1] == texts.BUTTON_NOT_FOUND


async def test_the_button_does_not_answer_another_question(session_factory: Factory) -> None:  # noqa: F811
    chat, data = await asked(session_factory)
    recipient = data.rsplit(":", 1)[1]
    async with uow_for(session_factory, await owner_id(session_factory)) as uow:
        arguments = {"text": "x", "verbatim": False, "later": False, "candidates": [int(recipient)]}
        other = await create_pending(uow, "pick_task", arguments, summary="Какую?")
        await uow.commit()

    await chat.press(f"to:{other.id.hex}:{recipient}")

    assert urls(chat) == []
    assert chat.toasts()[-1] == texts.BUTTON_NOT_FOUND


async def test_a_refused_button_after_the_choice_does_not_lose_the_text(
    session_factory: Factory,  # noqa: F811
) -> None:
    chat, data = await asked(session_factory)
    through(chat, NoLinkButtons())

    await chat.press(data)

    assert "Опоздаю" in texts_of(chat)
    assert texts.DRAFT_BUTTON_REFUSED in texts_of(chat)


async def test_the_draft_after_the_choice_is_in_the_history(session_factory: Factory) -> None:  # noqa: F811
    chat, data = await asked(session_factory)

    await chat.press(data)

    async with session_factory() as session:
        lines = list(
            await session.scalars(
                select(DialogMessage.content)
                .where(DialogMessage.role == "tool")
                .order_by(DialogMessage.id)
            )
        )
    assert "черновик для Азиза" in lines[-1] and "Опоздаю" in lines[-1]


@pytest.mark.parametrize(("count", "told"), [(8, False), (9, True)])
async def test_recipients_left_out_of_the_choice_are_mentioned(
    session_factory: Factory,  # noqa: F811
    count: int,
    told: bool,
) -> None:
    await people(session_factory, *(f"Анвар Друг{number}" for number in range(count)))
    chat = Chat(session_factory, draft("Анвар"))

    await chat.say("напиши Анвару")

    assert len(choices(chat)) == 8
    assert ("показаны не все" in texts_of(chat)) == told


# --- long texts ---------------------------------------------------------------------------------


def units(text: str) -> int:
    """The length as Telegram counts it: UTF-16, no tags."""
    return len(re.sub(r"</?pre>", "", text).encode("utf-16-le")) // 2


@pytest.mark.parametrize(
    "text",
    ["😀" * 4000, "✌🏽" * 2000, "👨\u200d👩\u200d👧" * 700],
    ids=["plain", "skin", "joined"],
)
async def test_a_text_of_emoji_comes_whole(session_factory: Factory, text: str) -> None:  # noqa: F811
    await people(session_factory, "Алишер")
    chat = Chat(session_factory, draft(intent=text))

    await chat.say("напиши Алишеру")

    assert all(units(message.text) <= 4096 for message in chat.sent())
    parts = [re.sub(r"</?pre>", "", message.text) for message in chat.sent()[1:]]
    assert "".join(parts) == text
    assert all(part[0] == text[0] for part in parts)  # no emoji is cut in two


@pytest.mark.parametrize(("extra", "fits"), [(0, True), (1, False)])
async def test_the_longest_link_of_a_button(
    session_factory: Factory,  # noqa: F811
    extra: int,
    fits: bool,
) -> None:
    await add(session_factory, name="Алишер", username="alisher")
    start = "https://t.me/alisher?text="

    result = await one_draft(session_factory, draft(intent="a" * (4096 - len(start) + extra)))

    assert (result.url is not None) == fits
    assert result.chat_url == "https://t.me/alisher"


async def test_a_long_transcript_is_shown_whole_and_the_refusal_explained(
    session_factory: Factory,  # noqa: F811
) -> None:
    await people(session_factory, "Алишер")
    words = " ".join(f"слово{number}" for number in range(600))
    heard = f"Напиши Алишеру дословно: {words}"
    assert len(heard) > 5000
    ai = FakeAI(calls_reply(draft(intent="Коротко", verbatim=True)))
    harness = VoiceHarness(session_factory, ai, FakeSTT(Transcript(ok=True, text=heard)))

    await harness.voice()

    *shown, refusal = [message.text for message in harness.sent()]
    assert heard in "".join(shown)
    assert all(units(part) <= 4096 for part in shown)
    assert "4096" in refusal and "неверные данные" not in refusal


# --- what the model says ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "claim",
    ["Написал Алишеру!", "Сообщил Алишеру.", "Хорошо, написала Алишеру.", "Ок. Уже сообщил ему"],
)
async def test_a_claim_of_writing_without_a_call_is_not_shown(
    session_factory: Factory,  # noqa: F811
    claim: str,
) -> None:
    harness = Harness(session_factory, FakeAI(AIReply(ok=True, text=claim)))

    await harness.say("напиши Алишеру что всё")

    assert [message.text for message in harness.sent()] == [texts.NOTHING_SAVED]


@pytest.mark.parametrize(
    "question",
    [
        "Что вы хотите, чтобы я написал Алишеру?",
        "Вы не сказали, что передать. Что написать?",
        "Я ещё не написал Алишеру: что ему передать?",
    ],
)
async def test_a_question_about_the_text_is_shown(
    session_factory: Factory,  # noqa: F811
    question: str,
) -> None:
    harness = Harness(session_factory, FakeAI(AIReply(ok=True, text=question)))

    await harness.say("напиши Алишеру")

    assert [message.text for message in harness.sent()] == [question]
