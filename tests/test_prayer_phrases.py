"""F-67: the prayers by a phrase — a mark, a new jamaat, the minutes left until a prayer.

The model is a fake that proposes prepared calls; what is checked is what the bot makes of
them. The bot runs by a clock the test sets, over the timetable of `test_prayer_marks`, around
30 December 2026, a Wednesday, in Dushanbe: Fajr 06:06 (06:07 on the 31st), sunrise 07:40,
Zuhr 12:31, Asr 15:23, sunset 17:15, Maghrib 17:20, Isha 18:50.
"""
# ruff: noqa: RUF001 - Russian names of the prayers.

from datetime import date, time, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from app.ai.client import AIReply, ToolCall
from app.db.models import DialogMessage, PrayerMark
from app.services.assistant import Forwarded, execute_calls
from app.services.errors import (
    ForwardedOnly,
    InvalidInput,
    JamaatOutOfBounds,
    PrayerNotStarted,
    TooOldToMark,
)
from app.services.prayer import preferences
from app.services.settings.service import UpdateSettingsData, update_settings
from app.services.tools import parse_call
from tests.phrases import load_cases
from tests.test_forwarded import FROM_HIDDEN
from tests.test_prayer_command import Now, now, own
from tests.test_prayer_marks import (
    FIVE,
    ON_TIME,
    QAZA,
    at,
    day_of,
    days,
    factory,
    mark,
    migrated,
    session_factory,
)
from tests.test_prayer_reminders import preliminary
from tests.test_prayer_settings import (
    FRIDAY,
    TODAY,
    Owner,
    call,
    owner,
    seed,
    table_day,
    times,
    uow_of,
)
from tests.test_prayer_table import Factory
from tests.test_settings import press
from tests.test_text_message import all_tasks, callback_data, calls_reply
from tests.test_voice import Transcript
from tests.test_voice import harness_for as voice_harness

__all__ = ["factory", "migrated", "now", "preliminary", "session_factory"]

TOMORROW = TODAY + days(1)


def read(prayer: str, **arguments: Any) -> ToolCall:
    return ToolCall("mark_prayer", {"prayer": prayer, **arguments})


def left(prayer: str) -> ToolCall:
    return ToolCall("time_to_prayer", {"prayer": prayer})


def jamaat(prayer: str, clock: str) -> ToolCall:
    return ToolCall("set_jamaat", {"prayer": prayer, "time": clock})


async def say(factory: Factory, text: str, *calls: ToolCall) -> Any:
    """The only answer to a phrase for which the model proposed the calls."""
    [message] = await say_all(factory, text, *calls)
    return message


async def say_all(factory: Factory, text: str, *calls: ToolCall) -> list[Any]:
    harness = Owner(factory)
    harness.ai.reply = calls_reply(*calls)
    await harness.say(text)
    assert len(harness.ai.requests) == 1
    return harness.sent()


async def answered(factory: Factory, text: str, answer: str) -> tuple[str, int]:
    """What the bot says when the model answers in words only, and how often it was asked."""
    harness = Owner(factory)
    harness.ai.reply = AIReply(ok=True, provider="groq", text=answer)
    await harness.say(text)
    [message] = harness.sent()
    return message.text, len(harness.ai.requests)


async def marks_of(factory: Factory) -> dict[tuple[date, str], str]:
    async with factory() as session:
        found = await session.scalars(select(PrayerMark))
        return {(row.day, row.prayer): row.status for row in found}


# --- a mark -----------------------------------------------------------------------------------


async def test_a_prayer_is_marked_by_a_phrase(factory: Factory, now: Now) -> None:
    await mark(factory, "fajr", at("06:40"))

    message = await say(factory, "прочитал аср", read("asr"))

    assert "✅ Аср, 2 из 5" in message.text
    assert "каза" not in message.text
    assert own("u", "asr") in callback_data(message)
    assert (await marks_of(factory))[TODAY, "asr"] == ON_TIME
    assert await all_tasks(factory) == []


async def test_yesterdays_fajr_is_made_up(factory: Factory, now: Now) -> None:
    yesterday = TODAY - days(1)

    message = await say(
        factory, "восполнил вчерашний фаджр", read("fajr", day=yesterday.isoformat())
    )

    assert await marks_of(factory) == {(yesterday, "fajr"): QAZA}
    assert "Фаджр, 1 из 5" in message.text
    assert "каза" in message.text and "29 декабря" in message.text
    # It can be corrected or taken back.
    assert callback_data(message) == [
        own("u", "fajr", yesterday),
        own("t", "fajr", yesterday),
    ]


