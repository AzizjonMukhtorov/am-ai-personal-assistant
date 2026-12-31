"""F-61: prayer times calculated from the sun.

The reference times come from the AlAdhan API (https://aladhan.com/prayer-times-api, an
open service built on the PrayTimes method), fetched on 2026-12-30 with the parameters of
the specification: `method=3` (Muslim World League, 18 and 17 degrees) or `method=4` (Umm
al-Qura), `school=1` (Hanafi Asr), the default angle based rule for high latitudes, and
the coordinates below. For Istanbul on 2026-12-21 its Fajr, sunrise and noon agree with
https://sunrise-sunset.org/api to the minute.
"""

from datetime import date, datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest

from app.services.prayer.places import PLACES, Place
from app.services.prayer.times import PrayerDay, prayer_day
from app.services.uow import UnitOfWork

NAMES = ("fajr", "sunrise", "zuhr", "asr", "sunset", "maghrib", "isha")


class NoTimetable:
    """Calculated places must not need the database, let alone the network."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the stored timetable was asked: {name}")


async def calculated(place: str | Place, on: date) -> PrayerDay:
    if isinstance(place, str):
        place = PLACES[place]
    day = await prayer_day(cast(UnitOfWork, NoTimetable()), place, on)
    assert day is not None
    return day


def clock(day: PrayerDay, name: str, timezone: str) -> datetime:
    return cast(datetime, getattr(day, name)).astimezone(ZoneInfo(timezone))


def assert_close(day: PrayerDay, timezone: str, names: tuple[str, ...], times: str) -> None:
    wrong = []
    for name, expected in zip(names, times.split(), strict=True):
        hour, minute = map(int, expected.split(":"))
        wanted = datetime(
            day.on.year, day.on.month, day.on.day, hour, minute, tzinfo=ZoneInfo(timezone)
        )
        got = clock(day, name, timezone)
        if abs(got - wanted) > timedelta(minutes=2):
            wrong.append(f"{name}: {got:%d.%m %H:%M} instead of {expected}")
    assert not wrong, wrong


def test_places_of_the_specification() -> None:
    assert [(place.name, place.timezone) for place in PLACES.values()] == [
        ("Душанбе", "Asia/Dushanbe"),
        ("Худжанд", "Asia/Dushanbe"),
        ("Бохтар", "Asia/Dushanbe"),
        ("Куляб", "Asia/Dushanbe"),
        ("Хорог", "Asia/Dushanbe"),  # noqa: RUF001
        ("Ташкент", "Asia/Tashkent"),
        ("Алматы", "Asia/Almaty"),
        ("Дубай", "Asia/Dubai"),
        ("Стамбул", "Europe/Istanbul"),
        ("Москва", "Europe/Moscow"),
        ("Мекка", "Asia/Riyadh"),
        ("Медина", "Asia/Riyadh"),
    ]


# Fajr, sunrise, Zuhr, Asr, sunset, Maghrib, Isha
REFERENCE = [
    ("istanbul", "2026-03-21", "05:34 07:06 13:11 17:29 19:17 19:17 20:44"),
    ("istanbul", "2026-06-21", "03:24 05:32 13:06 18:21 20:40 20:40 22:38"),
    ("istanbul", "2026-09-23", "05:20 06:52 12:56 17:13 19:00 19:00 20:27"),
    ("istanbul", "2026-12-21", "06:46 08:25 13:02 15:58 17:39 17:39 19:13"),
    ("dubai", "2026-03-21", "05:06 06:22 12:26 16:48 18:30 18:30 19:42"),
    ("dubai", "2026-06-21", "04:00 05:29 12:21 17:04 19:12 19:12 20:36"),
    ("dubai", "2026-09-23", "04:52 06:08 12:11 16:33 18:14 18:14 19:26"),
    ("dubai", "2026-12-21", "05:38 07:00 12:17 15:58 17:34 17:34 18:51"),
    ("almaty", "2026-03-21", "04:19 05:55 12:00 16:15 18:06 18:06 19:36"),
    ("almaty", "2026-06-21", "01:52 04:12 11:54 17:14 19:36 19:36 21:45"),
    ("almaty", "2026-09-23", "04:05 05:40 11:45 16:00 17:49 17:49 19:19"),
    ("almaty", "2026-12-21", "05:38 07:21 11:50 14:38 16:20 16:20 17:57"),
    ("tashkent", "2026-03-21", "04:53 06:25 12:30 16:47 18:36 18:36 20:03"),
    ("tashkent", "2026-06-21", "02:41 04:50 12:25 17:40 20:00 20:00 21:59"),
    ("tashkent", "2026-09-23", "04:38 06:11 12:15 16:32 18:19 18:19 19:46"),
    ("tashkent", "2026-12-21", "06:05 07:45 12:21 15:16 16:57 16:57 18:31"),
]


@pytest.mark.parametrize(("place", "on", "times"), REFERENCE)
async def test_times_match_the_reference(place: str, on: str, times: str) -> None:
    day = await calculated(place, date.fromisoformat(on))
    assert day.on == date.fromisoformat(on)
    assert not day.preliminary
    assert_close(day, PLACES[place].timezone, NAMES, times)


# The reference with `school=0` (shadow of one length) gives these.
@pytest.mark.parametrize(
    ("on", "hanafi", "one_shadow"),
    [("2026-06-21", "17:40", "16:26"), ("2026-12-21", "15:16", "14:39")],
)
async def test_asr_is_hanafi(on: str, hanafi: str, one_shadow: str) -> None:
    day = await calculated("tashkent", date.fromisoformat(on))
    asr = f"{clock(day, 'asr', 'Asia/Tashkent'):%H:%M}"
    assert_close(day, "Asia/Tashkent", ("asr",), hanafi)
    assert asr > one_shadow


UMM_AL_QURA = [
    ("mecca", "2026-06-21", "04:11 05:39 12:22 17:01 19:06 19:06 20:36"),
    ("mecca", "2026-12-21", "05:32 06:54 12:19 16:08 17:44 17:44 19:14"),
    ("medina", "2026-06-21", "04:02 05:34 12:23 17:05 19:13 19:13 20:43"),
    ("medina", "2026-12-21", "05:37 07:01 12:20 16:02 17:38 17:38 19:08"),
]


@pytest.mark.parametrize(("place", "on", "times"), UMM_AL_QURA)
async def test_mecca_and_medina_follow_umm_al_qura(place: str, on: str, times: str) -> None:
    day = await calculated(place, date.fromisoformat(on))
    assert_close(day, "Asia/Riyadh", NAMES, times)
    assert day.isha - day.maghrib == timedelta(minutes=90)


# Ramadan of the Umm al-Qura calendar: 8 February to 8 March 2027.
@pytest.mark.parametrize(
    ("on", "minutes"),
    [
        ("2026-02-17", 90),
        ("2026-02-18", 120),
        ("2026-03-19", 120),
        ("2026-03-20", 90),
        ("2027-02-07", 90),
        ("2027-02-08", 120),
        ("2027-03-08", 120),
        ("2027-03-09", 90),
    ],
)
@pytest.mark.parametrize("place", ["mecca", "medina"])
async def test_isha_of_umm_al_qura_is_later_in_ramadan(place: str, on: str, minutes: int) -> None:
    day = await calculated(place, date.fromisoformat(on))
    assert day.isha - day.maghrib == timedelta(minutes=minutes)


async def test_ramadan_does_not_touch_other_places() -> None:
    before = await calculated("dubai", date(2027, 2, 7))
    first = await calculated("dubai", date(2027, 2, 8))
    assert abs((first.isha - first.maghrib) - (before.isha - before.maghrib)) <= timedelta(
        minutes=2
    )


# The sun does not reach 18 degrees below the horizon in Moscow in June.
@pytest.mark.parametrize(
    ("on", "times"),
    [
        ("2026-06-01", "01:50 03:53 12:27 18:10 21:02 21:02 22:59"),
        ("2026-06-21", "01:49 03:45 12:31 18:20 21:18 21:18 23:08"),
    ],
)
async def test_moscow_in_june_has_fajr_and_isha(on: str, times: str) -> None:
    day = await calculated("moscow", date.fromisoformat(on))
    assert_close(day, "Europe/Moscow", NAMES, times)
    assert day.fajr < day.sunrise
    assert day.isha > day.sunset


@pytest.mark.parametrize("place", ["istanbul", "dubai", "moscow", "mecca"])
async def test_makruh_and_the_end_of_maghrib(place: str) -> None:
    day = await calculated(place, date(2026, 6, 21))
    assert day.sunset - day.makruh == timedelta(minutes=20)
    assert day.maghrib_end - day.maghrib == timedelta(minutes=40)


@pytest.mark.parametrize(
    "place", ["tashkent", "almaty", "dubai", "istanbul", "moscow", "mecca", "medina"]
)
async def test_every_day_of_a_year_is_in_order(place: str) -> None:
    on = date(2027, 1, 1)
    previous = await calculated(place, on - timedelta(days=1))
    while on.year == 2027:
        day = await calculated(place, on)
        moments = (
            day.fajr,
            day.sunrise,
            day.zuhr,
            day.asr,
            day.makruh,
            day.sunset,
            day.maghrib,
            day.maghrib_end,
            day.isha,
        )
        assert list(moments) == sorted(moments), on
        assert previous.isha < day.fajr, on
        assert all(moment.utcoffset() == timedelta(0) for moment in moments), on
        assert all(moment.second == 0 and moment.microsecond == 0 for moment in moments), on
        previous, on = day, on + timedelta(days=1)


async def test_any_place_can_be_calculated() -> None:
    """A place given by geolocation is not in the list."""
    near = Place("custom", "Моё место", "Europe/Istanbul", latitude=41.0082, longitude=28.9784)
    day = await calculated(near, date(2026, 12, 21))
    assert_close(day, "Europe/Istanbul", NAMES, "06:46 08:25 13:02 15:58 17:39 17:39 19:13")


async def test_where_the_sun_does_not_set_there_are_no_times() -> None:
    north = Place("custom", "Север", "Europe/Oslo", latitude=78.22, longitude=15.65)
    uow = cast(UnitOfWork, NoTimetable())
    assert await prayer_day(uow, north, date(2026, 6, 21)) is None
    assert await prayer_day(uow, north, date(2026, 12, 21)) is None


def test_coordinates_are_not_shown_in_a_place() -> None:
    """A geolocation must not reach the logs (ADR-042)."""
    near = Place("custom", "Моё место", "Asia/Dushanbe", latitude=38.5598, longitude=68.787)
    assert "38.5598" not in repr(near)
    assert "68.787" not in repr(near)
