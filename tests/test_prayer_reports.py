"""F-68: the prayers in the morning briefing and in the weekly and monthly reports.

In the morning the owner is told the count of yesterday; a prayer not marked can be marked from
there. The reports of the week and the month have the count of their days, the weekly one the
streak too. Nothing of it goes to Notion or to the model.

The bot runs by a clock the test sets, over the timetable of `test_prayer_marks`, around
30 December 2026, a Wednesday, in Dushanbe: Fajr 06:06, Isha 18:50. The prayers were switched
on on 10 December, so the days are counted from the 11th.
"""
# ruff: noqa: RUF001 - Russian names of the prayers.

import json
from datetime import date, datetime
from typing import Any

import pytest
from aiogram.methods import AnswerCallbackQuery
from aiogram.types import InlineKeyboardMarkup

from app.scheduler.jobs import (
    send_monthly_report,
    send_morning_briefing,
    send_prayer_reminders,
    send_weekly_report,
)
from app.services.clock import FixedClock
from app.services.prayer import marks, preferences
from app.services.settings.service import UpdateSettingsData, update_settings
from tests.test_clean_chat import Chat
from tests.test_clean_chat_review import prayer_chat
from tests.test_notion_reports import make_world
from tests.test_prayer_command import Now, now
from tests.test_prayer_marks import (
    FIVE,
    ON_TIME,
    QAZA,
    SWITCHED_ON,
    at,
    day_of,
    days,
    factory,
    full_day,
    mark,
    migrated,
    session_factory,
    unmark,
)
from tests.test_prayer_settings import DUSHANBE, FRIDAY, TODAY, Owner, call, owner, seed, uow_of
from tests.test_prayer_table import Factory
from tests.test_search_tasks import add
from tests.test_settings import press as press_data
from tests.test_settings import requests
from tests.test_text_message import STRANGER_ID, callback_data
from tests.test_weekly_report import CONCLUSION, answer, silent

__all__ = ["factory", "migrated", "now", "session_factory"]

YESTERDAY = TODAY - days(1)
SUNDAY = date(2027, 1, 3)
FIRST_OF_JANUARY = FRIDAY


async def morning(factory: Factory, moment: datetime | None = None) -> Any:
    harness = Owner(factory)
    clock = FixedClock(moment or at("08:00"))
    assert await send_morning_briefing(harness.bot, factory, await owner(factory), clock=clock)
    [message] = harness.sent()
    return message


async def report(factory: Factory, job: Any, moment: datetime, ai: Any = None) -> str:
    """The text of a report whose job is planned for the moment."""
    harness = Owner(factory)
    clock = FixedClock(moment)
    user_id = await owner(factory)
    planned = moment.astimezone(DUSHANBE)
    await job(harness.bot, factory, user_id, ai=ai or silent(), clock=clock, planned=planned)
    [message] = harness.sent()
    assert message.reply_markup is None
    return str(message.text)


async def weekly(factory: Factory, moment: datetime | None = None) -> str:
    return await report(factory, send_weekly_report, moment or at("19:00", SUNDAY))


async def monthly(factory: Factory, moment: datetime | None = None) -> str:
    return await report(factory, send_monthly_report, moment or at("09:00", FIRST_OF_JANUARY))


def rows(markup: Any) -> list[list[tuple[str, str]]]:
    assert isinstance(markup, InlineKeyboardMarkup)
    return [[(b.text, b.callback_data or "") for b in row] for row in markup.inline_keyboard]


def labels(markup: Any) -> list[list[str]]:
    return [[text for text, _ in row] for row in rows(markup)]


def choice(prayer: str, day: date = YESTERDAY) -> list[str]:
    return [f"yday:{action}:{day.isoformat()}:{prayer}" for action in ("o", "q")]


# --- the morning: what is said ----------------------------------------------------------------


async def test_yesterday_with_a_prayer_not_marked(factory: Factory) -> None:
    await full_day(factory, YESTERDAY, but=("isha",))

    message = await morning(factory)

    assert "Вчера 4 из 5, нет Иши" in message.text
    assert "задач нет" in message.text
    assert labels(message.reply_markup) == [["Прочитал вовремя", "Восполнил"]]
    assert callback_data(message) == choice("isha")


