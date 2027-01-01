"""F-66: the command `/namaz` — the times of the day, the marks, the buttons and the streak.

The bot runs by a clock the test sets, over the timetable of `test_prayer_marks`, around
30 December 2026, a Wednesday, in Dushanbe: Fajr 06:06, sunrise 07:40, Zuhr 12:31, Asr 15:23,
sunset 17:15, Maghrib 17:20, Isha 18:50. The jamaat is Fajr 06:30, Zuhr and Juma 13:00, Asr
15:40, Maghrib 17:20, Isha 19:00.
"""
# ruff: noqa: RUF001 - Russian names of the prayers.

import logging
from datetime import date, time
from typing import Any

import pytest
from aiogram.methods import AnswerCallbackQuery, EditMessageText
from aiogram.types import BotCommand

from app.bot.commands import COMMANDS
from app.bot.handlers import prayer as prayer_handlers
from app.services.clock import SystemClock
from app.services.prayer import marks, preferences
from app.services.settings.service import UpdateSettingsData, update_settings
from tests.test_clean_chat import Chat as CleanChat
from tests.test_prayer_marks import (
    FIVE,
    ON_TIME,
    QAZA,
    at,
    day_of,
    days,
    factory,
    full_day,
    mark,
    migrated,
    session_factory,
)
from tests.test_prayer_reminders import preliminary
from tests.test_prayer_settings import (
    FRIDAY,
    TODAY,
    Owner,
    buttons,
    call,
    owner,
    seed,
    stored,
    uow_of,
)
from tests.test_prayer_table import Factory
from tests.test_settings import press, requests
from tests.test_text_message import STRANGER_ID, callback_data

__all__ = ["factory", "migrated", "preliminary", "session_factory"]

TOMORROW = TODAY + days(1)


