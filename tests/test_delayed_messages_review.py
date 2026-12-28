"""Review of F-57: a failure does not repeat what has come, and nothing is lost on the way."""
# ruff: noqa: RUF001 - Russian messages of the owner.

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.methods import SendMessage
from sqlalchemy import event as sql_event
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import main
from app.ai.client import AIReply
from app.ai.prompts import claims_action
from app.bot import texts
from app.db.models import PendingAction
from app.scheduler.jobs import (
    DELAYED_JOB_ID,
    delayed_job,
    send_due_reminders,
    send_morning_briefing,
)
from app.scheduler.service import create_scheduler
from app.services.clock import FixedClock
from app.services.messages.draft import cancel_message, pick_recipient
from app.services.settings.service import UpdateSettingsData, update_settings
from tests.test_delayed_messages import (
    AT_UTC,
    FAR,
    Down,
    Phone,
    Slow,
    alisher,
    delayed,
    events,
    link,
    text_in,
)
from tests.test_drafts import Chat, add, draft, run, texts_of, urls
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    FakeAI,
    Harness,
    create,
    migrated,
    owner_id,
    session_factory,
    uow_for,
)
from tests.test_whitelist import OWNER_ID, FakeTelegram

Factory = async_sessionmaker[AsyncSession]
MINUTE = timedelta(minutes=1)
LONG = "первая часть " + "б" * 3900 + " конец"


# --- the start ----------------------------------------------------------------------------------


async def test_the_start_of_the_bot_schedules_the_job(
    session_factory: Factory,  # noqa: F811
    database_url: str,
) -> None:
    scheduler = create_scheduler(database_url)
    bot = Harness(session_factory, FakeAI(AIReply(ok=False))).bot
    components: Any = SimpleNamespace(bot=bot, session_factory=session_factory, scheduler=scheduler)
    settings: Any = SimpleNamespace(owner_telegram_id=OWNER_ID, default_timezone="Asia/Dushanbe")
    try:
        await main.start_scheduler(components, settings)
        jobs = {job.id: job.func for job in scheduler.get_jobs()}
    finally:
        scheduler.remove_all_jobs()
        scheduler.shutdown(wait=False)

    assert jobs[DELAYED_JOB_ID] is delayed_job


# --- a failure on the way -----------------------------------------------------------------------


class Failing(FakeTelegram):
    """Refuses messages, or only those after the header; counts the attempts."""

    def __init__(self, error: Any, *, takes_header: bool = False) -> None:
        super().__init__()
        self.error = error
        self.takes_header = takes_header
        self.down = True
        self.refused = 0

    async def make_request(self, bot: Any, method: Any, timeout: Any = None) -> Any:
        if self.down and isinstance(method, SendMessage):
            header = method.text.startswith("⏰") and len(method.text) < 1000
            if not (header and self.takes_header):
                self.refused += 1
                raise self.error(method)
        return await super().make_request(bot, method, timeout)


ERRORS = {
    "network": lambda method: TelegramNetworkError(method=method, message="connection lost"),
    "bad request": lambda method: TelegramBadRequest(method=method, message="bad"),
    "blocked": lambda method: TelegramForbiddenError(method=method, message="blocked"),
    "not json": lambda _: ClientDecodeError("no json", ValueError("x"), "<html>"),
}


@pytest.mark.parametrize("error", ERRORS.values(), ids=ERRORS)
async def test_parts_that_came_do_not_come_again(session_factory: Factory, error: Any) -> None:  # noqa: F811
    await alisher(session_factory)
    await delayed(session_factory, intent=LONG)
    telegram = Failing(error, takes_header=True)
    phone = Phone(session_factory, telegram)

    for minute in range(6):
        await phone.at(AT_UTC + minute * MINUTE)
    assert len(phone.harness.sent()) == 1  # the header
    telegram.down = False
    rest = await phone.at(AT_UTC + 7 * MINUTE)

    assert LONG in joined(rest)
    assert await phone.at(AT_UTC + timedelta(days=1)) == []
    assert text_in(phone.harness.sent()).count("тложенное сообщение") == 1


def joined(messages: list[SendMessage]) -> str:
    return "".join(message.text for message in messages)