async def test_the_buttons_of_the_answer_work(factory: Factory, now: Now) -> None:
    message = await say(factory, "прочитал аср", read("asr"))
    [undo] = callback_data(message)

    await press(Owner(factory), undo)

    assert await marks_of(factory) == {}


async def test_the_owner_may_say_it_was_on_time_or_qaza(factory: Factory, now: Now) -> None:
    now.set("20:00")
    await say(factory, "прочитал аср", read("asr"))
    assert (await marks_of(factory))[TODAY, "asr"] == QAZA

    await say(factory, "аср прочитал вовремя", read("asr", status="on_time"))
    assert (await marks_of(factory))[TODAY, "asr"] == ON_TIME

    await say(factory, "прочитал аср", read("asr"))  # repeated: nothing changes
    assert (await marks_of(factory))[TODAY, "asr"] == ON_TIME
    assert (await day_of(factory)).count == 1


async def test_several_prayers_in_one_message(factory: Factory, now: Now) -> None:
    sent = await say_all(factory, "прочитал фаджр и зухр", read("fajr"), read("zuhr"))

    assert set(await marks_of(factory)) == {(TODAY, "fajr"), (TODAY, "zuhr")}
    assert "2 из 5" in sent[-1].text


async def test_zuhr_of_a_friday_is_juma(factory: Factory, now: Now) -> None:
    now.set("14:00", FRIDAY)

    for said, prayer in (("прочитал джуму", "juma"), ("прочитал зухр", "zuhr")):
        message = await say(factory, said, read(prayer))
        assert "Джума, 1 из 5" in message.text and "Зухр" not in message.text

    assert await marks_of(factory) == {(FRIDAY, "zuhr"): ON_TIME}


async def test_after_midnight_isha_is_of_the_past_day(factory: Factory, now: Now) -> None:
    now.set("00:30", TOMORROW)

    await say(factory, "прочитал ишу", read("isha"))

    assert await marks_of(factory) == {(TODAY, "isha"): ON_TIME}


async def test_the_day_is_of_the_place_not_of_the_owner(factory: Factory, now: Now) -> None:
    zone = UpdateSettingsData(timezone="America/New_York")
    await call(factory, update_settings, zone, at=at("10:00"))
    now.set("06:30", TOMORROW)  # 20:30 of the 30th for the owner

    await say(factory, "прочитал фаджр", read("fajr"))

    assert await marks_of(factory) == {(TOMORROW, "fajr"): ON_TIME}


async def test_before_the_start_the_mark_is_refused(factory: Factory, now: Now) -> None:
    now.set("08:00")

    message = await say(factory, "прочитал ишу", read("isha"))

    assert "ремя ещё не наступило" in message.text
    assert "вчера" in message.text  # how to name the prayer of last night
    assert await marks_of(factory) == {}


async def test_older_than_seven_days_is_refused(factory: Factory, now: Now) -> None:
    day = (TODAY - days(8)).isoformat()

    message = await say(factory, "восполнил фаджр", read("fajr", day=day))

    assert "7 дней" in message.text
    assert await marks_of(factory) == {}


@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        ({"prayer": "witr"}, InvalidInput),
        ({"prayer": "аср"}, InvalidInput),
        ({"prayer": ""}, InvalidInput),
        ({}, InvalidInput),
        ({"prayer": "juma"}, InvalidInput),  # a Wednesday
        ({"prayer": "asr", "day": "вчера"}, InvalidInput),
        ({"prayer": "asr", "day": "2026-02-30"}, InvalidInput),
        ({"prayer": "asr", "day": "2026-12-30T15:30"}, InvalidInput),
        ({"prayer": "asr", "day": "2026-12-31"}, PrayerNotStarted),
        ({"prayer": "asr", "day": "9999-12-31"}, PrayerNotStarted),
        ({"prayer": "asr", "day": "0001-01-01"}, TooOldToMark),
        ({"prayer": "asr", "status": "late"}, InvalidInput),
        ({"prayer": "asr", "count": 5}, InvalidInput),
    ],
)
async def test_wrong_arguments_of_a_mark_are_refused(
    factory: Factory, arguments: dict[str, Any], error: type[Exception]
) -> None:
    async with uow_of(factory, await owner(factory), at("16:00")) as uow:
        [outcome] = await execute_calls(uow, [ToolCall("mark_prayer", arguments)])
        await uow.commit()

    assert isinstance(outcome.error, error)
    assert await marks_of(factory) == {}


