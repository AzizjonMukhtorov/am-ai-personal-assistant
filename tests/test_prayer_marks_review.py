"""F-63 review: the first counted day, marks after a change of the times, nights without times.

The same clock and timetable as in `test_prayer_marks`.
"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text

from app.services.errors import PrayerNotStarted
from app.services.prayer import marks, preferences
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
    streak,
    unmark,
)
from tests.test_prayer_settings import TODAY, call, owner, seed, stored, uow_of
from tests.test_prayer_table import Factory

__all__ = ["factory", "migrated", "session_factory"]

MOSCOW = ZoneInfo("Europe/Moscow")
# Naryan-Mar: around the weeks without a sunset Fajr is before midnight.
NORTH = (67.64, 53.0)

Change = Callable[[Factory], Awaitable[Any]]


# --- the first counted day --------------------------------------------------------------------


async def switched_on_before_the_update(factory: Factory, clock: str) -> None:
    """The prayers switched on today, with no first counted day stored."""
    await seed(factory, TODAY - days(3))
    await call(factory, preferences.set_enabled, True, at=at(clock))
    async with factory() as session:
        await session.execute(text("UPDATE user_settings SET prayer_counted_from = NULL"))
        await session.commit()


async def to_istanbul(factory: Factory) -> None:
    await call(factory, preferences.set_city, "istanbul", at=at("12:00"))


async def to_a_point_in_istanbul(factory: Factory) -> None:
    await call(factory, preferences.set_location, 41.01, 28.95, at=at("12:00"))


async def later_fajr(factory: Factory) -> None:
    await call(factory, preferences.set_correction, "fajr", 30, at=at("12:00"))


async def later_fajr_by_a_button(factory: Factory) -> None:
    await call(factory, preferences.shift_correction, "fajr", 30, at=at("12:00"))


async def a_mark_and_then_istanbul(factory: Factory) -> None:
    """As if the place had been changed past the settings: the mark alone keeps the day."""
    await mark(factory, "zuhr", at("13:00"))
    async with factory() as session:
        await session.execute(text("UPDATE user_settings SET prayer_place = 'istanbul'"))
        await session.commit()


@pytest.mark.parametrize(
    "change",
    [
        to_istanbul,
        to_a_point_in_istanbul,
        later_fajr,
        later_fajr_by_a_button,
        a_mark_and_then_istanbul,
    ],
)
async def test_the_count_of_before_the_update_does_not_move_back(
    session_factory: Factory,
    change: Change,
) -> None:
    """Switched on at 06:20, after Fajr; by the new times Fajr was still to come then."""
    await switched_on_before_the_update(session_factory, "06:20")

    await change(session_factory)

    later = at("23:00", TODAY + days(1))
    assert not (await day_of(session_factory, TODAY, later)).counted
    assert (await day_of(session_factory, TODAY + days(1), later)).counted


async def test_an_earlier_fajr_does_not_shorten_the_streak(
    session_factory: Factory,
) -> None:
    await switched_on_before_the_update(session_factory, "06:00")
    for n in range(3):
        await full_day(session_factory, TODAY + days(n))
    later = at("23:30", TODAY + days(2))
    assert await streak(session_factory, later) == 3

    await call(session_factory, preferences.set_correction, "fajr", -10, at=later)

    assert await streak(session_factory, later) == 3


async def test_a_change_while_switched_off_stores_no_first_day(
    session_factory: Factory,
) -> None:
    await seed(session_factory, TODAY - days(3))

    await to_istanbul(session_factory)

    assert (await stored(session_factory)).prayer_counted_from is None


async def test_the_first_counted_day_is_stored_and_not_worked_out_again(
    session_factory: Factory,
) -> None:
    """At 06:20 in Dushanbe Fajr has come, in Istanbul it has not."""
    await seed(session_factory, TODAY - days(3))
    await call(session_factory, preferences.set_enabled, True, at=at("06:20"))

    await to_istanbul(session_factory)

    later = at("23:00", TODAY + days(1))
    assert not (await day_of(session_factory, TODAY, later)).counted
    assert (await day_of(session_factory, TODAY + days(1), later)).counted


async def test_the_first_counted_day_is_in_the_streak(
    session_factory: Factory,
) -> None:
    await seed(session_factory, TODAY - days(3))
    await call(session_factory, preferences.set_enabled, True, at=at("05:00"))

    await full_day(session_factory, TODAY)
    assert await streak(session_factory) == 1

    await full_day(session_factory, TODAY + days(1))
    assert await streak(session_factory, at("23:00", TODAY + days(1))) == 2


# --- a mark whose time has not come by the new times ------------------------------------------


async def fajr_then_istanbul(factory: Factory) -> datetime:
    await mark(factory, "fajr", at("06:30"))
    await call(factory, preferences.set_city, "istanbul", at=at("06:31"))
    return at("06:32")


async def fajr_then_a_later_fajr(factory: Factory) -> datetime:
    await mark(factory, "fajr", at("06:07"))
    await call(factory, preferences.set_correction, "fajr", 10, at=at("06:08"))
    return at("06:09")


async def zuhr_then_istanbul(factory: Factory) -> datetime:
    """The day has come in Istanbul, Zuhr has not."""
    await mark(factory, "zuhr", at("13:00"))
    await call(factory, preferences.set_city, "istanbul", at=at("13:01"))
    return at("13:02")


CHANGES = [
    ("fajr", fajr_then_istanbul),
    ("fajr", fajr_then_a_later_fajr),
    ("zuhr", zuhr_then_istanbul),
]


@pytest.mark.parametrize(("prayer", "change"), CHANGES)
async def test_a_mark_can_be_taken_back_after_the_times_change(
    factory: Factory,
    prayer: str,
    change: Callable[[Factory], Awaitable[datetime]],
) -> None:
    when = await change(factory)

    result = await unmark(factory, prayer, when, TODAY)

    assert (result.changed, result.status, result.day.on) == (True, None, TODAY)
    assert (await day_of(factory, TODAY)).count == 0
    with pytest.raises(PrayerNotStarted):  # a new one waits for the new times
        await mark(factory, prayer, when, TODAY)


@pytest.mark.parametrize(("prayer", "change"), CHANGES)
async def test_a_mark_can_be_repeated_and_corrected_after_the_times_change(
    factory: Factory,
    prayer: str,
    change: Callable[[Factory], Awaitable[datetime]],
) -> None:
    when = await change(factory)

    again = await mark(factory, prayer, when, TODAY)
    corrected = await mark(factory, prayer, when, TODAY, QAZA)

    assert (again.changed, again.status) == (False, ON_TIME)
    assert (corrected.changed, corrected.status) == (True, QAZA)


async def test_there_is_nothing_to_take_back_on_a_day_to_come(
    factory: Factory,
) -> None:
    with pytest.raises(PrayerNotStarted):
        await unmark(factory, "fajr", at("23:00"), TODAY + days(1))


# --- the night before a day without times -----------------------------------------------------


@pytest.fixture
async def last_day(session_factory: Factory) -> Factory:
    """The timetable ends with today, and last year has nothing either."""
    await seed(session_factory, TODAY - days(3), days=4)
    await call(session_factory, preferences.set_enabled, True, at=at("12:00", TODAY - days(3)))
    return session_factory


async def test_isha_after_midnight_is_of_the_past_day_if_the_next_has_no_times(
    last_day: Factory,
) -> None:
    result = await mark(last_day, "isha", at("00:30", TODAY + days(1)))

    assert (result.day.on, result.status) == (TODAY, ON_TIME)


async def test_a_day_without_times_begins_at_the_fajr_of_the_day_before(
    last_day: Factory,
) -> None:
    tomorrow = TODAY + days(1)

    assert (await day_of(last_day, when=at("06:06", tomorrow))).on == TODAY
    assert (await day_of(last_day, when=at("06:07", tomorrow))).on == tomorrow
    # Nothing to go by two days on: the date at the place.
    assert (await day_of(last_day, when=at("00:30", TODAY + days(2)))).on == TODAY + days(2)


# --- Fajr before midnight ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("before", "fajr", "on"),
    [
        # Fajr of the 27th is at 23:45 on the 26th.
        (datetime(2027, 5, 26, 23, 44), datetime(2027, 5, 26, 23, 45), date(2027, 5, 27)),
        # The 15th has no times yet: the sun does not set. Fajr of the 16th is at 23:38.
        (datetime(2027, 7, 15, 23, 37), datetime(2027, 7, 15, 23, 38), date(2027, 7, 16)),
    ],
)
async def test_fajr_before_midnight_begins_the_next_day(
    session_factory: Factory,
    before: datetime,
    fajr: datetime,
    on: date,
) -> None:
    start = datetime(2027, 5, 1, 9, tzinfo=UTC)
    point = await call(session_factory, preferences.set_location, *NORTH, at=start)
    await call(session_factory, preferences.set_place_zone, point, MOSCOW.key, at=start)
    await call(session_factory, preferences.set_enabled, True, at=start)
    early, late = before.replace(tzinfo=MOSCOW), fajr.replace(tzinfo=MOSCOW)

    assert (await day_of(session_factory, when=early)).on == on - days(1)
    result = await mark(session_factory, "fajr", late)

    assert (result.day.on, result.status) == (on, ON_TIME)


# --- presses at once --------------------------------------------------------------------------


async def until_blocked(factory: Factory, task: "asyncio.Task[Any]") -> None:
    """Wait until the other transaction waits for a lock in the database."""
    async with factory() as session:
        for _ in range(200):
            waiting = await session.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            )
            await session.rollback()  # the view is a snapshot of the transaction
            if waiting or task.done():
                break
            await asyncio.sleep(0.02)
    assert not task.done(), "the second press did not wait for the first"


async def test_a_second_mark_waits_for_the_first(factory: Factory) -> None:
    async with uow_of(factory, await owner(factory), at("16:00")) as uow:
        assert (await marks.mark_prayer(uow, "asr")).changed
        second = asyncio.create_task(mark(factory, "asr", at("16:00")))
        await until_blocked(factory, second)
        await uow.commit()

    assert not (await second).changed
    assert (await day_of(factory)).count == 1


async def test_a_second_unmark_waits_for_the_first(factory: Factory) -> None:
    for prayer in FIVE:
        await mark(factory, prayer, at("23:00"))
    async with uow_of(factory, await owner(factory), at("23:00")) as uow:
        assert (await marks.unmark_prayer(uow, "asr")).changed
        second = asyncio.create_task(unmark(factory, "asr", at("23:00")))
        await until_blocked(factory, second)
        await uow.commit()

    assert not (await second).changed
    assert (await day_of(factory)).count == 4