async def test_a_full_day_has_no_buttons(factory: Factory) -> None:
    await full_day(factory, YESTERDAY)

    message = await morning(factory)

    assert "Вчера 5 из 5" in message.text and "нет " not in message.text.split("Вчера")[1]
    assert message.reply_markup is None


async def test_every_prayer_not_marked_is_named_and_has_its_buttons(factory: Factory) -> None:
    await full_day(factory, YESTERDAY, but=("fajr", "asr", "isha"))

    message = await morning(factory)

    assert "Вчера 2 из 5, нет Фаджра, Асра и Иши" in message.text
    assert labels(message.reply_markup) == [
        [f"{name}: вовремя", f"{name}: восполнил"] for name in ("Фаджр", "Аср", "Иша")
    ]
    assert callback_data(message) == [*choice("fajr"), *choice("asr"), *choice("isha")]


async def test_a_day_with_no_marks(factory: Factory) -> None:
    message = await morning(factory)

    assert "Вчера 0 из 5, нет Фаджра, Зухра, Асра, Магриба и Иши" in message.text
    assert len(rows(message.reply_markup)) == 5


async def test_qaza_is_in_the_count(factory: Factory) -> None:
    await full_day(factory, YESTERDAY, but=("isha",))
    await mark(factory, "isha", at("07:00"), YESTERDAY, QAZA)

    assert "Вчера 5 из 5" in (await morning(factory)).text


async def test_on_a_friday_zuhr_is_juma(factory: Factory) -> None:
    await full_day(factory, FRIDAY, but=("zuhr",))

    message = await morning(factory, at("08:00", FRIDAY + days(1)))

    assert "нет Джумы" in message.text and "Зухр" not in message.text
    assert callback_data(message) == choice("zuhr", FRIDAY)


async def test_the_plan_comes_first_and_keeps_its_buttons(factory: Factory) -> None:
    task_id = await add(factory, "Отчёт", due="2026-12-30")
    await full_day(factory, YESTERDAY, but=("isha",))

    message = await morning(factory)

    assert message.text.index("1. <b>Отчёт") < message.text.index("Вчера 4 из 5")
    assert callback_data(message) == [
        f"done:{task_id}",
        f"move:{task_id}:tomorrow",
        *choice("isha"),
    ]


# --- the morning: which day -------------------------------------------------------------------


async def test_before_fajr_yesterday_is_the_day_still_going_on(factory: Factory, now: Now) -> None:
    """At 05:00 Isha of the day before may still be read in time."""
    await full_day(factory, YESTERDAY, but=("isha",))
    message = await morning(factory, at("05:00"))
    assert "Вчера 4 из 5, нет Иши" in message.text

    now.set("05:01")
    await press(factory, choice("isha")[0], message)

    assert (await day_of(factory, YESTERDAY)).marks["isha"] == ON_TIME


async def test_no_day_is_lost_when_fajr_passes_the_time_of_the_briefing(factory: Factory) -> None:
    """Fajr is at 06:06 on one day and at 06:07 on the next one."""
    found = [
        callback_data(await morning(factory, at("06:06", TODAY + days(n))))[0] for n in range(3)
    ]

    assert found == [choice("fajr", YESTERDAY + days(n))[0] for n in range(3)]


async def test_the_day_is_of_the_place_and_is_named_if_it_is_not_yesterday(
    factory: Factory,
) -> None:
    """At 01:00 of the 31st in Dushanbe it is still the 30th in Istanbul."""
    await call(factory, preferences.set_city, "istanbul", at=at("10:00"))

    message = await morning(factory, at("01:00", TODAY + days(1)))

    assert "29 декабря 0 из 5" in message.text and "Вчера" not in message.text
    assert callback_data(message)[0] == choice("fajr", YESTERDAY)[0]


async def test_the_owners_zone_does_not_move_the_day(factory: Factory) -> None:
    """08:00 in Moscow is 10:00 in Dushanbe: the same date at both."""
    zone = UpdateSettingsData(timezone="Europe/Moscow")
    await call(factory, update_settings, zone, at=at("10:00"))
    await full_day(factory, YESTERDAY, but=("isha",))

    assert "Вчера 4 из 5, нет Иши" in (await morning(factory, at("10:00"))).text


