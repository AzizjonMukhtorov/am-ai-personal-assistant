"""F-65: the second reminder of a prayer that is not marked.

The timetable and the clock are those of `test_prayer_reminders`: 30 December 2026, a Wednesday,
in Dushanbe: sunrise 07:40, Zuhr 12:31, Asr 15:23, makruh 16:45, sunset 17:15, Maghrib
17:20-18:05, Isha 18:50. The first reminders come at 06:25, 12:50, 15:35, 17:15 and 18:55, so
the second ones, by the table of the specification, at 07:10, 14:53, 16:15, 17:50 and 20:50.

Two rules for the order of the two. The first keeps its time. If the time of the second has
come when the first is still to be sent, one message stands for both.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import SendMessage
from alembic import command
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.bot import render
from app.scheduler.jobs import send_prayer_reminders
from app.services.clock import FixedClock
from app.services.prayer import marks, preferences
from app.services.settings.service import UpdateSettingsData, update_settings
from app.services.uow import UnitOfWork
from tests.test_prayer_marks import (
    at,
    days,
    factory,
    full_day,
    mark,
    migrated,
    session_factory,
    unmark,
)
from tests.test_prayer_reminders import (
    LATER,
    STRANGER,
    TOMORROW,
    Chat,
    came,
    data,
    labels,
    preliminary,
    publish,
    real_today,
    set_to,
    today_factory,
)
from tests.test_prayer_settings import FRIDAY, TODAY, call, owner, table_day
from tests.test_prayer_table import Factory, alembic_config
from tests.test_settings import press
from tests.test_text_message import callback_data
from tests.test_whitelist import OWNER_ID

__all__ = ["factory", "migrated", "preliminary", "session_factory", "today_factory"]

NAMES = {"fajr": "Фаджр", "zuhr": "Зухр", "asr": "Аср", "maghrib": "Магриб", "isha": "Иша"}  # noqa: RUF001
SECRET = "38.56123 личный текст"

Hook = Callable[[], Awaitable[None]]


class Telegram:
    """Numbers the messages, records the removals of buttons and fails when told to."""

    def __init__(self) -> None:
        self.messages: list[SimpleNamespace] = []
        self.removed: list[tuple[int, int, Any]] = []  # chat, message, markup
        self.fail_send: Exception | None = None
        self.fail_edit: Exception | None = None
        self.on_send: Hook | None = None
        self.on_edit: Hook | None = None

    async def send_message(
        self, chat_id: int, text: str, reply_markup: Any = None, **_: Any
    ) -> Any:
        if self.fail_send is not None:
            raise self.fail_send
        if self.on_send is not None:
            await self.on_send()
        number = 500 + len(self.messages)
        self.messages.append(
            SimpleNamespace(
                chat_id=chat_id, text=text, reply_markup=reply_markup, message_id=number
            )
        )
        return SimpleNamespace(message_id=number)

    async def edit_message_reply_markup(
        self, *, chat_id: int, message_id: int, reply_markup: Any = None, **_: Any
    ) -> None:
        self.removed.append((chat_id, message_id, reply_markup))
        if self.on_edit is not None:
            await self.on_edit()
        if self.fail_edit is not None:
            raise self.fail_edit

    async def run(self, factory: Factory, clock: str, day: date = TODAY) -> list[Any]:
        """The messages that come at the moment."""
        seen = len(self.messages)
        bot: Any = self
        await send_prayer_reminders(bot, factory, clock=FixedClock(at(clock, day)))
        return self.messages[seen:]


async def run_at(factory: Factory, moment: datetime) -> list[str]:
    """The prayers reminded of at a moment."""
    bot: Any = Telegram()
    await send_prayer_reminders(bot, factory, clock=FixedClock(moment))
    return [callback_data(message)[0].rsplit(":", 1)[1] for message in bot.messages]


async def noted(factory: Factory) -> list[tuple[str, int | None, bool]]:
    """Prayer, the message of the first reminder, whether the second is done."""
    async with factory() as session:
        found = await session.execute(
            text(
                "SELECT prayer, message_id, second_sent_at IS NOT NULL FROM prayer_reminders"
                " ORDER BY day, prayer"
            )
        )
        return [tuple(row) for row in found]  # type: ignore[misc]


async def streak_of(factory: Factory, number: int) -> None:
    """All five on each of the last `number` days before today."""
    for back in range(number, 0, -1):
        await full_day(factory, TODAY - days(back))


# --- when it comes: the table of the specification --------------------------------------------


@pytest.mark.parametrize(
    ("prayer", "first", "early", "due"),
    [
        ("fajr", "06:25", "07:09", "07:10"),  # 30 minutes before sunrise
        ("zuhr", "12:50", "14:52", "14:53"),  # 30 before Asr
        ("asr", "15:35", "16:14", "16:15"),  # 30 before makruh
        ("maghrib", "17:15", "17:49", "17:50"),  # 15 before the end of Maghrib by the table
        ("isha", "18:55", "20:49", "20:50"),  # two hours after the start
    ],
)
async def test_the_second_reminder_comes_by_the_table(
    factory: Factory, prayer: str, first: str, early: str, due: str
) -> None:
    chat = Chat(factory)
    assert await chat.of(prayer, first) is not None
    assert await chat.of(prayer, early) is None

    message = await chat.of(prayer, due)

    assert message is not None and message.chat_id == OWNER_ID
    assert NAMES[prayer] in message.text
    assert f"Не отмечен{'а' * (prayer == 'isha')} {NAMES[prayer]}" in message.text  # noqa: RUF001
    assert "Начало" not in message.text and "Серия" not in message.text
    assert "редварительн" not in message.text
    assert callback_data(message) == [data(prayer)]
    [[button]] = message.reply_markup.inline_keyboard  # type: ignore[union-attr]
    assert button.text == "Прочитал"


async def test_juma_has_a_second_reminder_before_asr(factory: Factory) -> None:
    chat = Chat(factory)
    await chat.at("12:30", FRIDAY)
    assert await chat.of("zuhr", "14:52", FRIDAY) is None

    message = await chat.of("zuhr", "14:53", FRIDAY)

    assert message is not None
    assert "Не отмечена Джума" in message.text and "Зухр" not in message.text  # noqa: RUF001


@pytest.mark.parametrize("zone", ["Asia/Dushanbe", "Europe/Moscow"])
async def test_isha_is_reminded_again_no_later_than_half_past_eleven(
    factory: Factory, zone: str
) -> None:
    """By the clocks of the place, wherever the owner's zone is."""
    await set_to(factory, update_settings, UpdateSettingsData(timezone=zone))
    await publish(factory, replace(table_day(TODAY), isha=time(22, 0)))
    chat = Chat(factory)
    assert await chat.of("isha", "22:05") is not None
    assert await chat.of("isha", "23:29") is None

    assert await chat.of("isha", "23:30") is not None


