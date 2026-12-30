"""The bounds of the prayers of a day at a place.

Reminders and counting ask only `prayer_day`, wherever the times come from (ADR-042). So far
every place is in the official table; calculation for other places comes with F-61.
"""

import calendar
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.services.prayer.places import Place
from app.services.uow import UnitOfWork


@dataclass(frozen=True)
class PrayerDay:
    """Moments in UTC. Isha lasts until the Fajr of the next day."""

    on: date  # the date at the place
    fajr: datetime
    sunrise: datetime
    zuhr: datetime
    asr: datetime
    makruh: datetime
    sunset: datetime
    maghrib: datetime
    maghrib_end: datetime
    isha: datetime
    # Taken from the same day of last year: the month is not published yet.
    preliminary: bool = False


def _year_before(day: date) -> date:
    if day.month == 2 and day.day == 29 and not calendar.isleap(day.year - 1):
        return date(day.year - 1, 2, 28)
    return day.replace(year=day.year - 1)


async def prayer_day(uow: UnitOfWork, place: Place, on: date) -> PrayerDay | None:
    """None if the table has neither the day nor the same day of last year."""
    row = await uow.prayer_table.get(on)
    preliminary = row is None
    if row is None:
        row = await uow.prayer_table.get(_year_before(on))
    if row is None:
        return None
    zone = ZoneInfo(place.timezone)
    shift = timedelta(minutes=place.table_shift_minutes)

    def moment(clock: time) -> datetime:
        return (datetime.combine(on, clock, zone) + shift).astimezone(UTC)

    return PrayerDay(
        on=on,
        fajr=moment(row.fajr),
        sunrise=moment(row.sunrise),
        zuhr=moment(row.zuhr),
        asr=moment(row.asr),
        makruh=moment(row.makruh),
        sunset=moment(row.sunset),
        maghrib=moment(row.maghrib),
        maghrib_end=moment(row.maghrib_end),
        isha=moment(row.isha),
        preliminary=preliminary,
    )