async def test_a_paused_day_is_not_told_about(factory: Factory) -> None:
    await call(factory, preferences.pause_prayers, 1, at=at("10:00", YESTERDAY))

    message = await morning(factory)

    assert "из 5" not in message.text and message.reply_markup is None
    assert "Вчера 0 из 5" in (await morning(factory, at("08:00", TODAY + days(1)))).text


async def test_a_day_before_the_count_is_not_told_about(factory: Factory) -> None:
    first = SWITCHED_ON + days(1)

    before = await morning(factory, at("08:00", first))

    assert "из 5" not in before.text and before.reply_markup is None
    assert "Вчера 0 из 5" in (await morning(factory, at("08:00", first + days(1)))).text


async def test_switched_off_the_briefing_is_as_it_was(factory: Factory) -> None:
    await full_day(factory, YESTERDAY, but=("isha",))
    await call(factory, preferences.set_enabled, False, at=at("07:00"))

    free = await morning(factory)
    assert free.text == "☀️ Доброе утро! На сегодня задач нет." and free.reply_markup is None

    await add(factory, "Отчёт", due="2026-12-30")
    busy = await morning(factory)
    assert busy.text.endswith("1. <b>Отчёт</b>") and len(rows(busy.reply_markup)) == 1


async def test_marks_of_another_user_are_not_counted(factory: Factory) -> None:
    await full_day(factory, YESTERDAY, but=("isha",))
    async with uow_of(factory, await owner(factory, STRANGER_ID), at("10:00", SWITCHED_ON)) as uow:
        await preferences.set_enabled(uow, True)
        await uow.commit()
    async with uow_of(factory, await owner(factory, STRANGER_ID), at("23:00", YESTERDAY)) as uow:
        await marks.mark_prayer(uow, "isha", YESTERDAY)
        await uow.commit()

    assert "Вчера 4 из 5, нет Иши" in (await morning(factory)).text


# --- the buttons of the morning ---------------------------------------------------------------


async def press(factory: Factory, data: str, message: Any) -> tuple[Any, Any]:
    """The answer to a press under the message and the buttons after it."""
    chat = prayer_chat(factory)
    message_id = chat.telegram.put(message.text, message.reply_markup)
    await chat.press(data)
    [said] = [r for r in chat.telegram.requests if isinstance(r, AnswerCallbackQuery)]
    return said, chat.telegram.chat[message_id][1]


async def briefing(factory: Factory, moment: datetime | None = None) -> Chat:
    """The chat with a briefing in it."""
    chat = prayer_chat(factory)
    clock = FixedClock(moment or at("08:00"))
    await send_morning_briefing(chat.bot, factory, await owner(factory), clock=clock)
    return chat


def shown(chat: Chat) -> tuple[str, Any]:
    """The briefing as it is in the chat now."""
    [found] = [
        each
        for each in chat.telegram.chat.values()
        if "из 5" in each[0] and isinstance(each[1], InlineKeyboardMarkup)
    ]
    return found


@pytest.mark.parametrize(("action", "status"), [("o", ON_TIME), ("q", QAZA)])
async def test_a_press_marks_as_it_says(
    factory: Factory, now: Now, action: str, status: Any
) -> None:
    now.set("08:30")
    await full_day(factory, YESTERDAY, but=("isha",))
    chat = await briefing(factory)

    await chat.press(f"yday:{action}:")

    assert (await day_of(factory, YESTERDAY)).marks["isha"] == status
    assert labels(shown(chat)[1]) == [["✅ Иша, 5 из 5", "Отменить"]]
    [said] = [r for r in chat.telegram.requests if isinstance(r, AnswerCallbackQuery)]
    assert "✅ Иша, 5 из 5" in said.text and ("каза" in said.text) == (status == QAZA)


async def test_a_mark_can_be_taken_back(factory: Factory, now: Now) -> None:
    now.set("08:30")
    await full_day(factory, YESTERDAY, but=("isha",))
    chat = await briefing(factory)
    before = shown(chat)

    await chat.press("yday:q:")
    await chat.press("yday:u:")

    assert (await day_of(factory, YESTERDAY)).marks["isha"] is None
    assert rows(shown(chat)[1]) == rows(before[1])