async def test_empty_arguments_of_a_mark_are_not_given(factory: Factory, now: Now) -> None:
    await say(factory, "прочитал аср", read("asr", day="", status=None))

    assert await marks_of(factory) == {(TODAY, "asr"): ON_TIME}


async def test_a_refused_mark_does_not_stop_a_task(factory: Factory, now: Now) -> None:
    bread = ToolCall("create_task", {"title": "Купить хлеб"})

    await say_all(factory, "прочитал витр и купить хлеб", read("witr"), bread)

    assert [task.title for task in await all_tasks(factory)] == ["Купить хлеб"]
    assert await marks_of(factory) == {}


async def test_to_remind_to_read_a_book_is_a_task(factory: Factory, now: Now) -> None:
    book = ToolCall("create_task", {"title": "Прочитать книгу"})

    await say_all(factory, "напомни прочитать книгу", book)

    assert [task.title for task in await all_tasks(factory)] == ["Прочитать книгу"]
    assert await marks_of(factory) == {}


async def test_a_mark_by_voice(factory: Factory, now: Now) -> None:
    harness = voice_harness(factory, read("asr"), heard=Transcript(ok=True, text="Прочитал аср"))

    await harness.voice()

    assert await marks_of(factory) == {(TODAY, "asr"): ON_TIME}
    assert "Аср, 1 из 5" in harness.sent()[-1].text


async def test_the_mark_is_remembered_in_the_dialog(factory: Factory, now: Now) -> None:
    await say(factory, "прочитал аср", read("asr"))

    async with factory() as session:
        [result] = await session.scalars(
            select(DialogMessage.content).where(DialogMessage.role == "tool")
        )
    assert "mark_prayer" in result and "asr" in result and "2026-12-30" in result


# --- a forwarded text -------------------------------------------------------------------------


async def test_a_forwarded_text_marks_and_changes_nothing(factory: Factory) -> None:
    before = await times(factory)
    async with uow_of(factory, await owner(factory), at("16:00")) as uow:
        outcomes = await execute_calls(
            uow,
            [read("asr"), jamaat("asr", "15:50"), left("maghrib")],
            forwarded=Forwarded(source_ref=None),
        )
        await uow.commit()

    assert all(isinstance(outcome.error, ForwardedOnly) for outcome in outcomes)
    assert await marks_of(factory) == {}
    assert await times(factory) == before


@pytest.mark.parametrize("voice", [False, True])
async def test_a_forwarded_message_marks_nothing(factory: Factory, now: Now, voice: bool) -> None:
    if voice:
        heard = Transcript(ok=True, text="Прочитал аср")
        harness: Any = voice_harness(factory, read("asr"), heard=heard)
        await harness.voice(origin=FROM_HIDDEN)
    else:
        harness = Owner(factory)
        harness.ai.reply = calls_reply(read("asr"))
        await harness.send(text="прочитал аср", forward_origin=FROM_HIDDEN)

    [(_, tools)] = harness.ai.requests
    assert [tool["function"]["name"] for tool in tools] == ["create_task"]
    assert await marks_of(factory) == {}


# --- the jamaat -------------------------------------------------------------------------------


async def test_the_jamaat_is_changed_by_a_phrase(session_factory: Factory, now: Now) -> None:
    async with uow_of(session_factory, await owner(session_factory)) as uow:
        await uow.prayer_table.replace(
            [table_day(TODAY + days(n), time(5, 6 + n)) for n in range(4)]
        )
        await uow.commit()
    await call(session_factory, preferences.set_enabled, True, at=at("10:00"))

    message = await say(session_factory, "джамаат Фаджра теперь в 5:30", jamaat("fajr", "05:30"))

    assert "Фаджр" in message.text and "Джамаат: 05:30" in message.text
    assert (await times(session_factory))["fajr"] == "05:30"
    # It is an offset: it moves with the table.
    assert (await times(session_factory, TOMORROW))["fajr"] == "05:31"
    assert await all_tasks(session_factory) == []


