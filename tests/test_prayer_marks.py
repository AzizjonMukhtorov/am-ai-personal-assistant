"""F-63: the marks of the prayers, the count of a day and of a period, the streak.

The service is tested with a fixed clock and a timetable made around 30 December 2026, a
Wednesday, in Dushanbe: Fajr 06:06 (06:07 every other day), sunrise 07:40, Zuhr 12:31, Asr
15:23, sunset 17:15, Maghrib 17:20, Isha 18:50. The prayers were switched on 20 days before.
"""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest
from alembic import command
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.services.errors import (
    InvalidInput,
    PrayerNotStarted,
    PrayersDisabled,
    TooOldToMark,
)
from app.services.prayer import marks, preferences
from tests.test_prayer_settings import (
    DUSHANBE,
    FRIDAY,
    TODAY,
    call,
    migrated,
    owner,
    seed,
    session_factory,
    uow_of,
)
from tests.test_prayer_table import Factory, alembic_config

__all__ = ["migrated", "session_factory"]

ON_TIME, QAZA = marks.MarkStatus.ON_TIME, marks.MarkStatus.QAZA
FIVE = ("fajr", "zuhr", "asr", "maghrib", "isha")
SWITCHED_ON = TODAY - timedelta(days=20)


def at(clock: str, day: date = TODAY) -> datetime:
    """A moment on the clocks of Dushanbe."""
    return datetime.combine(day, time.fromisoformat(clock), DUSHANBE).astimezone(UTC)


def days(number: int) -> timedelta:
    return timedelta(days=number)


@pytest.fixture
async def factory(session_factory: Factory) -> AsyncIterator[Factory]:
    """A timetable around today and the prayers switched on 20 days ago."""
    await seed(session_factory, SWITCHED_ON - days(2), days=40)
    await call(session_factory, preferences.set_enabled, True, at=at("12:00", SWITCHED_ON))
    yield session_factory


async def mark(
    factory: Factory,
    prayer: str,
    when: datetime,
    on: date | None = None,
    status: Any = None,
) -> marks.MarkResult:
    result: marks.MarkResult = await call(factory, marks.mark_prayer, prayer, on, status, at=when)
    return result


async def unmark(
    factory: Factory, prayer: str, when: datetime, on: date | None = None
) -> marks.MarkResult:
    result: marks.MarkResult = await call(factory, marks.unmark_prayer, prayer, on, at=when)
    return result


async def day_of(
    factory: Factory, on: date | None = None, when: datetime | None = None
) -> marks.DaySummary:
    result: marks.DaySummary = await call(factory, marks.day_summary, on, at=when or at("23:00"))
    return result


async def period(
    factory: Factory, first: date, last: date, when: datetime | None = None
) -> marks.PeriodSummary:
    result: marks.PeriodSummary = await call(
        factory, marks.period_summary, first, last, at=when or at("23:00")
    )
    return result


async def streak(factory: Factory, when: datetime | None = None) -> int:
    result: int = await call(factory, marks.streak, at=when or at("23:00"))
    return result


async def full_day(factory: Factory, on: date, but: tuple[str, ...] = ()) -> None:
    """Mark the five prayers of a day at its end, apart from `but`."""
    for prayer in FIVE:
        if prayer not in but:
            await mark(factory, prayer, at("23:00", on), on)


# --- on time or qaza --------------------------------------------------------------------------

# prayer, its start, the last minute on time, the first minute of qaza
BOUNDS = [
    ("fajr", ("06:06", 0), ("07:39", 0), ("07:40", 0)),
    ("zuhr", ("12:31", 0), ("15:22", 0), ("15:23", 0)),
    ("asr", ("15:23", 0), ("17:14", 0), ("17:15", 0)),
    ("maghrib", ("17:20", 0), ("18:49", 0), ("18:50", 0)),
    ("isha", ("18:50", 0), ("06:06", 1), ("06:07", 1)),
]


@pytest.mark.parametrize(("prayer", "start", "last", "late"), BOUNDS)
async def test_on_time_or_qaza_by_the_bounds_of_the_prayer(
    factory: Factory,
    prayer: str,
    start: tuple[str, int],
    last: tuple[str, int],
    late: tuple[str, int],
) -> None:
    for (clock, shift), status in ((start, ON_TIME), (last, ON_TIME), (late, QAZA)):
        result = await mark(factory, prayer, at(clock, TODAY + days(shift)), TODAY)
        assert (result.status, result.changed) == (status, True), clock
        assert result.day.marks[prayer] == status
        await unmark(factory, prayer, at(clock, TODAY + days(shift)), TODAY)


