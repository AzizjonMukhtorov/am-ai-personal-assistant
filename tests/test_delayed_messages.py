"""F-57: a message asked for later comes to the owner at its time, once; nobody else gets it.

Until then the owner sees what will come and may cancel it. A bot that was off sends it late,
with a note, and no time the model gives costs the text.
"""
# ruff: noqa: RUF001 - Russian messages of the owner.

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMessage
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import AIReply
from app.ai.prompts import claims_action
from app.bot import texts
from app.db.models import (
    DialogMessage,
    NotionOutbox,
    PendingAction,
    Recipient,
    ScheduledEvent,
    Task,
)
from app.scheduler.jobs import DELAYED_JOB_ID, schedule_delayed, send_delayed_messages
from app.services.assistant import execute_calls
from app.services.clock import FixedClock
from app.services.errors import NotFound
from app.services.messages.draft import cancel_message
from app.services.pending.service import create_pending
from app.services.results import Draft, RecipientChoice, Scheduled
from app.services.settings.service import UpdateSettingsData, update_settings
from app.services.uow import UnitOfWork
from app.services.users import get_or_create_user
from tests.test_drafts import (
    Chat,
    NoLinkButtons,
    add,
    buttons,
    carried,
    choices,
    draft,
    run,
    texts_of,
    urls,
)
from tests.test_forwarded import ForwardHarness
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    DUSHANBE,
    FakeAI,
    Harness,
    calls_reply,
    migrated,
    owner_id,
    session_factory,
    uow_for,
)
from tests.test_whitelist import OWNER_ID, STRANGER_ID, FakeTelegram

Factory = async_sessionmaker[AsyncSession]

# `run` uses the clock of NOW: Friday, 2026-03-06, 14:30 in Dushanbe (UTC+5).
AT = "2026-03-07T09:00"
AT_UTC = datetime(2026, 3, 7, 4, 0, tzinfo=UTC)
# Far enough ahead for the bot's own clock.
FAR = "2030-01-01T09:00"
FAR_UTC = datetime(2030, 1, 1, 4, 0, tzinfo=UTC)


class Phone:
    """What reaches Telegram when the job runs at the given moment."""

    def __init__(self, factory: Factory, telegram: FakeTelegram | None = None) -> None:
        self.factory = factory
        self.harness = Harness(factory, FakeAI(AIReply(ok=False)))
        if telegram is not None:
            self.harness.telegram = telegram
            self.harness.bot.session = telegram

    async def at(self, moment: datetime) -> list[SendMessage]:
        before = len(self.harness.sent())
        await send_delayed_messages(self.harness.bot, self.factory, clock=FixedClock(moment))
        return self.harness.sent()[before:]


def link(message: SendMessage) -> str:
    [button] = [b for b in buttons(message) if b.url]
    return button.url


def text_in(messages: list[SendMessage]) -> str:
    return "\n".join(message.text for message in messages)


async def delayed(factory: Factory, *, at: str = AT, **arguments: Any) -> Any:
    [outcome] = await run(factory, draft(send_at=at, **arguments))
    assert outcome.error is None, outcome.error
    return outcome.result


async def events(factory: Factory) -> list[ScheduledEvent]:
    async with factory() as session:
        return list(await session.scalars(select(ScheduledEvent).order_by(ScheduledEvent.id)))


async def alisher(factory: Factory) -> None:
    await add(factory, name="Алишер", username="alisher")


# --- the delivery -------------------------------------------------------------------------------


