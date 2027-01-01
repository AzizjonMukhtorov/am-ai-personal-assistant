"""F-64: the first reminder of a prayer.

The job of the reminders is run with a fixed clock over the timetable of `test_prayer_marks`,
around 30 December 2026, a Wednesday, in Dushanbe: Fajr 06:06, sunrise 07:40, Zuhr 12:31, Asr
15:23, sunset 17:15, Maghrib 17:20, Isha 18:50. The jamaat of Dushanbe is Fajr +24, Asr +17,
Maghrib +0, Isha +10, Zuhr and Juma 13:00. The buttons work by the real clock, so their tests
take the days around the real today.

The owner's decision of 31 December 2026: on a day with preliminary times the reminder does
not come before the real start of the prayer, so a margin is added to the start.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import AnswerCallbackQuery, EditMessageReplyMarkup, SendMessage
from alembic import command
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import create_async_engine

from app import main
from app.config import PRAYER_PRELIMINARY_MARGIN_MINUTES
from app.scheduler import jobs
from app.scheduler.jobs import (
    PRAYERS_JOB_ID,
    JobContext,
    configure,
    prayers_job,
    schedule_prayers,
    send_prayer_reminders,
)
from app.scheduler.service import create_scheduler
from app.services.clock import FixedClock
from app.services.prayer import marks, preferences
from app.services.settings.service import UpdateSettingsData, update_settings
from app.services.uow import UnitOfWork
from app.services.users import get_or_create_user
from tests.test_prayer_marks import at, day_of, days, factory, mark, migrated, session_factory
from tests.test_prayer_settings import (
    DUSHANBE,
    FRIDAY,
    TODAY,
    Owner,
    call,
    owner,
    seed,
    table_day,
)
from tests.test_prayer_table import Factory, alembic_config
from tests.test_settings import press, requests
from tests.test_text_message import Harness, callback_data
from tests.test_whitelist import OWNER_ID

__all__ = ["factory", "migrated", "session_factory"]

FIVE = ("fajr", "zuhr", "asr", "maghrib", "isha")
NAMES = {"fajr": "Фаджр", "zuhr": "Зухр", "asr": "Аср", "maghrib": "Магриб", "isha": "Иша"}  # noqa: RUF001
TOMORROW = TODAY + timedelta(days=1)
# A Wednesday and a Friday of a month that is not published: the times of 2026 stand in.
LATER = date(2027, 1, 6)
LATER_FRIDAY = date(2027, 1, 8)
STRANGER = 222


class Chat:
    """What the owner receives when the job of the reminders runs at a moment."""

    def __init__(self, factory: Factory) -> None:
        self.factory = factory
        self.harness = Owner(factory)

    async def at(self, clock: str, day: date = TODAY) -> list[SendMessage]:
        seen = len(self.harness.sent())
        await send_prayer_reminders(
            self.harness.bot, self.factory, clock=FixedClock(at(clock, day))
        )
        return self.harness.sent()[seen:]

    async def of(self, prayer: str, clock: str, day: date = TODAY) -> SendMessage | None:
        """The reminder of this prayer among what comes at the moment."""
        found = [m for m in await self.at(clock, day) if prayer_of(m) == prayer]
        assert len(found) <= 1
        return found[0] if found else None


def prayer_of(message: SendMessage) -> str:
    return callback_data(message)[0].rsplit(":", 1)[1]


def came(messages: list[SendMessage]) -> list[str]:
    return [callback_data(message)[0] for message in messages]


def data(prayer: str, day: date = TODAY, action: str = "m") -> str:
    return f"pray:{action}:{day.isoformat()}:{prayer}"


async def set_to(factory: Factory, function: Any, *args: Any, clock: str = "10:00") -> Any:
    return await call(factory, function, *args, at=at(clock))


async def rows(factory: Factory) -> list[tuple[int, date, str, int | None]]:
    async with factory() as session:
        found = await session.execute(
            text("SELECT user_id, day, prayer, message_id FROM prayer_reminders ORDER BY day")
        )
        return [tuple(row) for row in found]  # type: ignore[misc]


async def publish(factory: Factory, *table: Any) -> None:
    async with UnitOfWork(factory, await owner(factory)) as uow:
        await uow.prayer_table.replace(list(table))
        await uow.commit()


@pytest.fixture
async def preliminary(session_factory: Factory) -> AsyncIterator[Factory]:
    """Only the same days of 2026 are in the table; the prayers are switched on."""
    await seed_year_before(session_factory)
    await call(session_factory, preferences.set_enabled, True, at=at("12:00", date(2027, 1, 1)))
    yield session_factory


async def seed_year_before(factory: Factory) -> None:
    await publish(factory, *(table_day(date(2026, 1, 1) + days(n)) for n in range(20)))


# --- when it comes ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("prayer", "early", "due", "start", "jamaat"),
    [
        ("fajr", "06:24", "06:25", "06:06", "06:30"),
        ("zuhr", "12:49", "12:50", "12:31", "13:00"),
        ("asr", "15:34", "15:35", "15:23", "15:40"),
        ("maghrib", "17:14", "17:15", "17:20", "17:20"),
        ("isha", "18:54", "18:55", "18:50", "19:00"),
    ],
)
async def test_the_reminder_comes_before_the_jamaat(
    factory: Factory, prayer: str, early: str, due: str, start: str, jamaat: str
) -> None:
    chat = Chat(factory)
    assert await chat.of(prayer, early) is None

    message = await chat.of(prayer, due)

    assert message is not None and message.chat_id == OWNER_ID
    assert NAMES[prayer] in message.text
    assert start in message.text and jamaat in message.text
    assert "редварительн" not in message.text
    assert callback_data(message) == [data(prayer)]
    [[button]] = message.reply_markup.inline_keyboard  # type: ignore[union-attr]
    assert button.text == "Прочитал"


async def test_juma_comes_half_an_hour_before_and_replaces_zuhr(factory: Factory) -> None:
    chat = Chat(factory)
    assert await chat.at("12:29", FRIDAY) == []

    [message] = await chat.at("12:30", FRIDAY)

    assert "Джума" in message.text and "Зухр" not in message.text  # noqa: RUF001
    assert "13:00" in message.text
    assert callback_data(message) == [data("zuhr", FRIDAY)]
    assert await chat.at("12:50", FRIDAY) == []


async def test_without_a_jamaat_it_comes_at_the_start(factory: Factory) -> None:
    await set_to(factory, preferences.clear_jamaat, "asr")
    chat = Chat(factory)
    assert await chat.of("asr", "15:22") is None

    message = await chat.of("asr", "15:23")

    assert message is not None and "15:23" in message.text
    assert "жамаат" not in message.text


async def test_juma_without_a_jamaat_comes_before_the_start_of_zuhr(factory: Factory) -> None:
    await set_to(factory, preferences.clear_jamaat, "juma")
    chat = Chat(factory)
    assert await chat.at("12:00", FRIDAY) == []

    [message] = await chat.at("12:01", FRIDAY)

    assert "Джума" in message.text and "12:31" in message.text
    assert "жамаат" not in message.text


async def test_a_place_with_no_jamaat_is_reminded_at_the_start(factory: Factory) -> None:
    await set_to(factory, preferences.set_city, "khujand")  # three minutes before Dushanbe
    chat = Chat(factory)
    assert await chat.of("zuhr", "12:27") is None

    assert await chat.of("zuhr", "12:28") is not None


async def test_a_jamaat_before_the_start_of_fajr_is_reminded_of_in_the_night(
    factory: Factory,
) -> None:
    """The day of the prayers has not begun yet, the reminder of the next Fajr still comes."""
    await set_to(factory, preferences.jamaat_at_start, "fajr")

    assert await Chat(factory).of("fajr", "06:00") is None
    message = await Chat(factory).of("fajr", "06:01")

    assert message is not None and callback_data(message) == [data("fajr")]


async def test_a_reminder_time_past_the_end_falls_back_to_the_start(factory: Factory) -> None:
    await set_to(factory, preferences.set_jamaat, "zuhr", time(15, 0))
    await publish(factory, replace(table_day(TOMORROW), asr=time(14, 50)))
    chat = Chat(factory)
    assert await chat.of("zuhr", "12:30", TOMORROW) is None

    assert await chat.of("zuhr", "12:31", TOMORROW) is not None


# --- once only, and not when it is not wanted -------------------------------------------------


async def test_a_reminder_comes_once(factory: Factory) -> None:
    assert await Chat(factory).of("asr", "15:35") is not None

    for clock in ("15:35", "15:36", "16:14"):  # a new `Chat` is a restarted bot
        assert await Chat(factory).at(clock) == []
    assert await Chat(factory).of("asr", "15:35", TOMORROW) is not None


async def test_two_runs_at_once_send_one_message(factory: Factory) -> None:
    chat = Chat(factory)

    await asyncio.gather(chat.at("15:35"), chat.at("15:35"))

    assert came(chat.harness.sent()) == [data("asr")]


async def test_the_message_is_kept_for_the_second_reminder(factory: Factory) -> None:
    await Chat(factory).at("15:35")

    assert await rows(factory) == [(await owner(factory), TODAY, "asr", 100)]


async def test_a_marked_prayer_is_not_reminded_of(factory: Factory) -> None:
    await mark(factory, "asr", at("15:25"))

    assert await Chat(factory).at("15:35") == []


async def test_a_marked_juma_is_not_reminded_of(factory: Factory) -> None:
    await mark(factory, "zuhr", at("12:31", FRIDAY), FRIDAY)

    assert await Chat(factory).at("12:50", FRIDAY) == []


async def test_a_muted_prayer_is_not_reminded_of(factory: Factory) -> None:
    await set_to(factory, preferences.set_prayer_reminder, "zuhr", False)
    chat = Chat(factory)

    assert await chat.at("12:50") == []
    assert await chat.at("12:30", FRIDAY) == []
    assert await chat.of("asr", "15:35") is not None


async def test_a_pause_stops_the_reminders_for_its_days(factory: Factory) -> None:
    await set_to(factory, preferences.pause_prayers, 1, clock="05:00")
    chat = Chat(factory)

    for clock in ("06:25", "12:50", "15:35", "17:15", "18:55"):
        assert await chat.at(clock) == []

    assert await chat.of("fajr", "06:25", TOMORROW) is None  # Fajr of that day is 06:07
    assert await chat.of("fajr", "06:26", TOMORROW) is not None


async def test_a_pause_taken_off_in_the_day_brings_the_reminders_back(factory: Factory) -> None:
    await set_to(factory, preferences.pause_prayers, 3)
    assert await Chat(factory).at("12:50") == []

    await set_to(factory, preferences.resume_prayers, clock="14:00")

    assert await Chat(factory).of("asr", "15:35") is not None


async def test_switched_off_prayers_have_no_reminders(factory: Factory) -> None:
    await set_to(factory, preferences.set_enabled, False)

    for clock in ("06:25", "12:50", "15:35", "17:15", "18:55"):
        assert await Chat(factory).at(clock) == []


async def test_never_switched_on_prayers_have_no_reminders(session_factory: Factory) -> None:
    await seed(session_factory, TODAY - days(2))

    assert await Chat(session_factory).at("15:35") == []


async def test_switching_on_reminds_of_the_prayer_going_on(session_factory: Factory) -> None:
    await seed(session_factory, TODAY - days(2))
    await call(session_factory, preferences.set_enabled, True, at=at("15:50"))

    assert came(await Chat(session_factory).at("15:50")) == [data("asr")]


async def test_a_day_without_times_has_no_reminders(session_factory: Factory) -> None:
    await call(session_factory, preferences.set_enabled, True, at=at("12:00", TODAY - days(3)))

    assert await Chat(session_factory).at("15:35") == []


# --- late, but only while it is the time of the prayer ----------------------------------------


@pytest.mark.parametrize(
    ("prayer", "last", "over"),
    [
        ("fajr", "07:39", "07:40"),
        ("zuhr", "15:22", "15:23"),
        ("asr", "17:14", "17:15"),
        ("maghrib", "18:49", "18:50"),
    ],
)
async def test_a_late_reminder_comes_only_before_the_end(
    factory: Factory, prayer: str, last: str, over: str
) -> None:
    assert await Chat(factory).of(prayer, over) is None
    assert await Chat(factory).of(prayer, last) is not None


async def test_a_late_isha_comes_after_midnight_and_not_after_fajr(factory: Factory) -> None:
    assert await Chat(factory).of("isha", "06:07", TOMORROW) is None

    message = await Chat(factory).of("isha", "00:30", TOMORROW)

    assert message is not None and callback_data(message) == [data("isha")]


class Unreachable:
    def __init__(self) -> None:
        self.down = True
        self.sent = 0

    async def send_message(self, chat_id: int, text: str, **_: Any) -> Any:
        if self.down:
            raise TelegramNetworkError(SendMessage(chat_id=chat_id, text=text), "no network")
        self.sent += 1
        return SimpleNamespace(message_id=7)


async def test_a_message_telegram_did_not_take_is_tried_again(factory: Factory) -> None:
    bot: Any = Unreachable()
    await send_prayer_reminders(bot, factory, clock=FixedClock(at("15:35")))
    assert await rows(factory) == []

    bot.down = False
    await send_prayer_reminders(bot, factory, clock=FixedClock(at("15:36")))

    assert bot.sent == 1
    assert [row[3] for row in await rows(factory)] == [7]


async def test_it_is_not_tried_after_the_time_of_the_prayer(factory: Factory) -> None:
    bot: Any = Unreachable()
    await send_prayer_reminders(bot, factory, clock=FixedClock(at("15:35")))

    bot.down = False
    await send_prayer_reminders(bot, factory, clock=FixedClock(at("17:15")))

    assert await Chat(factory).of("asr", "17:15") is None


# --- changes in the course of the day ---------------------------------------------------------


async def test_a_jamaat_moved_later_moves_the_reminder(factory: Factory) -> None:
    await set_to(factory, preferences.set_jamaat, "asr", time(16, 0))

    assert await Chat(factory).of("asr", "15:35") is None
    message = await Chat(factory).of("asr", "15:55")

    assert message is not None and "16:00" in message.text


async def test_a_jamaat_moved_after_the_reminder_brings_no_second_one(factory: Factory) -> None:
    await Chat(factory).at("15:35")

    await set_to(factory, preferences.set_jamaat, "asr", time(16, 30), clock="15:36")

    [message] = await Chat(factory).at("16:25")  # the second reminder, due at 16:15
    assert "Начало" not in message.text


async def test_a_correction_moves_the_reminder(factory: Factory) -> None:
    await set_to(factory, preferences.set_correction, "asr", 10)

    assert await Chat(factory).of("asr", "15:35") is None
    assert await Chat(factory).of("asr", "15:45") is not None


async def test_a_change_of_place_moves_the_reminders(factory: Factory) -> None:
    await set_to(factory, preferences.set_city, "khorugh")  # eleven minutes before Dushanbe

    assert await Chat(factory).of("asr", "15:11") is None
    assert await Chat(factory).of("asr", "15:12") is not None
    await set_to(factory, preferences.set_city, "dushanbe", clock="15:13")
    assert await Chat(factory).at("15:35") == []


async def test_a_change_of_the_owners_zone_changes_the_clock_of_the_message(
    factory: Factory,
) -> None:
    await set_to(factory, update_settings, UpdateSettingsData(timezone="Europe/Moscow"))

    message = await Chat(factory).of("asr", "15:35")

    assert message is not None
    assert "13:23" in message.text and "13:40" in message.text


# --- preliminary times ------------------------------------------------------------------------


def test_the_margins_of_preliminary_times() -> None:
    """The largest differences of the published tables of 2025 and 2026."""
    assert PRAYER_PRELIMINARY_MARGIN_MINUTES == {
        "fajr": 16,
        "zuhr": 0,
        "asr": 19,
        "maghrib": 7,
        "isha": 7,
    }


@pytest.mark.parametrize(
    ("prayer", "early", "due"),
    [
        ("fajr", "06:24", "06:25"),  # late enough by the jamaat: not moved
        ("zuhr", "12:49", "12:50"),
        ("asr", "15:41", "15:42"),
        ("maghrib", "17:26", "17:27"),
        ("isha", "18:56", "18:57"),
    ],
)
async def test_a_preliminary_reminder_keeps_the_margin_after_the_start(
    preliminary: Factory, prayer: str, early: str, due: str
) -> None:
    assert await Chat(preliminary).of(prayer, early, LATER) is None

    message = await Chat(preliminary).of(prayer, due, LATER)

    assert message is not None and "редварительн" in message.text


async def test_the_margin_holds_for_a_jamaat_at_the_start(preliminary: Factory) -> None:
    await call(preliminary, preferences.jamaat_at_start, "fajr", at=at("10:00", LATER))

    assert await Chat(preliminary).of("fajr", "06:21", LATER) is None
    assert await Chat(preliminary).of("fajr", "06:22", LATER) is not None


async def test_the_margin_does_not_move_juma(preliminary: Factory) -> None:
    chat = Chat(preliminary)
    assert await chat.at("12:29", LATER_FRIDAY) == []

    [message] = await chat.at("12:30", LATER_FRIDAY)

    assert "Джума" in message.text and "редварительн" in message.text


async def test_the_margin_does_not_move_juma_without_a_jamaat(preliminary: Factory) -> None:
    await call(preliminary, preferences.clear_jamaat, "juma", at=at("10:00", LATER))

    assert len(await Chat(preliminary).at("12:01", LATER_FRIDAY)) == 1


async def test_the_official_table_of_the_day_replaces_the_preliminary_times(
    preliminary: Factory,
) -> None:
    assert await Chat(preliminary).of("asr", "15:35", LATER) is None

    await publish(preliminary, replace(table_day(LATER), asr=time(15, 20)))
    message = await Chat(preliminary).of("asr", "15:36", LATER)

    assert message is not None
    assert "15:37" in message.text and "редварительн" not in message.text


# --- whose reminder ---------------------------------------------------------------------------


async def test_every_user_has_their_own_reminders_and_marks(factory: Factory) -> None:
    async with factory() as session:
        stranger = (await get_or_create_user(session, telegram_id=STRANGER)).id
    async with UnitOfWork(factory, stranger, clock=FixedClock(at("10:00"))) as uow:
        await preferences.set_enabled(uow, True)
        await marks.mark_prayer(uow, "fajr", TODAY)
        await uow.commit()
    async with UnitOfWork(factory, stranger, clock=FixedClock(at("15:30"))) as uow:
        await marks.mark_prayer(uow, "asr", TODAY)
        await uow.commit()

    [message] = await Chat(factory).at("15:35")

    assert message.chat_id == OWNER_ID


async def test_coordinates_stay_out_of_the_log(
    factory: Factory, caplog: pytest.LogCaptureFixture
) -> None:
    await set_to(factory, preferences.set_location, 38.56123, 68.78765)
    caplog.set_level(logging.DEBUG, logger="app")

    sent = [m for clock in ("12:00", "13:00", "16:00") for m in await Chat(factory).at(clock)]

    assert sent
    assert "38.56" not in caplog.text and "68.78" not in caplog.text


# --- the job ----------------------------------------------------------------------------------


async def test_the_job_is_scheduled_every_minute(database_url: str) -> None:
    scheduler = create_scheduler(database_url)
    scheduler.start(paused=True)
    try:
        schedule_prayers(scheduler)
        schedule_prayers(scheduler)  # a restart replaces it
        [job] = [job for job in scheduler.get_jobs() if job.id == PRAYERS_JOB_ID]
        assert job.func is prayers_job
        first = job.trigger.get_next_fire_time(None, at("10:00") + timedelta(seconds=1))
        assert first == at("10:01")
    finally:
        scheduler.remove_all_jobs()
        scheduler.shutdown(wait=False)


async def test_the_bot_starts_the_job(session_factory: Factory, database_url: str) -> None:
    scheduler = create_scheduler(database_url)
    components: Any = SimpleNamespace(
        bot=Chat(session_factory).harness.bot, session_factory=session_factory, scheduler=scheduler
    )
    settings: Any = SimpleNamespace(owner_telegram_id=OWNER_ID, default_timezone="Asia/Dushanbe")
    try:
        await main.start_scheduler(components, settings)
        found = {job.id: job.func for job in scheduler.get_jobs()}
    finally:
        scheduler.remove_all_jobs()
        scheduler.shutdown(wait=False)

    assert found[PRAYERS_JOB_ID] is prayers_job


async def test_the_job_sends_with_the_configured_bot(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    async def send(bot: Any, factory: Any) -> None:
        seen.append((bot, factory))

    monkeypatch.setattr(jobs, "send_prayer_reminders", send)
    bot = Chat(session_factory).harness.bot
    configure(JobContext(bot=bot, session_factory=session_factory))

    await prayers_job()

    assert seen == [(bot, session_factory)]


async def test_the_migration_adds_and_drops_the_reminders(database_url: str) -> None:
    config = alembic_config(database_url)

    async def present() -> bool:
        engine = create_async_engine(database_url)
        async with engine.connect() as connection:
            names = await connection.run_sync(lambda c: inspect(c).get_table_names())
        await engine.dispose()
        return "prayer_reminders" in names

    await asyncio.to_thread(command.upgrade, config, "head")
    assert await present()
    await asyncio.to_thread(command.downgrade, config, "0012")
    assert not await present()
    await asyncio.to_thread(command.upgrade, config, "head")


# --- the button «Прочитал» --------------------------------------------------------------------


def real_today() -> date:
    return datetime.now(DUSHANBE).date()


def labels(harness: Harness) -> list[tuple[str, str]]:
    """Text and data of the buttons the pressed message got last."""
    markup = requests(harness, EditMessageReplyMarkup)[-1].reply_markup
    return [(b.text, b.callback_data or "") for row in markup.inline_keyboard for b in row]


def answer(harness: Harness) -> AnswerCallbackQuery:
    found: AnswerCallbackQuery = requests(harness, AnswerCallbackQuery)[-1]
    return found


async def marked(factory: Factory, day: date) -> list[str]:
    found = await day_of(factory, day, datetime.now(UTC))
    return [prayer for prayer in FIVE if found.marks[prayer] is not None]


@pytest.fixture
async def today_factory(session_factory: Factory) -> AsyncIterator[Factory]:
    """A timetable around the real today and the prayers switched on three days ago."""
    await seed(session_factory, real_today() - days(10), days=20)
    await call(
        session_factory,
        preferences.set_enabled,
        True,
        at=datetime.now(UTC) - days(3),
    )
    yield session_factory


async def test_the_button_of_the_reminder_marks_and_can_be_taken_back(
    today_factory: Factory,
) -> None:
    yesterday = real_today() - days(1)
    chat = Chat(today_factory)
    [message] = await chat.at("15:35", yesterday)
    [pressed] = callback_data(message)
    assert pressed == data("asr", yesterday)

    await press(chat.harness, pressed)

    assert await marked(today_factory, yesterday) == ["asr"]
    [(count, noop), (undo, back)] = labels(chat.harness)
    assert (count, undo) == ("✅ Аср, 1 из 5", "Отменить")  # noqa: RUF001
    assert back == data("asr", yesterday, "u")

    await press(chat.harness, noop)  # pressing the count changes nothing
    assert await marked(today_factory, yesterday) == ["asr"]

    await press(chat.harness, back)
    assert await marked(today_factory, yesterday) == []
    assert labels(chat.harness) == [("Прочитал", pressed)]


async def test_a_second_press_does_not_count_twice(today_factory: Factory) -> None:
    yesterday = real_today() - days(1)
    harness = Owner(today_factory)
    await press(harness, data("fajr", yesterday))

    await asyncio.gather(
        press(harness, data("asr", yesterday)), press(harness, data("asr", yesterday))
    )

    assert await marked(today_factory, yesterday) == ["fajr", "asr"]
    assert labels(harness)[0][0] == "✅ Аср, 2 из 5"  # noqa: RUF001


async def test_the_button_keeps_its_day_after_a_change_of_city(today_factory: Factory) -> None:
    day = real_today() - days(2)
    await call(today_factory, preferences.set_city, "istanbul", at=datetime.now(UTC))

    await press(Owner(today_factory), data("isha", day))

    assert await marked(today_factory, day) == ["isha"]
    assert await marked(today_factory, day + days(1)) == []


async def test_the_button_calls_a_friday_zuhr_juma(today_factory: Factory) -> None:
    friday = real_today() - days((real_today().weekday() - 4) % 7 or 7)
    harness = Owner(today_factory)

    await press(harness, data("zuhr", friday))

    assert labels(harness)[0][0] == "✅ Джума, 1 из 5"


@pytest.mark.parametrize(
    ("offset", "action", "alert"),
    [
        (1, "m", "Время ещё не наступило"),
        (-10, "m", "7 дней"),
        (-10, "u", "7 дней"),
    ],
)
async def test_a_press_that_cannot_be_taken_says_why(
    today_factory: Factory, offset: int, action: str, alert: str
) -> None:
    harness = Owner(today_factory)

    await press(harness, data("asr", real_today() + days(offset), action))

    assert alert in (answer(harness).text or "")
    assert answer(harness).show_alert
    assert requests(harness, EditMessageReplyMarkup) == []


async def test_a_press_with_the_prayers_switched_off_says_so(today_factory: Factory) -> None:
    await call(today_factory, preferences.set_enabled, False, at=datetime.now(UTC))
    harness = Owner(today_factory)

    await press(harness, data("asr", real_today() - days(1)))

    assert "выключен" in (answer(harness).text or "")
    assert requests(harness, EditMessageReplyMarkup) == []


@pytest.mark.parametrize(
    "broken",
    [
        "pray:",
        "pray:m",
        "pray:x:2026-12-30:asr",
        "pray:m:yesterday:asr",
        "pray:m:2026-13-01:asr",
        "pray:m:2026-12-30:witr",
        "pray:m:2026-12-30:juma:1",
    ],
)
async def test_a_broken_button_is_answered(today_factory: Factory, broken: str) -> None:
    harness = Owner(today_factory)

    await press(harness, broken)

    assert answer(harness).text == "Кнопка не распознана."
    assert requests(harness, EditMessageReplyMarkup) == []