@pytest.mark.parametrize(
    ("prayer", "early"),
    [
        ("fajr", "06:05"),
        ("zuhr", "12:30"),
        ("asr", "15:22"),
        ("maghrib", "17:19"),
        ("isha", "18:49"),
    ],
)
async def test_a_mark_before_the_start_is_refused(
    factory: Factory, prayer: str, early: str
) -> None:
    for status in (None, ON_TIME, QAZA):
        with pytest.raises(PrayerNotStarted):
            await mark(factory, prayer, at(early), TODAY, status)
    assert (await day_of(factory)).count == 0


async def test_a_day_to_come_has_not_started(factory: Factory) -> None:
    with pytest.raises(PrayerNotStarted):
        await mark(factory, "fajr", at("23:00"), TODAY + days(1))


async def test_isha_after_midnight_is_of_the_past_day(factory: Factory) -> None:
    result = await mark(factory, "isha", at("00:30", TODAY + days(1)))

    assert (result.day.on, result.status) == (TODAY, ON_TIME)
    assert (await day_of(factory, TODAY + days(1), at("00:30", TODAY + days(1)))).count == 0


async def test_the_day_of_the_prayers_begins_at_fajr(factory: Factory) -> None:
    tomorrow = TODAY + days(1)

    assert (await day_of(factory, when=at("06:06", tomorrow))).on == TODAY
    assert (await day_of(factory, when=at("06:07", tomorrow))).on == tomorrow


async def test_a_correction_moves_the_start_and_the_day(factory: Factory) -> None:
    await call(factory, preferences.set_correction, "fajr", 10)

    assert (await day_of(factory, when=at("06:15"))).on == TODAY - days(1)
    with pytest.raises(PrayerNotStarted):
        await mark(factory, "fajr", at("06:15"), TODAY)
    assert (await mark(factory, "fajr", at("06:16"))).day.on == TODAY


async def test_the_status_can_be_corrected(factory: Factory) -> None:
    await mark(factory, "asr", at("20:00"))  # read on time, pressed late

    result = await mark(factory, "asr", at("20:01"), status="on_time")

    assert (result.status, result.changed, result.day.count) == (ON_TIME, True, 1)
    assert (await mark(factory, "asr", at("20:02"), status=QAZA)).status == QAZA


async def test_a_new_mark_may_name_its_status(factory: Factory) -> None:
    result = await mark(factory, "asr", at("23:00"), TODAY - days(1), ON_TIME)

    assert result.status == ON_TIME


@pytest.mark.parametrize(
    ("prayer", "status"), [("witr", None), ("", None), ("asr", "late"), ("asr", "")]
)
async def test_unknown_prayer_or_status_is_refused(
    factory: Factory, prayer: str, status: str | None
) -> None:
    with pytest.raises(InvalidInput):
        await mark(factory, prayer, at("23:00"), status=status)
    assert (await day_of(factory)).count == 0


# --- seven days -------------------------------------------------------------------------------


async def test_the_last_seven_days_can_be_made_up(factory: Factory) -> None:
    result = await mark(factory, "isha", at("12:00"), TODAY - days(7))

    assert (result.status, result.day.count) == (QAZA, 1)


@pytest.mark.parametrize("age", [8, 30])
async def test_older_than_seven_days_is_refused(factory: Factory, age: int) -> None:
    with pytest.raises(TooOldToMark):
        await mark(factory, "isha", at("12:00"), TODAY - days(age))
    assert (await day_of(factory, TODAY - days(age))).count == 0


async def test_before_fajr_the_week_is_counted_from_the_past_day(factory: Factory) -> None:
    night = at("00:30", TODAY + days(1))

    assert (await mark(factory, "fajr", night, TODAY - days(7))).changed
    with pytest.raises(TooOldToMark):
        await mark(factory, "fajr", at("06:07", TODAY + days(1)), TODAY - days(7))


async def test_an_old_mark_cannot_be_taken_back(factory: Factory) -> None:
    await mark(factory, "fajr", at("12:00"))

    with pytest.raises(TooOldToMark):
        await unmark(factory, "fajr", at("12:00", TODAY + days(8)), TODAY)
    assert (await day_of(factory)).count == 1