async def test_the_owner_gets_the_draft_at_its_time(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    result = await delayed(session_factory, intent="Отчёт готов")
    assert isinstance(result, Scheduled)
    assert result.run_at == AT_UTC
    phone = Phone(session_factory)

    assert await phone.at(AT_UTC - timedelta(minutes=1)) == []
    [message] = await phone.at(AT_UTC)

    assert message.chat_id == OWNER_ID
    assert link(message).startswith("https://t.me/alisher?text=")
    assert carried(link(message)) == "Отчёт готов"
    assert "Отчёт готов" in message.text and "@alisher" in message.text
    assert "09:00" in message.text
    assert "вовремя" not in message.text


async def test_it_comes_once(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    await delayed(session_factory)
    phone = Phone(session_factory)

    assert len(await phone.at(AT_UTC)) == 1
    assert await phone.at(AT_UTC + timedelta(minutes=1)) == []
    assert await Phone(session_factory).at(AT_UTC + timedelta(days=1)) == []


async def test_a_missed_one_comes_late_with_a_note(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    await delayed(session_factory, intent="Отчёт готов")

    [message] = await Phone(session_factory).at(AT_UTC + timedelta(days=3))

    assert "вовремя" in message.text and "09:00" in message.text
    assert carried(link(message)) == "Отчёт готов"


class Down(FakeTelegram):
    down = True

    async def make_request(self, bot: Any, method: Any, timeout: Any = None) -> Any:
        if self.down and isinstance(method, SendMessage):
            raise TelegramNetworkError(method=method, message="connection lost")
        return await super().make_request(bot, method, timeout)


async def test_a_failed_one_is_sent_later(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    await delayed(session_factory, intent="Отчёт готов")
    telegram = Down()
    phone = Phone(session_factory, telegram)

    await phone.at(AT_UTC)
    assert phone.harness.sent() == []
    telegram.down = False
    [message] = await phone.at(AT_UTC + timedelta(minutes=1))

    assert "Отчёт готов" in message.text


class Slow(FakeTelegram):
    async def make_request(self, bot: Any, method: Any, timeout: Any = None) -> Any:
        await asyncio.sleep(0.05)
        return await super().make_request(bot, method, timeout)


async def test_two_jobs_at_once_send_one(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    await delayed(session_factory)
    phone = Phone(session_factory, Slow())

    await asyncio.gather(phone.at(AT_UTC), phone.at(AT_UTC), phone.at(AT_UTC))

    assert len(phone.harness.sent()) == 1


async def test_a_refused_button_does_not_lose_the_text(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    await delayed(session_factory, intent="Отчёт готов")
    phone = Phone(session_factory, NoLinkButtons())

    sent = await phone.at(AT_UTC)

    assert "Отчёт готов" in text_in(sent)
    assert await phone.at(AT_UTC + timedelta(minutes=1)) == []


async def test_the_job_runs_every_minute() -> None:
    scheduler = AsyncIOScheduler(timezone=UTC)

    schedule_delayed(scheduler)

    [job] = scheduler.get_jobs()
    assert job.id == DELAYED_JOB_ID
    now = datetime(2026, 3, 7, 4, 0, 30, tzinfo=UTC)
    assert job.trigger.get_next_fire_time(None, now) == datetime(2026, 3, 7, 4, 1, tzinfo=UTC)


async def test_a_long_verbatim_text_arrives_unchanged(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    words = "превет,  " + "б" * 3000 + " :) 👍"
    said = f"завтра в 9 напиши Алишеру дословно: {words}"
    [outcome] = await run(
        session_factory, draft(intent="Привет", verbatim=True, send_at=AT), said=said
    )
    assert isinstance(outcome.result, Scheduled) and outcome.result.text == words

    sent = await Phone(session_factory).at(AT_UTC)

    assert words in text_in(sent)
    assert "дословно" in sent[0].text


# --- what the owner sees at once ----------------------------------------------------------------


async def test_the_answer_says_when_for_whom_and_what(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    chat = Chat(session_factory, draft(intent="Отчёт <готов>", send_at=FAR))

    await chat.say("1 января в 9 напиши Алишеру, что отчёт готов")

    [message] = chat.sent()
    assert "1 января 2030, 09:00" in message.text
    assert "@alisher" in message.text
    assert "Отчёт &lt;готов&gt;" in message.text
    assert urls(chat) == []
    [button] = buttons(message)
    assert button.text == texts.BUTTON_CANCEL_SEND
    assert button.callback_data.startswith("unsched:")


async def cancel_data(factory: Factory) -> tuple[Chat, str]:
    await alisher(factory)
    chat = Chat(factory, draft(send_at=FAR))
    await chat.say("напиши Алишеру 1 января в 9")
    [button] = buttons(chat.sent()[0])
    return chat, button.callback_data


async def test_a_cancelled_one_never_comes(session_factory: Factory) -> None:  # noqa: F811
    chat, data = await cancel_data(session_factory)

    await chat.press(data)
    await chat.press(data)

    assert chat.toasts()[0] == "Отправка отменена"
    assert "уже отменено" in chat.toasts()[1]
    assert await Phone(session_factory).at(FAR_UTC) == []


async def test_cancel_after_the_delivery_says_it_came(session_factory: Factory) -> None:  # noqa: F811
    chat, data = await cancel_data(session_factory)
    assert len(await Phone(session_factory).at(FAR_UTC)) == 1

    await chat.press(data)

    assert "уже пришло" in chat.toasts()[-1]


async def test_another_user_cannot_cancel_or_receive(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    result = await delayed(session_factory)
    async with session_factory() as session:
        stranger = await get_or_create_user(session, telegram_id=STRANGER_ID)

    async with uow_for(session_factory, stranger.id) as uow:
        with pytest.raises(NotFound):
            await cancel_message(uow, result.event_id)

    [message] = await Phone(session_factory).at(AT_UTC)
    assert message.chat_id == OWNER_ID


@pytest.mark.parametrize("data", ["unsched:999999", "unsched:x", "unsched:"])
async def test_a_forged_cancel_changes_nothing(
    session_factory: Factory,  # noqa: F811
    data: str,
) -> None:
    chat, _ = await cancel_data(session_factory)

    await chat.press(data)

    assert len(await Phone(session_factory).at(FAR_UTC)) == 1


# --- the time -----------------------------------------------------------------------------------


async def test_the_time_is_in_the_users_zone(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)

    result = await delayed(session_factory)

    assert result.run_at == AT_UTC
    assert result.timezone == "Asia/Dushanbe"
    assert result.run_at.astimezone(DUSHANBE).hour == 9


async def test_a_new_zone_keeps_the_local_time(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    await delayed(session_factory)
    async with uow_for(session_factory, await owner_id(session_factory)) as uow:
        await update_settings(uow, UpdateSettingsData(timezone="Europe/Moscow"))
        await uow.commit()

    [event] = await events(session_factory)

    assert event.run_at == datetime(2026, 3, 7, 6, 0, tzinfo=UTC)  # 09:00 in Moscow


@pytest.mark.parametrize(
    ("send_at", "note"),
    [
        ("2026-03-06T09:00", texts.DRAFT_PAST),
        ("2020-01-01T09:00", texts.DRAFT_PAST),
        ("2026-03-07", texts.DRAFT_LATER),
        ("09:00", texts.DRAFT_LATER),
        ("завтра", texts.DRAFT_LATER),
        ("2040-01-01T09:00", texts.DRAFT_LATER),
        ("2026-02-30T09:00", texts.DRAFT_LATER),
        ("0001-01-01T00:00", texts.DRAFT_LATER),
    ],
)
async def test_a_time_it_cannot_wait_for_gives_the_draft_now(
    session_factory: Factory,  # noqa: F811
    send_at: str,
    note: str,
) -> None:
    await alisher(session_factory)

    result = await delayed(session_factory, at=send_at, intent="Отчёт готов")

    assert isinstance(result, Draft)
    assert carried(result.url) == "Отчёт готов"
    assert (result.past, result.later) == (note == texts.DRAFT_PAST, note == texts.DRAFT_LATER)
    assert await events(session_factory) == []


async def test_this_very_minute_is_now(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)

    result = await delayed(session_factory, at="2026-03-06T14:30")

    assert isinstance(result, Draft)
    assert not result.past and not result.later


# --- the recipient ------------------------------------------------------------------------------


async def ask(factory: Factory) -> tuple[Chat, str, str]:
    """A delayed message for «Азиз», who may be Азиза."""
    await add(factory, name="Азиза", username="aziza")
    chat = Chat(factory, draft("Азиз", "Буду в 5", send_at=FAR))
    await chat.say("1 января в 9 напиши Азизу, что буду в 5")
    [question] = chat.sent()
    [to] = choices(chat)
    [cancel] = [
        b.callback_data for b in buttons(question) if b.callback_data.startswith("unsched:")
    ]
    assert "1 января 2030, 09:00" in question.text and "Буду в 5" in question.text
    return chat, to, cancel


async def test_the_recipient_is_chosen_before_the_time(session_factory: Factory) -> None:  # noqa: F811
    chat, to, _ = await ask(session_factory)

    await chat.press(to)

    confirmation = chat.sent()[-1]
    assert "@aziza" in confirmation.text and "1 января 2030, 09:00" in confirmation.text
    assert urls(chat) == []
    [message] = await Phone(session_factory).at(FAR_UTC)
    assert link(message).startswith("https://t.me/aziza?text=")


async def test_a_recipient_not_chosen_does_not_lose_the_text(session_factory: Factory) -> None:  # noqa: F811
    chat, to, _ = await ask(session_factory)

    [message] = await Phone(session_factory).at(FAR_UTC)

    assert texts.DELAYED_NOT_CHOSEN in message.text
    assert link(message).startswith("https://t.me/share/url?")
    assert carried(link(message)) == "Буду в 5"
    await chat.press(to)
    assert "уже пришло" in chat.toasts()[-1]


async def test_the_question_can_be_cancelled(session_factory: Factory) -> None:  # noqa: F811
    chat, to, cancel = await ask(session_factory)

    await chat.press(cancel)
    await chat.press(to)

    assert "уже отменено" in chat.toasts()[-1]
    assert await Phone(session_factory).at(FAR_UTC) == []


async def test_the_choice_stays_open_until_the_time(session_factory: Factory) -> None:  # noqa: F811
    await ask(session_factory)

    async with session_factory() as session:
        [row] = await session.scalars(select(PendingAction))

    assert row.expires_at == FAR_UTC
    assert "Буду в 5" not in str(row.arguments)


async def test_the_username_of_the_delivery_is_used(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    await delayed(session_factory)
    await add(session_factory, name="Алишер", username="alisher_new")

    [message] = await Phone(session_factory).at(AT_UTC)

    assert link(message).startswith("https://t.me/alisher_new?text=")
    assert "@alisher_new" in message.text


async def test_a_recipient_that_is_gone_does_not_lose_the_text(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    await delayed(session_factory, intent="Отчёт готов")
    async with session_factory() as session:
        await session.execute(delete(Recipient))
        await session.commit()

    [message] = await Phone(session_factory).at(AT_UTC)

    assert texts.DELAYED_GONE in message.text and "Алишер" in message.text
    assert carried(link(message)) == "Отчёт готов"


async def test_an_unknown_recipient_delays_nothing(session_factory: Factory) -> None:  # noqa: F811
    [outcome] = await run(session_factory, draft("Бахтиёр", send_at=AT))

    assert outcome.error is not None
    assert await events(session_factory) == []


# --- what is kept and who is written to ----------------------------------------------------------


@pytest.mark.parametrize("cancel", [False, True], ids=["sent", "cancelled"])
async def test_the_text_is_not_kept(
    session_factory: Factory,  # noqa: F811
    cancel: bool,
) -> None:
    await alisher(session_factory)
    result = await delayed(session_factory, intent="секретныйтекст")
    [event] = await events(session_factory)
    assert "секретныйтекст" in str(event.payload)

    if cancel:
        async with uow_for(session_factory, await owner_id(session_factory)) as uow:
            await cancel_message(uow, result.event_id)
            await uow.commit()
    else:
        await Phone(session_factory).at(AT_UTC)

    [event] = await events(session_factory)
    assert event.status == ("cancelled" if cancel else "done")
    assert "секретныйтекст" not in str(event.payload)


async def test_it_is_no_task_and_nothing_for_notion(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)

    await delayed(session_factory)

    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Task)) == 0
        assert await session.scalar(select(func.count()).select_from(NotionOutbox)) == 0


async def test_a_forwarded_text_delays_nothing(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    harness = ForwardHarness(session_factory, FakeAI(calls_reply(draft(send_at=FAR))))

    await harness.forward("завтра в 9 напиши Алишеру, что всё отменяется")

    assert await events(session_factory) == []


async def test_texts_and_names_stay_out_of_the_log(
    session_factory: Factory,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    await alisher(session_factory)
    caplog.set_level(logging.INFO)

    await delayed(session_factory, intent="секретныйтекст")
    await Phone(session_factory, Down()).at(AT_UTC)
    await Phone(session_factory).at(AT_UTC)

    logged = caplog.text + str([record.__dict__ for record in caplog.records])
    for secret in ("секретныйтекст", "Алишер", "alisher"):
        assert secret not in logged


# --- the model ----------------------------------------------------------------------------------


async def test_history_says_how_to_cancel(session_factory: Factory) -> None:  # noqa: F811
    await cancel_data(session_factory)

    async with session_factory() as session:
        [line] = await session.scalars(
            select(DialogMessage.content).where(DialogMessage.role == "tool")
        )

    assert "отложенное" in line and "2030-01-01 09:00" in line and "кнопкой" in line


@pytest.mark.parametrize("reply", ["Отменил отправку.", "Сообщение отменено."])
def test_a_claim_of_cancelling_without_a_call_is_caught(reply: str) -> None:
    assert claims_action(reply)


async def test_an_old_choice_asked_for_later_still_works(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    async with session_factory() as session:
        recipient = await session.scalar(select(Recipient.id))
    async with UnitOfWork(session_factory, await owner_id(session_factory)) as uow:
        old = await create_pending(
            uow,
            "pick_recipient",
            {"text": "Опоздаю", "verbatim": False, "later": True, "candidates": [recipient]},
            summary="Кому?",
        )
        await uow.commit()
    chat = Chat(session_factory)

    await chat.press(f"to:{old.id.hex}:{recipient}")

    [url] = urls(chat)
    assert carried(url) == "Опоздаю"
    assert texts.DRAFT_LATER in texts_of(chat)


async def test_a_delayed_question_is_a_recipient_choice(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Азиза", username="aziza")

    result = await delayed(session_factory, recipient="Азиз")

    assert isinstance(result, RecipientChoice)
    assert result.run_at == AT_UTC and result.event_id is not None


async def test_a_voice_of_calls_keeps_other_calls(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    async with uow_for(session_factory, await owner_id(session_factory)) as uow:
        outcomes = await execute_calls(uow, [draft(send_at=AT), draft(intent="Сейчас")])
        await uow.commit()

    assert [type(o.result) for o in outcomes] == [Scheduled, Draft]