async def test_an_isha_after_half_past_eleven_has_no_second_reminder(factory: Factory) -> None:
    await publish(factory, replace(table_day(TODAY), isha=time(23, 40)))
    chat = Chat(factory)
    assert await chat.of("isha", "23:45") is not None

    for clock, day in (("23:59", TODAY), ("01:41", TOMORROW), ("06:00", TOMORROW)):
        assert await chat.of("isha", clock, day) is None


async def test_the_times_of_a_calculated_place(factory: Factory) -> None:
    await set_to(factory, preferences.set_city, "istanbul")
    times = await call(factory, preferences.current_day, TODAY, at=at("10:00"))
    assert times.makruh == times.sunset - timedelta(minutes=20)
    assert times.maghrib_end == times.maghrib + timedelta(minutes=40)
    minute = timedelta(minutes=1)

    for prayer, second in (
        ("asr", times.makruh - 30 * minute),
        ("maghrib", times.maghrib_end - 15 * minute),
    ):
        assert prayer in await run_at(factory, getattr(times, prayer))
        assert prayer not in await run_at(factory, second - minute)
        assert prayer in await run_at(factory, second)


@pytest.mark.parametrize(
    ("corrected", "prayer", "first", "early", "due"),
    [
        ("asr", "zuhr", "12:50", "15:02", "15:03"),  # Zuhr ends with Asr
        ("maghrib", "maghrib", "17:25", "17:59", "18:00"),  # the end moves with Maghrib
        ("isha", "isha", "19:05", "20:59", "21:00"),
    ],
)
async def test_a_correction_moves_the_second_reminder(
    factory: Factory, corrected: str, prayer: str, first: str, early: str, due: str
) -> None:
    await set_to(factory, preferences.set_correction, corrected, 10)
    chat = Chat(factory)
    assert await chat.of(prayer, first) is not None
    assert await chat.of(prayer, early) is None

    assert await chat.of(prayer, due) is not None