# --- repeated and taken back ------------------------------------------------------------------


async def test_a_repeated_mark_does_not_count_twice_or_become_qaza(factory: Factory) -> None:
    first = await mark(factory, "asr", at("16:00"))

    again = await mark(factory, "asr", at("23:00"))

    assert (first.changed, again.changed) == (True, False)
    assert (again.status, again.day.count) == (ON_TIME, 1)


async def test_two_marks_at_once_are_one(factory: Factory) -> None:
    first, second = await asyncio.gather(
        mark(factory, "asr", at("16:00")), mark(factory, "asr", at("16:00"))
    )

    assert sorted([first.changed, second.changed]) == [False, True]
    assert (await day_of(factory)).count == 1


async def test_a_mark_is_taken_back(factory: Factory) -> None:
    await mark(factory, "asr", at("16:00"))
    await mark(factory, "zuhr", at("16:00"))

    result = await unmark(factory, "asr", at("16:05"))

    assert (result.changed, result.status, result.day.count) == (True, None, 1)
    assert result.day.marks["asr"] is None
    assert not (await unmark(factory, "asr", at("16:06"))).changed


async def test_the_count_of_a_day(factory: Factory) -> None:
    await mark(factory, "fajr", at("07:00"))
    await mark(factory, "zuhr", at("16:00"))  # qaza
    await mark(factory, "asr", at("16:00"))

    found = await day_of(factory)

    assert (found.on, found.count, found.on_time, found.qaza) == (TODAY, 3, 2, 1)
    assert found.marks == {
        "fajr": ON_TIME,
        "zuhr": QAZA,
        "asr": ON_TIME,
        "maghrib": None,
        "isha": None,
    }
    assert (found.juma, found.counted, found.paused) == (False, True, False)


# --- Juma -------------------------------------------------------------------------------------


async def test_juma_is_the_zuhr_of_a_friday(factory: Factory) -> None:
    noon = at("13:30", FRIDAY)
    first = await mark(factory, "juma", noon)
    again = await mark(factory, "zuhr", noon)

    assert (first.prayer, first.day.juma, first.day.count) == ("zuhr", True, 1)
    assert (again.changed, again.day.count) == (False, 1)
    assert (await unmark(factory, "juma", noon)).day.count == 0


async def test_there_is_no_juma_on_another_day(factory: Factory) -> None:
    with pytest.raises(InvalidInput):
        await mark(factory, "juma", at("13:30"))


# --- the streak -------------------------------------------------------------------------------


async def test_the_streak_is_days_in_a_row_with_all_five(factory: Factory) -> None:
    assert await streak(factory) == 0
    await full_day(factory, TODAY - days(2))
    await full_day(factory, TODAY - days(1))

    assert await streak(factory) == 2  # today is not over and does not break it
    await full_day(factory, TODAY)
    assert await streak(factory) == 3


async def test_a_missed_prayer_breaks_the_streak_once_the_day_is_over(factory: Factory) -> None:
    await full_day(factory, TODAY - days(2))
    await full_day(factory, TODAY - days(1))
    await full_day(factory, TODAY, but=("isha",))

    assert await streak(factory, at("06:06", TODAY + days(1))) == 2
    assert await streak(factory, at("06:07", TODAY + days(1))) == 0


async def test_qaza_made_up_later_restores_the_streak(factory: Factory) -> None:
    await full_day(factory, TODAY - days(3))
    await full_day(factory, TODAY - days(2), but=("asr",))
    await full_day(factory, TODAY - days(1))
    assert await streak(factory) == 1

    result = await mark(factory, "asr", at("12:00"), TODAY - days(2))

    assert result.status == QAZA
    assert await streak(factory) == 3


# --- the pause --------------------------------------------------------------------------------


async def test_paused_days_are_not_counted_and_do_not_break_the_streak(
    factory: Factory,
) -> None:
    await full_day(factory, TODAY - days(4))
    await call(factory, preferences.pause_prayers, 3, at=at("12:00", TODAY - days(3)))
    await full_day(factory, TODAY)

    assert await streak(factory) == 2
    found = await period(factory, TODAY - days(4), TODAY)
    assert (found.days, found.total, found.count) == (2, 10, 10)