class Now:
    """The clock of the whole bot."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.moment = at("16:00")
        monkeypatch.setattr(SystemClock, "now", lambda _: self.moment)

    def set(self, clock: str, day: date = TODAY) -> None:
        self.moment = at(clock, day)


@pytest.fixture
def now(monkeypatch: pytest.MonkeyPatch) -> Now:
    return Now(monkeypatch)


async def ask(factory: Factory, command: str = "/namaz") -> Any:
    """The only answer to the command; the model is not asked."""
    harness = Owner(factory)
    await harness.say(command)
    assert harness.ai.requests == []
    [message] = harness.sent()
    return message


def line(text: str, name: str) -> str:
    """The line of a prayer."""
    [found] = [line for line in text.splitlines() if name in line]
    return found


def own(action: str, prayer: str, day: date = TODAY) -> str:
    return f"namaz:{action}:{day.isoformat()}:{prayer}"


async def pressed(factory: Factory, button: str) -> tuple[Any, Any]:
    """The answer to a press and the message after it; None: the message stays as it was."""
    harness = Owner(factory)
    await press(harness, button)
    assert harness.sent() == []
    edits = requests(harness, EditMessageText)
    return requests(harness, AnswerCallbackQuery)[-1], edits[-1] if edits else None


# --- what it shows ----------------------------------------------------------------------------


async def test_five_prayers_with_the_jamaat_and_the_count(factory: Factory, now: Now) -> None:
    await mark(factory, "fajr", at("06:40"))
    await mark(factory, "zuhr", at("15:30"))  # after the start of Asr

    text = (await ask(factory)).text

    for name, start, jamaat in (
        ("Фаджр", "06:06", "06:30"),
        ("Зухр", "12:31", "13:00"),
        ("Аср", "15:23", "15:40"),
        ("Магриб", "17:20", "17:20"),
        ("Иша", "18:50", "19:00"),
    ):
        found = line(text, name)
        assert start in found and f"джамаат {jamaat}" in found
    assert "✅" in line(text, "Фаджр") and "каза" not in line(text, "Фаджр")
    assert "каза" in line(text, "Зухр")
    assert "✅" not in line(text, "Аср")
    assert "2 из 5" in text
    assert "Душанбе" in text and "среда, 30 декабря" in text
    assert "Джума" not in text
    assert "редварительн" not in text


async def test_the_streak_is_named(factory: Factory, now: Now) -> None:
    assert "Серия: 0 дней" in (await ask(factory)).text

    for number in (1, 2):
        await full_day(factory, TODAY - days(number))

    assert "Серия: 2 дня" in (await ask(factory)).text


async def test_on_a_friday_zuhr_is_juma(factory: Factory, now: Now) -> None:
    now.set("14:00", FRIDAY)
    message = await ask(factory)

    assert "12:31" in line(message.text, "Джума")
    assert "джамаат 13:00" in line(message.text, "Джума")
    assert "Зухр" not in message.text
    assert own("m", "zuhr", FRIDAY) in callback_data(message)
    assert any("Джума" in b.text for row in message.reply_markup.inline_keyboard for b in row)


async def test_juma_has_its_own_jamaat(factory: Factory, now: Now) -> None:
    await call(factory, preferences.set_jamaat, "juma", time(13, 30), at=at("10:00"))

    assert "джамаат 13:00" in line((await ask(factory)).text, "Зухр")
    now.set("14:00", FRIDAY)
    assert "джамаат 13:30" in line((await ask(factory)).text, "Джума")


async def test_preliminary_times_are_named_so(preliminary: Factory, now: Now) -> None:
    now.set("16:00", date(2027, 1, 6))

    assert "редварительн" in (await ask(preliminary)).text


async def test_after_midnight_the_past_day_is_shown_until_fajr(factory: Factory, now: Now) -> None:
    await mark(factory, "asr", at("15:30"))
    for clock in ("00:30", "06:06"):
        now.set(clock, TOMORROW)
        message = await ask(factory)
        assert "30 декабря" in message.text and "1 из 5" in message.text
        assert own("m", "isha") in callback_data(message)

    now.set("06:07", TOMORROW)
    message = await ask(factory)
    assert "31 декабря" in message.text and "0 из 5" in message.text
    assert callback_data(message)[:1] == [own("m", "fajr", TOMORROW)]


async def test_the_friday_lasts_after_midnight(factory: Factory, now: Now) -> None:
    now.set("00:30", FRIDAY + days(1))

    assert "Джума" in (await ask(factory)).text


async def test_the_night_before_a_friday_is_a_thursday(factory: Factory, now: Now) -> None:
    now.set("00:30", FRIDAY)

    text = (await ask(factory)).text

    assert "четверг" in text and "Джума" not in text


async def test_the_day_is_of_the_place_and_the_times_of_the_owners_zone(
    factory: Factory, now: Now
) -> None:
    zone = UpdateSettingsData(timezone="America/New_York")
    await call(factory, update_settings, zone, at=at("10:00"))
    now.set("06:30", TOMORROW)  # 20:30 of the 30th for the owner

    text = (await ask(factory)).text

    assert "31 декабря" in text
    assert "20:07" in line(text, "Фаджр") and "джамаат 20:31" in line(text, "Фаджр")
    assert "America/New_York" in text


async def test_the_day_follows_the_zone_of_the_place(session_factory: Factory, now: Now) -> None:
    """In Dushanbe it is past Fajr, in Istanbul it is 04:30 and still the day before."""
    await call(session_factory, preferences.set_city, "istanbul", at=at("10:00"))
    await call(session_factory, preferences.set_enabled, True, at=at("10:00"))
    now.set("06:30", TOMORROW)

    text = (await ask(session_factory)).text

    assert "Стамбул" in text and "30 декабря" in text


async def test_without_a_jamaat_only_the_start_is_shown(factory: Factory, now: Now) -> None:
    await call(factory, preferences.clear_jamaat, "asr", at=at("10:00"))

    found = line((await ask(factory)).text, "Аср")

    assert "15:23" in found and "джамаат" not in found


async def test_a_jamaat_after_the_end_is_not_shown(factory: Factory, now: Now) -> None:
    """As in the reminder: waiting for it would miss the prayer."""
    await call(factory, preferences.set_jamaat, "maghrib", time(18, 40), at=at("10:00"))
    await call(factory, preferences.set_correction, "isha", -20, at=at("10:00"))

    found = line((await ask(factory)).text, "Магриб")

    assert "17:20" in found and "джамаат" not in found


async def test_a_day_without_times(session_factory: Factory, now: Now) -> None:
    await call(session_factory, preferences.set_enabled, True, at=at("10:00", TODAY - days(3)))

    message = await ask(session_factory)

    assert "нет времени намазов" in message.text
    assert "0 из 5" in message.text
    # The marks do not wait for the times.
    assert callback_data(message) == [own("m", prayer) for prayer in FIVE]


async def test_a_paused_day_says_so(factory: Factory, now: Now) -> None:
    assert "ауза" not in (await ask(factory)).text
    await call(factory, preferences.pause_prayers, 1, at=at("10:00"))

    assert "ауза" in (await ask(factory)).text


async def test_the_day_of_switching_on_is_not_counted(session_factory: Factory, now: Now) -> None:
    await seed(session_factory, TODAY - days(2))
    await call(session_factory, preferences.set_enabled, True, at=at("10:00"))

    assert "со следующего Фаджра" in (await ask(session_factory)).text

    now.set("16:00", TOMORROW)
    assert "со следующего Фаджра" not in (await ask(session_factory)).text


# --- switched off -----------------------------------------------------------------------------


async def test_switched_off_offers_to_switch_on(session_factory: Factory, now: Now) -> None:
    await seed(session_factory, TODAY - days(2))

    message = await ask(session_factory)

    assert "ыключен" in message.text and "из 5" not in message.text
    assert callback_data(message) == ["nmz:on:1"]
    [[button]] = message.reply_markup.inline_keyboard
    assert button.text == "Включить"

    await press(Owner(session_factory), "nmz:on:1")
    assert (await stored(session_factory)).prayer_enabled is True
    assert "0 из 5" in (await ask(session_factory)).text


# --- the buttons ------------------------------------------------------------------------------


async def test_only_what_has_begun_can_be_marked(factory: Factory, now: Now) -> None:
    await mark(factory, "fajr", at("06:40"))

    message = await ask(factory)

    assert callback_data(message) == [own("u", "fajr"), own("m", "zuhr"), own("m", "asr")]


async def test_a_press_marks_and_redraws_the_day(factory: Factory, now: Now) -> None:
    said, edited = await pressed(factory, own("m", "asr"))

    assert (await day_of(factory)).marks["asr"] == ON_TIME
    assert "Аср" in said.text
    assert "✅" in line(edited.text, "Аср") and "1 из 5" in edited.text
    assert buttons(edited.reply_markup) == [own("m", "fajr"), own("m", "zuhr"), own("u", "asr")]


async def test_a_mark_is_taken_back(factory: Factory, now: Now) -> None:
    await mark(factory, "asr", at("15:30"))

    _, edited = await pressed(factory, own("u", "asr"))

    assert (await day_of(factory)).count == 0
    assert "0 из 5" in edited.text and own("m", "asr") in buttons(edited.reply_markup)


async def test_a_qaza_can_be_corrected_to_on_time(factory: Factory, now: Now) -> None:
    await mark(factory, "fajr", at("08:00"))
    assert (await day_of(factory)).marks["fajr"] == QAZA
    assert own("t", "fajr") in callback_data(await ask(factory))

    _, edited = await pressed(factory, own("t", "fajr"))

    assert (await day_of(factory)).marks["fajr"] == ON_TIME
    assert "каза" not in line(edited.text, "Фаджр")
    assert own("t", "fajr") not in buttons(edited.reply_markup)


async def test_a_correction_does_not_make_a_mark(factory: Factory, now: Now) -> None:
    """«Вовремя» of an old message: the mark was taken back since."""
    _, edited = await pressed(factory, own("t", "fajr"))

    assert (await day_of(factory)).marks["fajr"] is None
    assert own("m", "fajr") in buttons(edited.reply_markup)


async def test_a_fifth_mark_of_the_day_adds_to_the_streak(factory: Factory, now: Now) -> None:
    await full_day(factory, TODAY, but=("isha",))
    now.set("19:00")

    _, edited = await pressed(factory, own("m", "isha"))

    assert "5 из 5" in edited.text and "Серия: 1 день" in edited.text


async def test_a_button_keeps_its_day(factory: Factory, now: Now) -> None:
    """Pressed the next day, a message of today marks and shows today."""
    now.set("10:00", TOMORROW)

    _, edited = await pressed(factory, own("m", "isha"))

    assert (await day_of(factory, TODAY)).marks["isha"] == QAZA
    assert (await day_of(factory, TOMORROW, at("10:00", TOMORROW))).count == 0
    assert "30 декабря" in edited.text
    assert buttons(edited.reply_markup)[0] == own("m", "fajr")


async def test_a_press_before_the_start_is_refused(factory: Factory, now: Now) -> None:
    said, edited = await pressed(factory, own("m", "isha"))

    assert "ещё не наступило" in said.text and said.show_alert
    assert edited is None
    assert (await day_of(factory)).count == 0


async def test_a_press_after_seven_days_is_refused(factory: Factory, now: Now) -> None:
    said, edited = await pressed(factory, own("m", "asr", TODAY - days(8)))

    assert "7 дней" in said.text and edited is None


async def test_a_press_when_switched_off_is_refused(factory: Factory, now: Now) -> None:
    await call(factory, preferences.set_enabled, False, at=at("15:50"))

    for action in "mut":
        said, edited = await pressed(factory, own(action, "asr"))
        assert "выключен" in said.text and edited is None


@pytest.mark.parametrize(
    "button",
    [
        "namaz:",
        "namaz:m",
        "namaz:x:2026-12-30:asr",
        "namaz:m:2026-13-30:asr",
        "namaz:m:вчера:asr",
        "namaz:m:2026-12-30:juma",
        "namaz:m:2026-12-30:asr:1",
    ],
)
async def test_broken_button_data(factory: Factory, now: Now, button: str) -> None:
    _, edited = await pressed(factory, button)

    assert edited is None
    assert (await day_of(factory)).count == 0


async def test_every_button_fits_into_telegram(factory: Factory, now: Now) -> None:
    now.set("23:00")

    assert all(len(found.encode()) <= 64 for found in callback_data(await ask(factory)))


# --- who and how ------------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["/NAMAZ", "/namaz сегодня"])
async def test_the_command_in_other_forms(factory: Factory, now: Now, command: str) -> None:
    assert "из 5" in (await ask(factory, command)).text


async def test_a_stranger_gets_no_times(factory: Factory, now: Now) -> None:
    harness = Owner(factory)

    await harness.say("/namaz", sender=STRANGER_ID)

    assert all("из 5" not in message.text for message in harness.sent())


async def test_a_forwarded_command_is_data(factory: Factory, now: Now) -> None:
    harness = Owner(factory)
    origin = {"type": "hidden_user", "sender_user_name": "Кто-то", "date": 1_700_000_000}

    await harness.send(text="/namaz", forward_origin=origin)

    assert all("из 5" not in message.text for message in harness.sent())


async def test_marks_of_another_user_are_not_shown(factory: Factory, now: Now) -> None:
    async with uow_of(factory, await owner(factory, STRANGER_ID), at("15:30")) as uow:
        await preferences.set_enabled(uow, True)
        await marks.mark_prayer(uow, "asr", TODAY)
        await uow.commit()

    assert "0 из 5" in (await ask(factory)).text


async def test_coordinates_stay_out_of_the_log(
    factory: Factory, now: Now, caplog: pytest.LogCaptureFixture
) -> None:
    await call(factory, preferences.set_location, 38.56123, 68.78765, at=at("10:00"))
    caplog.set_level(logging.DEBUG, logger="app")

    text = (await ask(factory)).text

    assert "Своя точка" in text
    assert "38.56" not in caplog.text + text and "68.78" not in caplog.text + text


def test_the_command_is_in_the_menu() -> None:
    assert "намаз" in COMMANDS["namaz"].lower()
    assert BotCommand(command="namaz", description=COMMANDS["namaz"])


async def test_the_day_stays_in_the_clean_chat_while_it_is_marked(
    factory: Factory, now: Now
) -> None:
    chat = CleanChat(factory)
    [fallback] = [r for r in chat.dispatcher.sub_routers if r.name == "fallback"]
    chat.dispatcher.sub_routers.remove(fallback)
    chat.dispatcher.include_router(prayer_handlers.create_router())
    await chat.write("/namaz")
    [shown] = chat.seen()
    assert "0 из 5" in shown

    await chat.press(own("m", "asr"))

    [shown] = chat.seen()
    assert "1 из 5" in shown