async def test_the_jamaat_of_zuhr_and_of_juma_are_separate(factory: Factory, now: Now) -> None:
    await say(factory, "джамаат джумы в 13:30", jamaat("juma", "13:30"))

    found = await times(factory)
    assert (found["zuhr"], found["juma"]) == ("13:00", "13:30")


async def test_a_jamaat_outside_the_prayer_is_refused_and_explained(
    factory: Factory, now: Now
) -> None:
    before = await times(factory)

    message = await say(factory, "джамаат Фаджра теперь в 5:30", jamaat("fajr", "05:30"))

    assert "вне границ намаза" in message.text
    assert await times(factory) == before


async def test_a_jamaat_cannot_be_checked_without_times(session_factory: Factory, now: Now) -> None:
    await call(session_factory, preferences.set_enabled, True)

    message = await say(session_factory, "джамаат асра в 15:50", jamaat("asr", "15:50"))

    assert "ет времени намазов" in message.text


async def test_the_jamaat_is_named_on_the_clocks_of_the_owner(factory: Factory, now: Now) -> None:
    zone = UpdateSettingsData(timezone="America/New_York")
    await call(factory, update_settings, zone, at=at("10:00"))

    message = await say(factory, "джамаат фаджра в 20:40", jamaat("fajr", "20:40"))

    assert "Джамаат: 20:40" in message.text and "America/New_York" in message.text
    assert (await times(factory))["fajr"] == "06:40"


async def test_the_jamaat_may_be_set_while_the_prayers_are_off(factory: Factory, now: Now) -> None:
    await call(factory, preferences.set_enabled, False)

    message = await say(factory, "джамаат асра в 15:50", jamaat("asr", "15:50"))

    assert "выключен" in message.text  # no reminder will come
    assert (await times(factory))["asr"] == "15:50"


@pytest.mark.parametrize(
    "arguments",
    [
        {"prayer": "witr", "time": "15:50"},
        {"prayer": "asr", "time": "25:00"},
        {"prayer": "asr", "time": "после работы"},
        {"prayer": "asr"},
        {"time": "15:50"},
    ],
)
def test_wrong_arguments_of_a_jamaat_are_refused(arguments: dict[str, Any]) -> None:
    with pytest.raises(InvalidInput):
        parse_call("set_jamaat", arguments)


async def test_the_service_checks_the_bounds_of_a_jamaat(factory: Factory) -> None:
    async with uow_of(factory, await owner(factory), at("10:00")) as uow:
        [outcome] = await execute_calls(uow, [jamaat("asr", "18:00")])

    assert isinstance(outcome.error, JamaatOutOfBounds)


# --- how long until a prayer ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("clock", "words"),
    [
        ("13:48", "До Асра 95 минут (1 ч 35 мин), начало в 15:23"),
        ("14:23", "До Асра 60 минут (1 ч), начало в 15:23"),
        ("13:23", "До Асра 120 минут (2 ч), начало в 15:23"),
        ("14:24", "До Асра 59 минут, начало в 15:23"),
        ("14:41", "До Асра 42 минуты, начало в 15:23"),
        ("15:02", "До Асра 21 минута, начало в 15:23"),
        ("15:12", "До Асра 11 минут, начало в 15:23"),
        ("15:22", "До Асра 1 минута, начало в 15:23"),
    ],
)
async def test_minutes_and_from_an_hour_on_hours_too(
    factory: Factory, now: Now, clock: str, words: str
) -> None:
    now.set(clock)

    text = (await say(factory, "сколько осталось до асра", left("asr"))).text

    assert words in text
    assert "уже" not in text and "редварительн" not in text and "поясу" not in text


async def test_a_minute_begun_is_counted_whole(factory: Factory, now: Now) -> None:
    now.moment = at("15:22") + timedelta(seconds=40)

    assert "1 минута," in (await say(factory, "сколько до асра", left("asr"))).text


async def test_a_prayer_that_has_begun(factory: Factory, now: Now) -> None:
    for clock, minutes in (("15:23", "1440 минут (24 ч)"), ("16:00", "1403 минуты (23 ч 23 мин)")):
        now.set(clock)
        text = (await say(factory, "сколько осталось до асра", left("asr"))).text
        assert "Аср уже начался в 15:23" in text
        assert f"До следующего Асра {minutes}, начало завтра в 15:23" in text