async def test_a_paused_day_with_marks_is_not_counted(factory: Factory) -> None:
    await full_day(factory, TODAY)
    await call(factory, preferences.pause_prayers, 1, at=at("23:00"))

    found = await day_of(factory)

    assert (found.count, found.paused, found.counted) == (5, True, False)
    assert await streak(factory) == 0
    assert (await period(factory, TODAY, TODAY)).total == 0


async def test_a_pause_taken_off_the_same_day_leaves_no_trace(factory: Factory) -> None:
    await full_day(factory, TODAY - days(1))
    await call(factory, preferences.pause_prayers, 7, at=at("10:00"))
    await call(factory, preferences.resume_prayers, at=at("14:00"))
    await full_day(factory, TODAY)

    found = await day_of(factory)

    assert (found.paused, found.counted) == (False, True)
    assert await streak(factory) == 2


async def test_the_day_a_long_pause_is_taken_off_is_counted(factory: Factory) -> None:
    await full_day(factory, TODAY - days(3))
    await call(factory, preferences.pause_prayers, 7, at=at("10:00", TODAY - days(2)))
    await call(factory, preferences.resume_prayers, at=at("14:00"))
    await full_day(factory, TODAY)

    assert not (await day_of(factory)).paused
    assert await streak(factory) == 2
    assert (await period(factory, TODAY - days(3), TODAY)).total == 10


# --- switching on -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("clock", "first"),
    [("02:00", TODAY), ("06:05", TODAY), ("06:07", TODAY + days(1)), ("12:00", TODAY + days(1))],
)
async def test_the_count_starts_with_the_next_fajr(
    session_factory: Factory, clock: str, first: date
) -> None:
    await seed(session_factory, TODAY - days(3))
    await call(session_factory, preferences.set_enabled, True, at=at(clock))
    later = at("23:00", TODAY + days(1))

    today = await day_of(session_factory, TODAY, later)

    assert today.counted == (first == TODAY)
    assert (await day_of(session_factory, TODAY + days(1), later)).counted
    assert not (await day_of(session_factory, TODAY - days(1), later)).counted
    assert (await period(session_factory, TODAY - days(3), TODAY + days(1), later)).days == (
        (TODAY + days(1) - first).days + 1
    )


async def test_marks_before_the_count_are_kept_but_not_counted(session_factory: Factory) -> None:
    await seed(session_factory, TODAY - days(3))
    await call(session_factory, preferences.set_enabled, True, at=at("12:00"))

    await full_day(session_factory, TODAY)

    found = await day_of(session_factory)
    assert (found.count, found.counted) == (5, False)
    assert await streak(session_factory) == 0
    assert (await period(session_factory, TODAY, TODAY)).count == 0


async def test_switched_off_and_on_again_the_count_starts_anew(factory: Factory) -> None:
    await full_day(factory, TODAY - days(2))
    await full_day(factory, TODAY - days(1))
    await call(factory, preferences.set_enabled, False, at=at("09:00"))
    assert await streak(factory) == 0
    assert (await period(factory, TODAY - days(2), TODAY)).total == 0

    await call(factory, preferences.set_enabled, True, at=at("09:01"))
    await full_day(factory, TODAY)

    assert await streak(factory) == 0
    later = at("12:00", TODAY + days(1))
    await mark(factory, "fajr", later)
    found = await period(factory, TODAY - days(2), TODAY + days(1), later)
    assert (found.days, found.count) == (1, 1)


async def test_switching_on_what_is_on_does_not_move_the_start(factory: Factory) -> None:
    await full_day(factory, TODAY - days(1))

    await call(factory, preferences.set_enabled, True, at=at("09:00"))

    assert await streak(factory) == 1


async def test_nothing_is_marked_while_the_prayers_are_off(session_factory: Factory) -> None:
    await seed(session_factory, TODAY - days(3))

    with pytest.raises(PrayersDisabled):
        await mark(session_factory, "asr", at("16:00"))
    with pytest.raises(PrayersDisabled):
        await unmark(session_factory, "asr", at("16:00"))
    assert await streak(session_factory) == 0


async def test_a_switch_on_of_before_the_update_still_starts_the_count(factory: Factory) -> None:
    """The column of the first counted day is empty for those who switched on earlier."""
    async with factory() as session:
        await session.execute(text("UPDATE user_settings SET prayer_counted_from = NULL"))
        await session.commit()

    assert not (await day_of(factory, SWITCHED_ON)).counted
    assert (await day_of(factory, SWITCHED_ON + days(1))).counted