# --- not when it is not wanted ----------------------------------------------------------------


async def test_a_marked_prayer_has_no_second_reminder(factory: Factory) -> None:
    telegram = Telegram()
    await telegram.run(factory, "15:35")
    await mark(factory, "asr", at("15:50"))

    assert await telegram.run(factory, "16:15") == []
    assert telegram.removed == []  # «✅» and «Отменить» of the first stay


async def test_a_mark_taken_back_brings_the_second_reminder(factory: Factory) -> None:
    telegram = Telegram()
    await telegram.run(factory, "15:35")
    await mark(factory, "asr", at("15:50"))
    await telegram.run(factory, "16:15")

    await unmark(factory, "asr", at("16:20"))

    assert len(await telegram.run(factory, "16:21")) == 1


async def test_a_muted_prayer_has_no_second_reminder(factory: Factory) -> None:
    await Chat(factory).at("15:35")
    await set_to(factory, preferences.set_prayer_reminder, "asr", False, clock="15:40")

    assert await Chat(factory).of("asr", "16:15") is None


async def test_a_pause_stops_the_second_reminder(factory: Factory) -> None:
    await Chat(factory).at("15:35")
    await set_to(factory, preferences.pause_prayers, 1, clock="16:00")

    assert await Chat(factory).at("16:15") == []


async def test_switched_off_prayers_have_no_second_reminder(factory: Factory) -> None:
    await Chat(factory).at("15:35")
    await set_to(factory, preferences.set_enabled, False, clock="16:00")

    assert await Chat(factory).at("16:15") == []


@pytest.mark.parametrize(
    ("prayer", "first", "last", "over"),
    [
        ("fajr", "06:25", "07:39", "07:40"),
        ("zuhr", "12:50", "15:22", "15:23"),
        ("asr", "15:35", "17:14", "17:15"),
        ("maghrib", "17:15", "18:49", "18:50"),
    ],
)
async def test_a_late_second_reminder_comes_only_before_the_end(
    factory: Factory, prayer: str, first: str, last: str, over: str
) -> None:
    await Chat(factory).at(first)

    assert await Chat(factory).of(prayer, over) is None
    assert await Chat(factory).of(prayer, last) is not None


# --- once only --------------------------------------------------------------------------------


async def test_the_second_reminder_comes_once(factory: Factory) -> None:
    await Chat(factory).at("15:35")
    assert len(await Chat(factory).at("16:15")) == 1

    for clock in ("16:15", "16:16", "17:10"):  # a new `Chat` is a restarted bot
        assert await Chat(factory).of("asr", clock) is None


async def test_two_runs_at_once_send_one_second_reminder(factory: Factory) -> None:
    await Chat(factory).at("15:35")
    chat = Chat(factory)

    await asyncio.gather(chat.at("16:15"), chat.at("16:15"))

    assert came(chat.harness.sent()) == [data("asr")]


async def test_a_second_reminder_telegram_did_not_take_is_tried_again(factory: Factory) -> None:
    telegram = Telegram()
    await telegram.run(factory, "15:35")
    telegram.fail_send = TelegramNetworkError(SendMessage(chat_id=1, text="x"), "no network")

    assert await telegram.run(factory, "16:15") == []
    assert telegram.removed == []

    telegram.fail_send = None
    assert len(await telegram.run(factory, "16:16")) == 1


# --- one message when both are due ------------------------------------------------------------