async def test_other_rows_stay_and_the_count_is_the_latest(factory: Factory, now: Now) -> None:
    now.set("08:30")
    task_id = await add(factory, "Отчёт", due="2026-12-30")
    await full_day(factory, YESTERDAY, but=("asr", "isha"))
    chat = await briefing(factory)

    await chat.press(choice("asr")[0])
    assert labels(shown(chat)[1])[1:] == [
        ["✅ Аср, 4 из 5", "Отменить"],
        ["Иша: вовремя", "Иша: восполнил"],
    ]
    await chat.press(choice("isha")[1])

    assert labels(shown(chat)[1])[1:] == [
        ["✅ Аср, 5 из 5", "Отменить"],
        ["✅ Иша, 5 из 5", "Отменить"],
    ]
    assert rows(shown(chat)[1])[0][0][1] == f"done:{task_id}"
    assert "1. <b>Отчёт" in shown(chat)[0]


async def test_a_press_on_a_task_keeps_the_buttons_of_the_prayers(
    factory: Factory, now: Now
) -> None:
    now.set("08:30")
    await add(factory, "Отчёт", due="2026-12-30")
    await full_day(factory, YESTERDAY, but=("isha",))
    chat = await briefing(factory)

    await chat.press("done:")

    assert labels(shown(chat)[1]) == [["1. Отменить"], ["Прочитал вовремя", "Восполнил"]]


async def test_a_second_press_changes_nothing(factory: Factory, now: Now) -> None:
    now.set("08:30")
    await full_day(factory, YESTERDAY, but=("isha",))
    message = await morning(factory)

    for _ in range(2):  # Telegram gives the message as it was when it was pressed
        said, markup = await press(factory, choice("isha")[0], message)
        assert "5 из 5" in said.text
        assert labels(markup) == [["✅ Иша, 5 из 5", "Отменить"]]

    assert (await day_of(factory, YESTERDAY)).count == 5


async def test_an_old_button_does_not_change_a_mark_made_elsewhere(
    factory: Factory, now: Now
) -> None:
    """Marked by a phrase as on time since: «Восполнил» only shows it."""
    now.set("08:30")
    await full_day(factory, YESTERDAY, but=("isha",))
    message = await morning(factory)
    await mark(factory, "isha", at("08:10"), YESTERDAY, ON_TIME)

    said, markup = await press(factory, choice("isha")[1], message)

    assert (await day_of(factory, YESTERDAY)).marks["isha"] == ON_TIME
    assert "каза" not in said.text
    assert labels(markup) == [["✅ Иша, 5 из 5", "Отменить"]]


async def test_a_mark_taken_back_elsewhere_can_be_made_again(factory: Factory, now: Now) -> None:
    now.set("08:30")
    await full_day(factory, YESTERDAY, but=("isha",))
    chat = await briefing(factory)
    await chat.press("yday:o:")
    await unmark(factory, "isha", at("08:40"), YESTERDAY)

    await chat.press("yday:s:")  # «✅ Иша, 5 из 5»

    assert labels(shown(chat)[1]) == [["Прочитал вовремя", "Восполнил"]]


async def test_an_old_briefing_marks_its_own_day_for_seven_days(factory: Factory, now: Now) -> None:
    await full_day(factory, YESTERDAY, but=("isha",))
    message = await morning(factory)

    now.set("08:30", YESTERDAY + days(8))
    said, markup = await press(factory, choice("isha")[1], message)
    assert said.show_alert and "7 дней" in said.text
    assert rows(markup) == rows(message.reply_markup)

    now.set("08:30", YESTERDAY + days(7))
    await press(factory, choice("isha")[1], message)
    when = at("09:00", YESTERDAY + days(7))
    assert (await day_of(factory, YESTERDAY, when)).marks["isha"] == QAZA
    assert (await day_of(factory, YESTERDAY + days(6), when)).count == 0


async def test_a_press_with_the_prayers_switched_off_is_refused(factory: Factory, now: Now) -> None:
    now.set("08:30")
    message = await morning(factory)
    await call(factory, preferences.set_enabled, False, at=at("08:10"))

    said, _ = await press(factory, choice("isha")[0], message)

    assert said.show_alert and "выключен" in said.text
    assert (await day_of(factory, YESTERDAY)).count == 0


