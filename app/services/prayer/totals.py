"""The prayers in the morning briefing and in the reports (F-68).

Yesterday and the last day of a week go by the calendar of the place and not by Fajr: a briefing
before Fajr is about the day whose Isha may still be read. So every day is told about once,
even while Fajr moves over the time of the message from one morning to the next.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.services.dates import user_timezone
from app.services.prayer.marks import DaySummary, PeriodSummary, day_summary, period_summary, streak
from app.services.prayer.preferences import place_zone
from app.services.uow import UnitOfWork

WEEK_DAYS = 7


@dataclass(frozen=True)
class PrayersYesterday:
    summary: DaySummary
    # False: on the owner's own calendar the day is not yesterday, the place is in another zone.
    owners_yesterday: bool


@dataclass(frozen=True)
class PrayerTotals:
    summary: PeriodSummary
    streak: int | None = None  # as it is now; None: the report does not tell it


async def prayers_yesterday(uow: UnitOfWork) -> PrayersYesterday | None:
    """Yesterday at the owner's place; None if it is not counted or the prayers are off."""
    if not (await uow.settings.row()).prayer_enabled:
        return None
    now = uow.clock.now()
    day = await _day_before(uow, now)
    summary = await day_summary(uow, day)
    if not summary.counted:
        return None
    own = now.astimezone(await user_timezone(uow)).date() - timedelta(days=1)
    return PrayersYesterday(summary, owners_yesterday=day == own)


async def week_totals(uow: UnitOfWork, until: datetime) -> PrayerTotals | None:
    """The seven days before the one `until` is in; None if none of them is counted.

    The day of the report is not over, so it goes into the next week.
    """
    if not (await uow.settings.row()).prayer_enabled:
        return None
    last = await _day_before(uow, until)
    summary = await period_summary(uow, last - timedelta(days=WEEK_DAYS - 1), last)
    return PrayerTotals(summary, await streak(uow)) if summary.days else None


async def month_totals(uow: UnitOfWork, first: date, last: date) -> PrayerTotals | None:
    """The days of a month; None if none of them is counted."""
    summary = await period_summary(uow, first, last)
    return PrayerTotals(summary) if summary.days else None


async def _day_before(uow: UnitOfWork, moment: datetime) -> date:
    return moment.astimezone(await place_zone(uow)).date() - timedelta(days=1)