@pytest.mark.parametrize(
    ("prayer", "clock", "start"),
    [("zuhr", "14:53", "12:31"), ("asr", "16:20", "15:23")],
)
async def test_a_first_reminder_that_late_stands_for_both(
    factory: Factory, prayer: str, clock: str, start: str
) -> None:
    telegram = Telegram()
    await streak_of(factory, 2)

    [message] = await telegram.run(factory, clock)

    assert start in message.text and "Джамаат" in message.text
    assert f"Серия 2 дня, не отмечен {NAMES[prayer]}" in message.text
    assert callback_data(message) == [data(prayer)]
    assert (prayer, message.message_id, True) in await noted(factory)
    assert await telegram.run(factory, clock) == []
    assert telegram.removed == []


async def test_switching_on_late_in_a_prayer_sends_one_message(factory: Factory) -> None:
    await set_to(factory, preferences.set_enabled, False, clock="10:00")
    await set_to(factory, preferences.set_enabled, True, clock="16:20")
    chat = Chat(factory)

    assert came(await chat.at("16:20")) == [data("asr")]
    assert await chat.at("16:21") == []


async def test_a_pause_taken_off_late_in_a_prayer_sends_one_message(factory: Factory) -> None:
    await set_to(factory, preferences.pause_prayers, 1, clock="10:00")
    await set_to(factory, preferences.resume_prayers, clock="16:20")
    chat = Chat(factory)

    assert came(await chat.at("16:20")) == [data("asr")]
    assert await chat.at("16:21") == []


@pytest.mark.parametrize(
    ("jamaat", "early", "due"),
    [
        (time(7, 30), "07:24", "07:25"),  # the second would be at 07:10, before the first
        (time(7, 15), "07:09", "07:10"),  # the same minute
        (time(7, 16), "07:10", "07:11"),  # the first is a minute after
    ],
)
async def test_a_late_jamaat_leaves_one_message_at_the_time_of_the_first(
    factory: Factory, jamaat: time, early: str, due: str
) -> None:
    await set_to(factory, preferences.set_jamaat, "fajr", jamaat, clock="05:00")
    chat = Chat(factory)
    assert await chat.of("fajr", early) is None

    message = await chat.of("fajr", due)

    assert message is not None and "Начало" in message.text
    for clock in ("07:26", "07:39"):
        assert await chat.of("fajr", clock) is None


async def test_a_jamaat_just_early_enough_leaves_two_messages(factory: Factory) -> None:
    await set_to(factory, preferences.set_jamaat, "fajr", time(7, 14), clock="05:00")
    chat = Chat(factory)
    assert await chat.of("fajr", "07:09") is not None

    message = await chat.of("fajr", "07:10")

    assert message is not None and "Начало" not in message.text


async def test_a_prayer_too_short_for_the_second_has_one_message(factory: Factory) -> None:
    """Asr begins at 16:30, half an hour before makruh is before its start."""
    await set_to(factory, preferences.clear_jamaat, "asr")
    await publish(factory, replace(table_day(TODAY), asr=time(16, 30)))
    chat = Chat(factory)
    assert await chat.of("asr", "16:29") is None

    assert await chat.of("asr", "16:30") is not None

    assert await chat.of("asr", "16:31") is None


async def test_a_second_reminder_due_before_the_start_joins_the_first(factory: Factory) -> None:
    """The jamaat is at the start, 16:30, and the first comes five minutes before it."""
    await set_to(factory, preferences.jamaat_at_start, "asr")
    await publish(factory, replace(table_day(TODAY), asr=time(16, 30)))
    chat = Chat(factory)
    assert await chat.of("asr", "16:24") is None

    assert await chat.of("asr", "16:25") is not None

    for clock in ("16:30", "16:31", "17:00"):
        assert await chat.of("asr", clock) is None


# --- preliminary times ------------------------------------------------------------------------


async def test_a_preliminary_second_reminder_says_so(preliminary: Factory) -> None:
    chat = Chat(preliminary)
    await chat.at("15:42", LATER)
    assert await chat.of("asr", "16:14", LATER) is None

    message = await chat.of("asr", "16:15", LATER)

    assert message is not None and "редварительн" in message.text