@pytest.mark.parametrize(
    "data",
    [
        "yday:",
        "yday:o",
        "yday:o:2026-12-29",
        "yday:o:2026-13-29:isha",
        "yday:o:2026-12-29:juma",
        "yday:x:2026-12-29:isha",
        "yday:o:2026-12-29:isha:1",
    ],
)
async def test_broken_data_marks_nothing(factory: Factory, now: Now, data: str) -> None:
    now.set("08:30")
    harness = Owner(factory)

    await press_data(harness, data)

    assert len(requests(harness, AnswerCallbackQuery)) == 1
    assert (await day_of(factory, YESTERDAY)).count == 0


async def test_in_the_clean_chat_the_briefing_goes_with_the_next_message(
    factory: Factory, now: Now
) -> None:
    """The owner's decision of F-38e: a briefing waits for no press, a reminder does."""
    now.set("08:30")
    await full_day(factory, YESTERDAY, but=("isha",))
    chat = prayer_chat(factory)
    await chat.write("/projects")
    reminders = FixedClock(at("06:30"))
    await send_prayer_reminders(chat.bot, factory, clock=reminders)
    clock = FixedClock(at("08:00"))
    await send_morning_briefing(chat.bot, factory, await owner(factory), clock=clock)

    await chat.press("yday:o:")
    assert "Вчера" in "".join(chat.seen())
    assert len(chat.menus()) == 1
    await chat.write("/projects")

    assert "Вчера" not in "".join(chat.seen())
    assert any("Фаджр" in text for text in chat.seen())


# --- the week ---------------------------------------------------------------------------------


async def week_of_marks(factory: Factory) -> None:
    """27 December to 2 January: 28 on time, 3 qaza, 4 missed; the last two days are full."""
    for number in range(7):
        day = SUNDAY - days(7 - number)
        missed = {0: ("isha",), 2: ("asr", "isha"), 4: ("fajr",)}.get(number, ())
        await full_day_as(factory, day, missed, qaza=("zuhr",) if number in (1, 3, 5) else ())


async def full_day_as(
    factory: Factory, day: date, missed: tuple[str, ...], qaza: tuple[str, ...] = ()
) -> None:
    for prayer in FIVE:
        if prayer not in missed:
            status = QAZA if prayer in qaza else ON_TIME
            await mark(factory, prayer, at("23:00", day), day, status)


async def test_the_week_has_the_count_and_the_streak(factory: Factory) -> None:
    await week_of_marks(factory)

    text = await weekly(factory)

    assert "31 из 35, вовремя 28, каза 3" in text
    assert "Серия: 2 дня" in text
    assert "За неделю ничего не сделано" in text  # of the tasks


async def test_the_day_of_the_report_is_left_to_the_next_week(factory: Factory) -> None:
    """At 19:00 the day is not over: with it a full week could not be told."""
    for number in range(9):
        await full_day(factory, SUNDAY - days(number))

    assert "35 из 35" in await weekly(factory)
    assert "5 из 35" in await weekly(factory, at("19:00", SUNDAY + days(7)))


async def test_a_late_report_is_about_the_days_it_was_planned_for(factory: Factory) -> None:
    await week_of_marks(factory)
    harness = Owner(factory)
    user_id = await owner(factory)
    planned = at("23:50", SUNDAY).astimezone(DUSHANBE)
    clock = FixedClock(at("00:20", SUNDAY + days(1)))

    await send_weekly_report(
        harness.bot, factory, user_id, ai=silent(), clock=clock, planned=planned
    )

    [message] = harness.sent()
    assert "31 из 35" in message.text


async def test_the_week_is_told_together_with_the_tasks(factory: Factory) -> None:
    await add(factory, "Долг", due="2026-12-20")
    await week_of_marks(factory)

    text = await weekly(factory)

    assert "Просрочено: 1" in text and "31 из 35" in text


async def test_paused_days_are_not_in_the_week(factory: Factory) -> None:
    await call(factory, preferences.pause_prayers, 3, at=at("10:00", TODAY))

    assert "0 из 20, вовремя 0, каза 0" in await weekly(factory)


