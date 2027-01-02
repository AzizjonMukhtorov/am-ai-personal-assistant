"""The day of the prayers as `/namaz` shows it: the times, the marks, the count, the streak."""

from dataclasses import dataclass
from datetime import date, datetime

from app.db.models import MarkStatus
from app.services.dates import user_timezone
from app.services.errors import PrayersDisabled
from app.services.prayer.marks import JUMA, DaySummary, day_summary, streak
from app.services.prayer.preferences import (
    PRAYERS,
    counted_from,
    current_date,
    current_day,
    jamaat_times,
    prayer_bounds,
    prayer_place,
)
from app.services.uow import UnitOfWork


@dataclass(frozen=True)
class PrayerLine:
    prayer: str  # of `PRAYERS`
    key: str  # of `JAMAAT_KEYS`: Juma for the Zuhr of a Friday
    start: datetime | None  # in UTC; None: the day has no times
    jamaat: datetime | None  # None also if it is not before the end of the prayer
    status: MarkStatus | None
    begun: bool  # it can be marked


@dataclass(frozen=True)
class PrayerToday:
    summary: DaySummary
    lines: tuple[PrayerLine, ...]
    streak: int
    place_name: str
    place_timezone: str
    user_timezone: str
    has_times: bool
    preliminary: bool
    current: bool  # the day is the one going on
    count_from: date | None  # the first day counted, if it is after this one


async def prayers_today(uow: UnitOfWork, on: date | None = None) -> PrayerToday:
    """The day of the prayers, the one going on at the owner's place if not named."""
    if not (await uow.settings.row()).prayer_enabled:
        raise PrayersDisabled("the prayers are switched off")
    going_on = await current_date(uow)
    day = going_on if on is None else on
    summary = await day_summary(uow, day)
    times = await current_day(uow, day)
    jamaat = await jamaat_times(uow, day)
    now = uow.clock.now()
    lines = []
    for prayer in PRAYERS:
        key = JUMA if prayer == "zuhr" and summary.juma else prayer
        bounds = await prayer_bounds(uow, day, key)
        at = jamaat[key]
        # Waiting for such a jamaat would miss the prayer, as in the reminder.
        if bounds is not None and at is not None and at >= bounds[1]:
            at = None
        lines.append(
            PrayerLine(
                prayer=prayer,
                key=key,
                start=None if bounds is None else bounds[0],
                jamaat=at,
                status=summary.marks[prayer],
                begun=bounds is None or bounds[0] <= now,
            )
        )
    place = await prayer_place(uow)
    start = await counted_from(uow)
    return PrayerToday(
        summary=summary,
        lines=tuple(lines),
        streak=await streak(uow),
        place_name=place.name,
        place_timezone=place.timezone,
        user_timezone=(await user_timezone(uow)).key,
        has_times=times is not None,
        preliminary=times is not None and times.preliminary,
        current=day == going_on,
        count_from=start if start is not None and day < start else None,
    )