# --- the streak -------------------------------------------------------------------------------


@pytest.mark.parametrize("number", [1, 2, 12])
async def test_the_streak_is_named(factory: Factory, number: int) -> None:
    await streak_of(factory, number)
    chat = Chat(factory)
    await chat.at("15:35")

    message = await chat.of("asr", "16:15")

    word = {1: "день", 2: "дня", 12: "дней"}[number]
    assert message is not None
    assert f"Серия {number} {word}, не отмечен Аср" in message.text  # noqa: RUF001


async def test_the_streak_with_juma(factory: Factory) -> None:
    for day in (TODAY - days(1), TODAY, TOMORROW):
        await full_day(factory, day)
    chat = Chat(factory)
    await chat.at("12:30", FRIDAY)

    message = await chat.of("zuhr", "14:53", FRIDAY)

    assert message is not None and "Серия 3 дня, не отмечена Джума" in message.text


async def test_a_broken_streak_is_not_named(factory: Factory) -> None:
    await full_day(factory, TODAY - days(2))
    await full_day(factory, TODAY - days(1), but=("isha",))
    chat = Chat(factory)
    await chat.at("15:35")

    message = await chat.of("asr", "16:15")

    assert message is not None and "Серия" not in message.text


@pytest.mark.parametrize(
    ("number", "words"),
    [
        (1, "1 день"),
        (2, "2 дня"),
        (4, "4 дня"),
        (5, "5 дней"),
        (11, "11 дней"),
        (12, "12 дней"),
        (14, "14 дней"),
        (21, "21 день"),
        (22, "22 дня"),
        (25, "25 дней"),
        (100, "100 дней"),
        (101, "101 день"),
        (111, "111 дней"),
    ],
)
def test_the_days_in_words(number: int, words: str) -> None:
    assert render.days_in_words(number) == words


# --- the buttons of the first reminder --------------------------------------------------------


async def test_the_first_reminder_loses_its_buttons(factory: Factory) -> None:
    telegram = Telegram()
    [first] = await telegram.run(factory, "15:35")

    [second] = await telegram.run(factory, "16:15")

    assert telegram.removed == [(OWNER_ID, first.message_id, None)]
    assert callback_data(second) == [data("asr")]
    assert await noted(factory) == [("asr", first.message_id, True)]


