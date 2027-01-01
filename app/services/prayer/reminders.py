"""The first reminder of a prayer (specification, 3.12).

Nothing is planned ahead. What is due is worked out from what is stored now, so a new place,
zone, jamaat, correction, pause or month of the table takes effect at once, and a restart
loses nothing. Only what was sent is stored, so that it does not come again (ADR-049).
"""

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from app.config import PRAYER_PRELIMINARY_MARGIN_MINUTES, PRAYER_REMINDER_LEAD_MINUTES
from app.services.prayer.marks import JUMA
from app.services.prayer.preferences import (
    PRAYERS,
    current_date,
    current_day,
    jamaat_times,
    paused_days,
    prayer_bounds,
)
from app.services.prayer.times import FRIDAY
from app.services.uow import UnitOfWork


@dataclass(frozen=True)
class PrayerReminder:
    """Moments are in UTC."""

    day: date  # the day of the prayers
    prayer: str  # of `PRAYERS`
    key: str  # of `JAMAAT_KEYS`: Juma for the Zuhr of a Friday
    start: datetime
    jamaat: datetime | None  # None also if it is not before the end of the prayer
    preliminary: bool


def _moment(reminder: PrayerReminder, end: datetime) -> datetime:
    """When the reminder is due."""
    key, start = reminder.key, reminder.start
    lead = timedelta(minutes=PRAYER_REMINDER_LEAD_MINUTES[key])
    if reminder.jamaat is not None:
        moment = reminder.jamaat - lead
    else:
        moment = start - lead if key == JUMA else start
    # A jamaat set when the prayer lasted longer may now be past its end.
    if moment >= end:
        moment = start
    if reminder.preliminary and key != JUMA:
        margin = timedelta(minutes=PRAYER_PRELIMINARY_MARGIN_MINUTES[reminder.prayer])
        moment = max(moment, start + margin)
    return moment


async def due_prayer_reminders(uow: UnitOfWork) -> list[PrayerReminder]:
    """The reminders whose moment has come and whose prayer is not over.

    None while the prayers are switched off, none of a paused day, of a muted or marked
    prayer, or one that was sent.
    """
    row = await uow.settings.row()
    if not row.prayer_enabled:
        return []
    now = uow.clock.now()
    today = await current_date(uow)
    # The next Fajr may be reminded of before its day begins.
    first, last = today, today + timedelta(days=1)
    done = await uow.prayer_reminders.sent(first, last)
    done |= {(mark.day, mark.prayer) for mark in await uow.prayer_marks.between(first, last)}
    paused = await paused_days(uow, first, last)
    due = []
    for day in (first, last):
        times = None if day in paused else await current_day(uow, day)
        if times is None:
            continue
        jamaat = await jamaat_times(uow, day)
        for prayer in PRAYERS:
            if prayer in row.prayer_muted or (day, prayer) in done:
                continue
            key = JUMA if prayer == "zuhr" and day.weekday() == FRIDAY else prayer
            bounds = await prayer_bounds(uow, day, key)
            if bounds is None:
                continue
            start, end = bounds
            reminder = PrayerReminder(day, prayer, key, start, jamaat[key], times.preliminary)
            if not _moment(reminder, end) <= now < end:
                continue
            # Waiting for such a jamaat would miss the prayer. The moment still counts from it.
            if reminder.jamaat is not None and reminder.jamaat >= end:
                reminder = replace(reminder, jamaat=None)
            due.append(reminder)
    return due


async def take_prayer_reminder(uow: UnitOfWork, day: date, prayer: str) -> PrayerReminder | None:
    """Note the reminder as sent if it is still due; commit once Telegram has taken it."""
    for reminder in await due_prayer_reminders(uow):
        if (reminder.day, reminder.prayer) == (day, prayer):
            claimed = await uow.prayer_reminders.claim(day, prayer, uow.clock.now())
            return reminder if claimed else None
    return None


async def note_prayer_message(uow: UnitOfWork, day: date, prayer: str, message_id: int) -> None:
    await uow.prayer_reminders.set_message(day, prayer, message_id)