# --- place and zone ---------------------------------------------------------------------------


async def test_a_new_place_does_not_change_the_days_past(factory: Factory) -> None:
    await full_day(factory, TODAY - days(2))
    await full_day(factory, TODAY - days(1))
    before = await period(factory, TODAY - days(20), TODAY - days(1))

    await call(factory, preferences.set_city, "istanbul")

    assert await streak(factory) == 2
    assert await period(factory, TODAY - days(20), TODAY - days(1)) == before
    assert (await day_of(factory, TODAY - days(1))).marks["asr"] == ON_TIME


async def test_the_first_counted_day_stays_when_the_place_changes(
    session_factory: Factory,
) -> None:
    await seed(session_factory, TODAY - days(3))
    await call(session_factory, preferences.set_enabled, True, at=at("05:00"))

    await call(session_factory, preferences.set_city, "almaty", at=at("12:00"))

    assert (await day_of(session_factory, TODAY)).counted


async def test_in_a_new_place_the_prayers_start_by_its_times(factory: Factory) -> None:
    # 13:00 in Dushanbe is 11:00 in Istanbul, before Zuhr there.
    await call(factory, preferences.set_city, "istanbul", at=at("13:00"))

    with pytest.raises(PrayerNotStarted):
        await mark(factory, "zuhr", at("13:00"))
    assert (await mark(factory, "zuhr", at("17:00"))).status == ON_TIME


async def test_a_day_without_times_can_still_be_marked(session_factory: Factory) -> None:
    await call(session_factory, preferences.set_enabled, True, at=at("12:00", TODAY - days(3)))

    today = await mark(session_factory, "asr", at("16:00"))
    past = await mark(session_factory, "asr", at("16:00"), TODAY - days(1))

    assert (today.day.on, today.status, past.status) == (TODAY, ON_TIME, QAZA)


# --- a period ---------------------------------------------------------------------------------


async def test_the_figures_of_a_week(factory: Factory) -> None:
    for back in range(6, 0, -1):
        await full_day(factory, TODAY - days(back))
    await mark(factory, "fajr", at("07:00"))

    found = await period(factory, TODAY - days(6), TODAY)

    assert (found.first, found.last) == (TODAY - days(6), TODAY)
    assert (found.days, found.total, found.count) == (7, 35, 31)
    # `full_day` marks at 23:00: only Isha is on time.
    assert (found.on_time, found.qaza) == (7, 24)


async def test_a_period_takes_no_days_to_come(factory: Factory) -> None:
    found = await period(factory, TODAY - days(1), TODAY + days(5))

    assert (found.days, found.total) == (2, 10)


# --- one user ---------------------------------------------------------------------------------


async def test_marks_of_another_user_are_out_of_reach(factory: Factory) -> None:
    await full_day(factory, TODAY)
    stranger = await owner(factory, telegram_id=999)
    async with uow_of(factory, stranger, at("12:00", SWITCHED_ON)) as uow:
        await preferences.set_enabled(uow, True)
        await uow.commit()

    async with uow_of(factory, stranger, at("23:00")) as uow:
        assert (await marks.day_summary(uow, TODAY)).count == 0
        assert await marks.streak(uow) == 0
        assert (await marks.period_summary(uow, TODAY, TODAY)).count == 0
        assert not (await marks.unmark_prayer(uow, "asr", TODAY)).changed
        assert (await marks.mark_prayer(uow, "asr", TODAY)).day.count == 1
        await uow.commit()

    assert (await day_of(factory)).count == 5
    assert await streak(factory) == 1


# --- the schema -------------------------------------------------------------------------------


async def test_marks_are_kept_by_user_day_and_prayer(migrated: str) -> None:
    engine = create_async_engine(migrated)
    try:
        async with engine.connect() as connection:
            key = await connection.run_sync(
                lambda sync: inspect(sync).get_pk_constraint("prayer_marks")
            )
    finally:
        await engine.dispose()

    assert key["constrained_columns"] == ["user_id", "day", "prayer"]


async def test_the_migration_goes_down_and_up(migrated: str) -> None:
    config = alembic_config(migrated)
    await asyncio.to_thread(command.downgrade, config, "0011")
    await asyncio.to_thread(command.upgrade, config, "head")