async def test_feminine_names(factory: Factory, now: Now) -> None:
    now.set("20:00")

    text = (await say(factory, "сколько до иши", left("isha"))).text

    assert "Иша уже началась в 18:50" in text
    assert "До следующей Иши 1370 минут (22 ч 50 мин)" in text


async def test_the_next_prayer_is_after_midnight(factory: Factory, now: Now) -> None:
    now.set("23:00")
    text = (await say(factory, "сколько до фаджра", left("fajr"))).text
    assert "427 минут (7 ч 7 мин), начало завтра в 06:07" in text

    now.set("00:30", TOMORROW)
    text = (await say(factory, "сколько до фаджра", left("fajr"))).text
    assert "До Фаджра 337 минут (5 ч 37 мин), начало в 06:07" in text
    assert "уже" not in text


async def test_isha_goes_on_after_midnight(factory: Factory, now: Now) -> None:
    now.set("00:30", TOMORROW)

    text = (await say(factory, "сколько до иши", left("isha"))).text

    assert "Иша уже началась вчера в 18:50" in text
    assert "До следующей Иши 1100 минут (18 ч 20 мин), начало в 18:50" in text


async def test_zuhr_of_a_friday_is_named_juma(factory: Factory, now: Now) -> None:
    now.set("12:01", FRIDAY)
    for prayer in ("zuhr", "juma"):
        text = (await say(factory, "сколько до джумы", left(prayer))).text
        assert "До Джумы 30 минут, начало в 12:31" in text
        assert "Зухр" not in text

    now.set("14:00", FRIDAY)
    text = (await say(factory, "сколько до зухра", left("zuhr"))).text
    assert "Джума уже началась в 12:31" in text
    assert "До Зухра 1351 минута (22 ч 31 мин), начало завтра в 12:31" in text

    now.set("14:00", FRIDAY - days(1))
    text = (await say(factory, "сколько до зухра", left("zuhr"))).text
    assert "Зухр уже начался в 12:31" in text
    assert "До Джумы 1351 минута" in text


async def test_juma_is_waited_for_till_friday(factory: Factory, now: Now) -> None:
    now.set("12:31")

    text = (await say(factory, "сколько до джумы", left("juma"))).text

    assert "До Джумы 2880 минут (48 ч), начало 1 января в 12:31" in text
    assert "уже" not in text


async def test_preliminary_times_are_named_so(preliminary: Factory, now: Now) -> None:
    now.set("14:41", date(2027, 1, 6))

    text = (await say(preliminary, "сколько до асра", left("asr"))).text

    assert "42 минуты" in text and "редварительн" in text


async def test_the_times_are_of_the_owners_zone(factory: Factory, now: Now) -> None:
    zone = UpdateSettingsData(timezone="America/New_York")
    await call(factory, update_settings, zone, at=at("10:00"))

    text = (await say(factory, "сколько до магриба", left("maghrib"))).text

    assert "До Магриба 80 минут (1 ч 20 мин), начало в 07:20" in text
    assert "America/New_York" in text


async def test_the_times_are_of_the_place(factory: Factory, now: Now) -> None:
    await call(factory, preferences.set_city, "istanbul", at=at("10:00"))
    start, _ = await call(factory, preferences.prayer_bounds, TODAY, "maghrib")
    now.moment = start - timedelta(minutes=10)

    text = (await say(factory, "сколько до магриба", left("maghrib"))).text

    assert "До Магриба 10 минут" in text


async def test_the_correction_counts_and_the_jamaat_does_not(factory: Factory, now: Now) -> None:
    await call(factory, preferences.set_correction, "asr", 10, at=at("10:00"))
    await call(factory, preferences.set_jamaat, "asr", time(16, 0), at=at("10:00"))
    now.set("15:23")

    text = (await say(factory, "сколько до асра", left("asr"))).text

    assert "До Асра 10 минут, начало в 15:33" in text


async def test_no_times_for_the_place(session_factory: Factory, now: Now) -> None:
    await call(session_factory, preferences.set_enabled, True)

    text = (await say(session_factory, "сколько до асра", left("asr"))).text

    assert "нет времени намазов" in text and "Душанбе" in text
    assert "минут" not in text