async def test_a_header_that_changes_does_not_shift_the_parts(session_factory: Factory) -> None:  # noqa: F811
    """The recipient is chosen between the parts: the note about it goes, the header shrinks."""
    await add(session_factory, name="Азиза", username="aziza")
    text = "a" * 3950  # with the note a message of its own, without it not
    result = await delayed(session_factory, recipient="Азиз", intent=text)
    telegram = Failing(ERRORS["network"], takes_header=True)
    phone = Phone(session_factory, telegram)
    await phone.at(AT_UTC)
    assert len(phone.harness.sent()) == 1
    async with uow_for(session_factory, await owner_id(session_factory)) as uow:
        row = await uow.pending.get(result.pending_id)
        assert row is not None
        await pick_recipient(uow, row.id, row.arguments["candidates"][0])
        await uow.commit()
    telegram.down = False

    rest = await phone.at(AT_UTC + MINUTE)

    assert joined(rest) == text and len(urls(phone.harness)) == 1


async def test_it_is_tried_less_often_after_some_refusals_but_never_dropped(
    session_factory: Factory,  # noqa: F811
) -> None:
    await alisher(session_factory)
    await delayed(session_factory, intent="Отчёт готов")
    telegram = Failing(ERRORS["blocked"])
    phone = Phone(session_factory, telegram)

    for minute in range(9):
        await phone.at(AT_UTC + minute * MINUTE)
    assert telegram.refused == 9  # a short failure costs a minute
    for minute in range(9, 9 + 60):
        await phone.at(AT_UTC + minute * MINUTE)
    assert telegram.refused <= 9 + 5
    telegram.down = False

    assert "Отчёт готов" in text_in(await phone.at(AT_UTC + timedelta(days=30)))


async def test_the_next_minute_counts_even_if_the_job_starts_a_little_earlier(
    session_factory: Factory,  # noqa: F811
) -> None:
    await alisher(session_factory)
    await delayed(session_factory)
    telegram = Down()
    phone = Phone(session_factory, telegram)
    await phone.at(AT_UTC + timedelta(milliseconds=900))
    telegram.down = False

    assert len(await phone.at(AT_UTC + MINUTE)) == 1