@pytest.mark.parametrize(
    "error",
    [
        TelegramBadRequest(SendMessage(chat_id=1, text="x"), "message to edit not found"),
        TelegramNetworkError(SendMessage(chat_id=1, text="x"), "no network"),
        RuntimeError(SECRET),
    ],
    ids=["deleted", "network", "unexpected"],
)
async def test_buttons_that_cannot_be_taken_off_change_nothing_else(
    factory: Factory, caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    caplog.set_level(logging.DEBUG, logger="app")
    telegram = Telegram()
    await telegram.run(factory, "15:35")
    telegram.fail_edit = error

    assert len(await telegram.run(factory, "16:15")) == 1

    assert await telegram.run(factory, "16:16") == []
    assert len(telegram.removed) == 1
    assert SECRET not in caplog.text


async def test_a_first_reminder_with_no_stored_message(factory: Factory) -> None:
    telegram = Telegram()
    await telegram.run(factory, "15:35")
    async with factory() as session:
        await session.execute(text("UPDATE prayer_reminders SET message_id = NULL"))
        await session.commit()

    assert len(await telegram.run(factory, "16:15")) == 1
    assert telegram.removed == []


async def test_a_first_reminder_sent_before_the_update_has_its_second(factory: Factory) -> None:
    """The row as the code of F-64 writes it."""
    async with factory() as session:
        await session.execute(
            text(
                "INSERT INTO prayer_reminders (user_id, day, prayer, sent_at, message_id)"
                " VALUES (:user, :day, 'asr', :at, 42)"
            ),
            {"user": await owner(factory), "day": TODAY, "at": at("15:35")},
        )
        await session.commit()
    telegram = Telegram()

    assert await telegram.run(factory, "16:14") == []
    assert len(await telegram.run(factory, "16:15")) == 1

    assert telegram.removed == [(OWNER_ID, 42, None)]


async def test_a_prayer_marked_while_the_second_is_sent_keeps_the_first_buttons(
    factory: Factory,
) -> None:
    telegram = Telegram()
    await telegram.run(factory, "15:35")

    async def press_read() -> None:
        await mark(factory, "asr", at("16:15"))

    telegram.on_send = press_read
    await telegram.run(factory, "16:15")

    assert telegram.removed == []


async def test_a_press_waits_for_the_buttons_to_be_taken_off(factory: Factory) -> None:
    """So «✅» of the press is drawn after the removal, not before it."""
    telegram = Telegram()
    await telegram.run(factory, "15:35")
    presses: list[asyncio.Task[Any]] = []
    waited: list[bool] = []

    async def press_read() -> None:
        presses.append(asyncio.create_task(mark(factory, "asr", at("16:15"))))
        done, _ = await asyncio.wait(presses, timeout=0.5)
        waited.append(not done)

    telegram.on_edit = press_read
    await telegram.run(factory, "16:15")
    [result] = await asyncio.gather(*presses)

    assert waited == [True] and result.changed


async def test_the_button_of_the_second_reminder_marks_and_can_be_taken_back(
    today_factory: Factory,
) -> None:
    yesterday = real_today() - days(1)
    chat = Chat(today_factory)
    await chat.at("15:35", yesterday)
    [message] = [m for m in await chat.at("16:15", yesterday) if "Не отмечен" in m.text]  # noqa: RUF001
    [pressed] = callback_data(message)

    await press(chat.harness, pressed)

    [(count, _), (undo, back)] = labels(chat.harness)
    assert (count, undo) == ("✅ Аср, 1 из 5", "Отменить")  # noqa: RUF001
    await press(chat.harness, back)
    assert labels(chat.harness) == [("Прочитал", pressed)]


# --- whose reminder ---------------------------------------------------------------------------


async def test_every_user_has_their_own_second_reminder(factory: Factory) -> None:
    stranger = await owner(factory, STRANGER)
    async with UnitOfWork(factory, stranger, clock=FixedClock(at("10:00"))) as uow:
        await preferences.set_enabled(uow, True)
        await uow.commit()
    telegram = Telegram()
    assert len(await telegram.run(factory, "15:35")) == 2

    async with UnitOfWork(factory, stranger, clock=FixedClock(at("15:50"))) as uow:
        await marks.mark_prayer(uow, "asr", TODAY)
        await uow.commit()
    [message] = await telegram.run(factory, "16:15")

    assert message.chat_id == OWNER_ID
    assert [chat for chat, _, _ in telegram.removed] == [OWNER_ID]


# --- the migration ----------------------------------------------------------------------------


async def test_the_migration_keeps_the_sent_reminders(
    session_factory: Factory, database_url: str
) -> None:
    user_id = await owner(session_factory)
    config = alembic_config(database_url)

    async def query(statement: str, **values: Any) -> list[Any]:
        engine = create_async_engine(database_url)
        async with engine.begin() as connection:
            result = await connection.execute(text(statement), values)
            found = list(result) if result.returns_rows else []
        await engine.dispose()
        return found

    async def columns() -> set[str]:
        engine = create_async_engine(database_url)
        async with engine.connect() as connection:
            found = await connection.run_sync(lambda c: inspect(c).get_columns("prayer_reminders"))
        await engine.dispose()
        return {column["name"] for column in found}

    await asyncio.to_thread(command.downgrade, config, "0013")
    try:
        assert "second_sent_at" not in await columns()
        await query(
            "INSERT INTO prayer_reminders (user_id, day, prayer, sent_at, message_id)"
            " VALUES (:user, :day, 'asr', :at, 42)",
            user=user_id,
            day=TODAY,
            at=at("15:35"),
        )
    finally:
        await asyncio.to_thread(command.upgrade, config, "head")

    assert "second_sent_at" in await columns()
    [row] = await query("SELECT message_id, second_sent_at FROM prayer_reminders")
    assert tuple(row) == (42, None)