async def test_no_times_for_the_next_day(session_factory: Factory, now: Now) -> None:
    await seed(session_factory, TODAY - days(2), days=3)
    await call(session_factory, preferences.set_enabled, True)

    text = (await say(session_factory, "сколько до асра", left("asr"))).text

    assert "Аср уже начался в 15:23" in text and "нет времени намазов" in text
    assert "минут" not in text


@pytest.mark.parametrize("proposed", [left("asr"), read("asr")])
async def test_switched_off_the_bot_offers_to_switch_on(
    factory: Factory, now: Now, proposed: ToolCall
) -> None:
    await call(factory, preferences.set_enabled, False)

    message = await say(factory, "сколько до асра", proposed)

    assert "выключен" in message.text
    assert callback_data(message) == ["nmz:on:1"]
    assert await marks_of(factory) == {}


async def test_the_question_changes_nothing(factory: Factory, now: Now) -> None:
    message = await say(factory, "сколько до асра", left("asr"))

    assert callback_data(message) == []
    assert await marks_of(factory) == {}
    assert await all_tasks(factory) == []


@pytest.mark.parametrize("prayer", ["witr", "", "намаз", None])
def test_an_unknown_prayer_is_refused(prayer: str | None) -> None:
    with pytest.raises(InvalidInput):
        parse_call("time_to_prayer", {"prayer": prayer})


async def test_the_question_by_voice(factory: Factory, now: Now) -> None:
    now.set("14:41")
    heard = Transcript(ok=True, text="Сколько осталось до асра")
    harness = voice_harness(factory, left("asr"), heard=heard)

    await harness.voice()

    assert "42 минуты" in harness.sent()[-1].text


# --- the model --------------------------------------------------------------------------------


async def test_minutes_made_up_by_the_model_are_not_shown(factory: Factory, now: Now) -> None:
    text, asked = await answered(
        factory, "сколько осталось до асра", "До Асра осталось 17 минут, не опоздайте."
    )

    assert asked == 2
    assert "17" not in text and "/namaz" in text


async def test_praise_instead_of_a_mark_is_not_shown(factory: Factory, now: Now) -> None:
    text, asked = await answered(factory, "прочитал аср", "Отлично, так держать!")

    assert asked == 2
    assert "Отлично" not in text and "/namaz" in text


@pytest.mark.parametrize(
    ("said", "answer"),
    [
        ("прочитал намаз", "Какой намаз вы прочитали?"),
        ("что такое намаз", "Намаз — это молитва в исламе."),
    ],
)
async def test_a_useful_answer_in_words_is_shown(
    factory: Factory, now: Now, said: str, answer: str
) -> None:
    assert (await answered(factory, said, answer))[0] == answer


async def test_the_model_is_told_the_day_of_the_prayers(factory: Factory, now: Now) -> None:
    """At night «вчерашний» is counted from the day that is going on, not from the calendar."""

    async def prompt() -> str:
        harness = Owner(factory)
        await harness.say("восполнил вчерашний фаджр")
        content: str = harness.ai.requests[0][0][0]["content"]
        return content

    now.set("00:30", TOMORROW)
    text = await prompt()
    assert all(name in text for name in ("mark_prayer", "set_jamaat", "time_to_prayer"))
    [line] = [line for line in text.splitlines() if line.startswith("День намазов:")]
    assert "2026-12-30" in line and "среда" in line

    await call(factory, preferences.set_enabled, False)
    assert "День намазов:" not in await prompt()


def test_the_phrases_are_in_the_set() -> None:
    cases = {phrase.text: phrase.expect for phrase in load_cases()}

    for text, tool in (
        ("прочитал аср", "mark_prayer"),
        ("восполнил вчерашний фаджр", "mark_prayer"),
        ("джамаат Фаджра теперь в 5:30", "set_jamaat"),
        ("сколько осталось до асра", "time_to_prayer"),
        ("через сколько магриб", "time_to_prayer"),
        ("напомни прочитать книгу", "create_task"),
    ):
        assert [expected.tool for expected in cases[text]] == [tool], text


def test_every_prayer_can_be_named() -> None:
    for prayer in (*FIVE, "juma"):
        parse_call("mark_prayer", {"prayer": prayer})
        parse_call("time_to_prayer", {"prayer": prayer})
        parse_call("set_jamaat", {"prayer": prayer, "time": "05:30"})
