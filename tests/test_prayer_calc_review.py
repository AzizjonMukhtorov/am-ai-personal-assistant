"""F-61, review: parts of the calculation from the sun that no test noticed when broken."""

from datetime import date, timedelta
from typing import cast
from zoneinfo import ZoneInfo

import pytest

from app.services.prayer.places import Place
from app.services.prayer.times import prayer_day
from app.services.uow import UnitOfWork
from tests.test_prayer_calc import NoTimetable, calculated

MURMANSK = Place("custom", "Мурманск", "Europe/Moscow", latitude=68.97, longitude=33.09)


# The clock of these islands is a day ahead of the sun over their longitude.
@pytest.mark.parametrize(
    ("timezone", "latitude", "longitude"),
    [("Pacific/Apia", -13.83, -171.77), ("Pacific/Kiritimati", 1.87, -157.4)],
)
@pytest.mark.parametrize("on", [date(2027, 1, 1), date(2027, 6, 21), date(2027, 12, 31)])
async def test_times_belong_to_the_local_date(
    timezone: str, latitude: float, longitude: float, on: date
) -> None:
    island = Place("custom", "Остров", timezone, latitude=latitude, longitude=longitude)
    day = await calculated(island, on)
    for moment in (day.fajr, day.sunrise, day.zuhr, day.asr, day.sunset, day.isha):
        assert moment.astimezone(ZoneInfo(timezone)).date() == on


# The `islamic-umalqura` calendar of ICU, read again for this test through `Intl` of Node.
@pytest.mark.parametrize(
    ("first", "last"),
    [
        ("2028-01-28", "2028-02-25"),
        ("2029-01-16", "2029-02-13"),
        ("2030-01-05", "2030-02-03"),
        ("2030-12-26", "2031-01-23"),  # the second one of 2030
        ("2031-12-16", "2032-01-13"),
        ("2032-12-04", "2033-01-02"),
        ("2033-11-23", "2033-12-22"),
        ("2034-11-12", "2034-12-11"),
        ("2035-11-01", "2035-11-30"),
        ("2036-10-21", "2036-11-18"),
        ("2037-10-10", "2037-11-08"),
        ("2038-09-30", "2038-10-28"),
        ("2039-09-19", "2039-10-18"),
        ("2040-09-08", "2040-10-06"),
        ("2041-08-28", "2041-09-26"),
        ("2042-08-17", "2042-09-15"),
        ("2043-08-06", "2043-09-04"),
        ("2044-07-26", "2044-08-23"),
        ("2045-07-16", "2045-08-13"),
        ("2046-07-05", "2046-08-03"),
        ("2047-06-25", "2047-07-23"),
        ("2048-06-13", "2048-07-12"),
        ("2049-06-02", "2049-07-01"),
        ("2050-05-22", "2050-06-20"),
    ],
)
async def test_isha_in_mecca_in_every_ramadan_ahead(first: str, last: str) -> None:
    begins, ends = date.fromisoformat(first), date.fromisoformat(last)
    one = timedelta(days=1)
    for on, minutes in ((begins - one, 90), (begins, 120), (ends, 120), (ends + one, 90)):
        day = await calculated("mecca", on)
        assert day.isha - day.maghrib == timedelta(minutes=minutes), on


async def test_order_when_the_day_or_the_night_is_very_short() -> None:
    """Murmansk around the polar night and the polar day."""
    shortest_day = shortest_night = timedelta(days=1)
    for number in range(365):
        on = date(2027, 1, 1) + timedelta(days=number)
        day = await prayer_day(cast(UnitOfWork, NoTimetable()), MURMANSK, on)
        if day is None:
            continue
        assert day.asr <= day.makruh <= day.sunset, on
        assert day.maghrib <= day.maghrib_end <= day.isha, on
        length = day.sunset - day.sunrise
        shortest_day = min(shortest_day, length)
        shortest_night = min(shortest_night, timedelta(days=1) - length)
    # The year does have such days, otherwise the checks above prove nothing.
    assert shortest_day < timedelta(hours=3)
    assert shortest_night < timedelta(hours=2)


async def test_no_times_when_the_sun_is_too_low_for_asr() -> None:
    """The sun does rise for two hours, but only by its edge: there is no shadow to measure."""
    uow = cast(UnitOfWork, NoTimetable())
    assert await prayer_day(uow, MURMANSK, date(2027, 1, 15)) is None
    assert await prayer_day(uow, MURMANSK, date(2027, 1, 16)) is not None