async def test_a_week_of_a_pause_has_no_count(factory: Factory) -> None:
    await call(factory, preferences.pause_prayers, 7, at=at("10:00", SUNDAY - days(7)))

    text = await weekly(factory)

    assert "вовремя" not in text and "Серия" not in text


async def test_the_first_week_has_only_the_counted_days(factory: Factory) -> None:
    """Counted from Friday the 11th, the report is on Sunday the 13th."""
    sunday = date(2026, 12, 13)
    for day in (sunday - days(2), sunday - days(1)):
        await full_day_as(factory, day, ())

    assert "10 из 10, вовремя 10, каза 0" in await weekly(factory, at("19:00", sunday))


async def test_a_broken_streak_is_not_written_about(factory: Factory) -> None:
    await full_day(factory, SUNDAY - days(3))

    text = await weekly(factory)

    assert "5 из 35" in text
    assert "ери" not in text.split("из 35")[1]


async def test_the_week_is_of_the_place(factory: Factory) -> None:
    """At 01:00 of Monday in Dushanbe it is still Sunday in Istanbul."""
    await call(factory, preferences.set_city, "istanbul", at=at("10:00"))
    await full_day(factory, SUNDAY - days(7))

    assert "5 из 35" in await weekly(factory, at("01:00", SUNDAY + days(1)))


# --- the month --------------------------------------------------------------------------------


async def test_the_month_has_the_count_but_no_streak(factory: Factory) -> None:
    """December is counted from the 11th: 21 days."""
    await week_of_marks(factory)  # five of its days are in December

    text = await monthly(factory)

    # 27-31 December: 4 + 5 + 3 + 5 + 4, two of them qaza
    assert "21 из 105, вовремя 19, каза 2" in text
    assert "Серия" not in text


async def test_the_last_day_of_the_month_is_counted_before_its_end(factory: Factory) -> None:
    await full_day(factory, date(2026, 12, 31), but=("isha",))

    assert "4 из 105" in await monthly(factory, at("05:00", FIRST_OF_JANUARY))


async def test_a_month_before_the_count_says_nothing(factory: Factory) -> None:
    assert "вовремя" not in await monthly(factory, at("09:00", date(2026, 12, 1)))


# --- switched off, Notion, the model ----------------------------------------------------------


async def test_switched_off_the_reports_are_as_they_were(session_factory: Factory) -> None:
    await seed(session_factory, SWITCHED_ON, days=40)
    was = [await weekly(session_factory), await monthly(session_factory)]
    assert was[0].endswith("За неделю ничего не сделано, и открытых задач нет.")
    assert was[1].endswith("За месяц ничего не сделано, и открытых задач нет.")

    await call(session_factory, preferences.set_enabled, True, at=at("12:00", SWITCHED_ON))
    await week_of_marks(session_factory)
    await call(session_factory, preferences.set_enabled, False, at=at("08:00", FRIDAY))

    assert [await weekly(session_factory), await monthly(session_factory)] == was


async def test_the_pages_in_notion_have_no_prayers(factory: Factory) -> None:
    await add(factory, "Долг", due="2026-12-20")
    await week_of_marks(factory)
    world = await make_world(factory)
    try:
        texts = [
            await world.monthly(moment="2027-01-01T09:00"),
            await world.weekly(moment="2027-01-03T19:00"),
        ]
        await world.later(0)
        await world.later(0)

        assert "21 из 105" in texts[0] and "31 из 35" in texts[1]
        pages = world.fake.reports()
        assert len(pages) == 2
        for word in ("амаз", "из 35", "из 105", "вовремя", "каза", "Серия"):
            assert word not in json.dumps(pages, ensure_ascii=False, default=str)
    finally:
        await world.http.aclose()


async def test_the_model_is_not_told_about_the_prayers(factory: Factory) -> None:
    """Its conclusion goes to Notion too."""
    await add(factory, "Долг", due="2026-12-20")
    await week_of_marks(factory)
    for job, moment in (
        (send_weekly_report, at("19:00", SUNDAY)),
        (send_monthly_report, at("09:00", FIRST_OF_JANUARY)),
    ):
        ai = answer(CONCLUSION)
        assert "вовремя" in await report(factory, job, moment, ai)
        [request] = ai.requests
        for word in ("амаз", "вовремя", "каза", "ерия"):
            assert word not in str(request)