async def test_a_pause_telegram_asks_for_is_kept(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    await delayed(session_factory)
    telegram = Failing(
        lambda method: TelegramRetryAfter(method=method, message="wait", retry_after=300)
    )
    phone = Phone(session_factory, telegram)
    await phone.at(AT_UTC)
    telegram.down = False

    assert await phone.at(AT_UTC + 4 * MINUTE) == []
    assert len(await phone.at(AT_UTC + 5 * MINUTE)) == 1


async def test_a_commit_that_fails_repeats_one_part_only(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    await delayed(session_factory, intent=LONG)
    phone = Phone(session_factory)
    engine = session_factory.kw["bind"].sync_engine

    def fail(_: Any) -> None:
        if len(phone.harness.sent()) == 2:  # the header and a part of the text are sent
            raise RuntimeError("the database is gone")

    sql_event.listen(engine, "commit", fail)
    try:
        with pytest.raises(RuntimeError):
            await phone.at(AT_UTC)
    finally:
        sql_event.remove(engine, "commit", fail)
    first = phone.harness.sent()

    again = await phone.at(AT_UTC + MINUTE)

    assert again[0].text == first[1].text
    assert "тложенное сообщение" not in text_in(again)


async def test_nothing_is_sent_if_the_attempt_cannot_be_noted(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    await delayed(session_factory)
    phone = Phone(session_factory)
    engine = session_factory.kw["bind"].sync_engine

    def fail(_: Any) -> None:
        raise RuntimeError("the disk is full")

    sql_event.listen(engine, "commit", fail)
    try:
        with pytest.raises(RuntimeError):
            await phone.at(AT_UTC)
    finally:
        sql_event.remove(engine, "commit", fail)

    assert phone.harness.sent() == []
    assert len(await phone.at(AT_UTC + MINUTE)) == 1


async def test_an_answer_that_is_not_json_does_not_hold_the_others(
    session_factory: Factory,  # noqa: F811
) -> None:
    await alisher(session_factory)
    await delayed(session_factory, intent="раз")
    await delayed(session_factory, intent="два")

    class Once(Failing):
        async def make_request(self, bot: Any, method: Any, timeout: Any = None) -> Any:
            self.down = self.refused == 0
            return await super().make_request(bot, method, timeout)

    phone = Phone(session_factory, Once(ERRORS["not json"]))

    assert "два" in text_in(await phone.at(AT_UTC))
    assert "раз" in text_in(await phone.at(AT_UTC + MINUTE))


async def test_an_answer_that_is_not_json_does_not_stop_reminders(
    session_factory: Factory,  # noqa: F811
) -> None:
    for title in ("Первая", "Вторая"):
        await run(
            session_factory,
            create(title, due="2026-03-07T10:00", reminders=["2026-03-07T09:00"]),
        )
    telegram = Failing(ERRORS["not json"])
    harness = Phone(session_factory, telegram).harness

    await send_due_reminders(harness.bot, session_factory, clock=FixedClock(AT_UTC))

    assert telegram.refused == 2


async def test_an_answer_that_is_not_json_does_not_lose_the_briefing(
    session_factory: Factory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    telegram = Failing(ERRORS["not json"])
    harness = Phone(session_factory, telegram).harness
    user_id = await owner_id(session_factory)

    async def wait(_: float) -> None:
        telegram.down = False

    monkeypatch.setattr("app.scheduler.jobs.sleep", wait)

    assert await send_morning_briefing(
        harness.bot, session_factory, user_id, clock=FixedClock(AT_UTC)
    )
    assert len(harness.sent()) == 1


# --- at the same time ---------------------------------------------------------------------------


class Held(FakeTelegram):
    """Telegram that keeps the first message until it is let go."""

    def __init__(self) -> None:
        super().__init__()
        self.reached = asyncio.Event()
        self.go = asyncio.Event()

    async def make_request(self, bot: Any, method: Any, timeout: Any = None) -> Any:
        self.reached.set()
        await self.go.wait()
        return await super().make_request(bot, method, timeout)


async def test_a_cancel_during_the_delivery_waits_and_says_it_came(
    session_factory: Factory,  # noqa: F811
) -> None:
    await alisher(session_factory)
    result = await delayed(session_factory)
    telegram = Held()
    phone = Phone(session_factory, telegram)

    async def cancel() -> str:
        async with uow_for(session_factory, await owner_id(session_factory)) as uow:
            answer = await cancel_message(uow, result.event_id)
            await uow.commit()
            return answer.message

    sending = asyncio.create_task(phone.at(AT_UTC))
    await telegram.reached.wait()
    cancelling = asyncio.create_task(cancel())
    await asyncio.sleep(0.2)
    assert not cancelling.done()
    telegram.go.set()

    assert len(await sending) == 1
    assert "уже пришло" in await cancelling
    [event] = await events(session_factory)
    assert event.status == "done"


async def test_a_choice_during_the_delivery_waits_and_says_it_came(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add(session_factory, name="Азиза", username="aziza")
    result = await delayed(session_factory, recipient="Азиз")
    telegram = Held()
    phone = Phone(session_factory, telegram)

    async def pick() -> Any:
        async with uow_for(session_factory, await owner_id(session_factory)) as uow:
            answer = await pick_recipient(uow, result.pending_id, result.candidates[0].id)
            await uow.commit()
            return answer

    sending = asyncio.create_task(phone.at(AT_UTC))
    await telegram.reached.wait()
    picking = asyncio.create_task(pick())
    await asyncio.sleep(0.2)
    assert not picking.done()
    telegram.go.set()

    assert len(await sending) == 1
    assert "уже пришло" in (await picking).message


async def test_the_job_does_not_wait_for_a_message_another_run_is_sending(
    session_factory: Factory,  # noqa: F811
) -> None:
    await alisher(session_factory)
    await delayed(session_factory, intent="раз")
    telegram = Held()
    first = asyncio.create_task(Phone(session_factory, telegram).at(AT_UTC))
    await telegram.reached.wait()
    try:
        # A minute later the attempt is allowed again, only the lock tells that it goes on.
        second = await asyncio.wait_for(Phone(session_factory).at(AT_UTC + MINUTE), timeout=5)
    finally:
        telegram.go.set()

    assert second == []
    assert len(await first) == 1


async def test_two_jobs_send_every_part_once(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    await delayed(session_factory, intent=LONG)
    phone = Phone(session_factory, Slow())

    await asyncio.gather(phone.at(AT_UTC), phone.at(AT_UTC + MINUTE), phone.at(AT_UTC))

    assert joined(phone.harness.sent()).count(LONG) == 1
    assert text_in(phone.harness.sent()).count("тложенное сообщение") == 1


# --- a new time zone ----------------------------------------------------------------------------


async def move(factory: Factory, zone: str, at: datetime) -> None:
    async with uow_for(factory, await owner_id(factory)) as uow:
        uow.clock = FixedClock(at)
        await update_settings(uow, UpdateSettingsData(timezone=zone))
        await uow.commit()


async def test_the_choice_stays_open_until_the_moved_time(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, name="Азиза", username="aziza")
    await delayed(session_factory, recipient="Азиз")

    await move(session_factory, "Europe/London", AT_UTC - timedelta(hours=5))

    [event] = await events(session_factory)
    async with session_factory() as session:
        [row] = await session.scalars(select(PendingAction))
    assert event.run_at == datetime(2026, 3, 7, 9, 0, tzinfo=UTC)
    assert row.expires_at == event.run_at


async def test_a_time_already_over_in_the_new_zone_is_no_failure(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    await delayed(session_factory)
    now = AT_UTC - timedelta(hours=1)

    await move(session_factory, "Asia/Tokyo", now)
    [message] = await Phone(session_factory).at(now)

    assert "вовремя" not in message.text


async def test_a_new_zone_leaves_the_messages_whose_time_has_come(
    session_factory: Factory,  # noqa: F811
) -> None:
    await alisher(session_factory)
    sent = await delayed(session_factory)
    await Phone(session_factory).at(AT_UTC)
    cancelled = await delayed(session_factory, at="2026-03-08T09:00")
    async with uow_for(session_factory, await owner_id(session_factory)) as uow:
        await cancel_message(uow, cancelled.event_id)
        await uow.commit()
    missed = await delayed(session_factory)

    await move(session_factory, "Europe/London", AT_UTC + MINUTE)

    moments = {event.id: event.run_at for event in await events(session_factory)}
    assert moments == {
        sent.event_id: AT_UTC,
        cancelled.event_id: AT_UTC + timedelta(days=1),
        missed.event_id: AT_UTC,
    }


# --- what the message says ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("after", "late"), [(timedelta(minutes=5), False), (timedelta(minutes=5, seconds=1), True)]
)
async def test_the_note_about_being_late_starts_after_five_minutes(
    session_factory: Factory,  # noqa: F811
    after: timedelta,
    late: bool,
) -> None:
    await alisher(session_factory)
    await delayed(session_factory)

    [message] = await Phone(session_factory).at(AT_UTC + after)

    assert ("вовремя" in message.text) == late


async def test_a_delayed_text_of_the_model_says_so(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    said = "завтра в 9 напиши Алишеру, чтобы перевёл договор дословно"
    await run(
        session_factory, draft(intent="Переведи договор", send_at="2026-03-07T09:00"), said=said
    )

    [message] = await Phone(session_factory).at(AT_UTC)

    assert texts.DRAFT_REWORDED in message.text
    assert link(message).startswith("https://t.me/alisher?text=")


async def test_a_time_after_the_quotation_delays_the_text(session_factory: Factory) -> None:  # noqa: F811
    await alisher(session_factory)
    chat = Chat(session_factory, draft(intent="Привет", verbatim=True, send_at=FAR))

    await chat.say("Напиши Алишеру дословно «превет» 1 января в 9")

    assert urls(chat) == []
    assert "превет" in texts_of(chat) and "1 января 2030, 09:00" in texts_of(chat)
    [event] = await events(session_factory)
    assert event.payload["text"] == "превет" and event.payload["verbatim"]


# --- advice how to cancel -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "advice",
    [
        "Нажмите «Отменить отправку» под сообщением, и отправка будет отменена.",
        "Чтобы сообщение было отменено, нажмите кнопку «Отменить отправку» под ним.",
        "Нажмите кнопку под сообщением — и оно будет отменено",
    ],
)
async def test_advice_to_press_the_button_is_shown(session_factory: Factory, advice: str) -> None:  # noqa: F811
    harness = Harness(session_factory, FakeAI(AIReply(ok=True, text=advice)))

    await harness.say("отмени отправку")

    assert [message.text for message in harness.sent()] == [advice]


@pytest.mark.parametrize(
    "claim",
    [
        "Отправка будет отменена.",
        "Отправка отменена, нажмите кнопку, если нужно вернуть.",
        "Нажмите кнопку. Отправка будет отменена.",
        "Нажмите кнопку, задача будет создана.",
        "Отменил. Нажмите кнопку «Отменить отправку», и всё будет отменено.",
    ],
)
def test_a_promise_without_the_button_is_still_caught(claim: str) -> None:
    assert claims_action(claim)
