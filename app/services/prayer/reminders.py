"""The two reminders of a prayer (specification, 3.12).

Nothing is planned ahead. What is due is worked out from what is stored now, so a new place,
zone, jamaat, correction, pause or month of the table takes effect at once, and a restart
loses nothing. Only what was sent is stored, so that it does not come again (ADR-049).

The first comes before the jamaat, the second near the end of the time while the prayer is not
marked. If the moment of the second has come when the first is still to be sent, one message
stands for both: the second never comes before the first or together with it (ADR-050).
"""

from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta

from app.config import (
    PRAYER_PRELIMINARY_MARGIN_MINUTES,
    PRAYER_REMINDER_LEAD_MINUTES,
    PRAYER_SECOND_BEFORE_MINUTES,
    PRAYER_SECOND_ISHA_AFTER_MINUTES,
    PRAYER_SECOND_ISHA_LATEST,
)
from app.services.prayer.marks import JUMA, streak
from app.services.prayer.preferences import (
    PRAYERS,
    current_date,
    current_day,
    jamaat_times,
    lock_settings,
    paused_days,
    place_zone,
    prayer_bounds,
)
from app.services.prayer.times import FRIDAY, PrayerDay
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
    # What the message is for: the first reminder, the second, or one that stands for both.
    first: bool = True
    second: bool = False
    streak: int = 0  # days, named by the second
    first_message_id: int | None = None  # of a first sent before: its buttons are to go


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


async def _second_moment(
    uow: UnitOfWork, times: PrayerDay, key: str, start: datetime
) -> datetime | None:
    """When the second reminder is due by the table of the specification; None: there is none."""
    if key == "isha":
        at = datetime.combine(times.on, PRAYER_SECOND_ISHA_LATEST, await place_zone(uow))
        latest = at.astimezone(UTC)
        if start > latest:
            return None
        return min(start + timedelta(minutes=PRAYER_SECOND_ISHA_AFTER_MINUTES), latest)
    ends = {
        "fajr": times.sunrise,
        "zuhr": times.asr,
        "juma": times.asr,
        "asr": times.makruh,
        "maghrib": times.maghrib_end,
    }
    return ends[key] - timedelta(minutes=PRAYER_SECOND_BEFORE_MINUTES[key])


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
    sent = await uow.prayer_reminders.sent(first, last)
    marked = {(mark.day, mark.prayer) for mark in await uow.prayer_marks.between(first, last)}
    paused = await paused_days(uow, first, last)
    due = []
    for day in (first, last):
        times = None if day in paused else await current_day(uow, day)
        if times is None:
            continue
        jamaat = await jamaat_times(uow, day)
        for prayer in PRAYERS:
            if prayer in row.prayer_muted or (day, prayer) in marked:
                continue
            before = sent.get((day, prayer))
            if before is not None and before.second:
                continue
            key = JUMA if prayer == "zuhr" and day.weekday() == FRIDAY else prayer
            bounds = await prayer_bounds(uow, day, key)
            if bounds is None:
                continue
            start, end = bounds
            reminder = PrayerReminder(day, prayer, key, start, jamaat[key], times.preliminary)
            second_at = await _second_moment(uow, times, key, start)
            second = second_at is not None and second_at <= now
            if before is None:
                if not _moment(reminder, end) <= now < end:
                    continue
            # Alone it must not come before the prayer does: it says it is not marked.
            elif not (second and start <= now < end):
                continue
            # Waiting for such a jamaat would miss the prayer. The moment still counts from it.
            if reminder.jamaat is not None and reminder.jamaat >= end:
                reminder = replace(reminder, jamaat=None)
            if second:
                reminder = replace(reminder, second=True, streak=await streak(uow))
            if before is not None:
                reminder = replace(reminder, first=False, first_message_id=before.message_id)
            due.append(reminder)
    return due


async def take_prayer_reminder(uow: UnitOfWork, day: date, prayer: str) -> PrayerReminder | None:
    """Note the reminder as sent if it is still due; commit once Telegram has taken it."""
    for reminder in await due_prayer_reminders(uow):
        if (reminder.day, reminder.prayer) != (day, prayer):
            continue
        repository, now = uow.prayer_reminders, uow.clock.now()
        if reminder.first:
            claimed = await repository.claim(day, prayer, now, both=reminder.second)
        else:
            claimed = await repository.claim_second(day, prayer, now)
        return reminder if claimed else None
    return None


async def note_prayer_message(uow: UnitOfWork, day: date, prayer: str, message_id: int) -> None:
    """The message of a first reminder."""
    await uow.prayer_reminders.set_message(day, prayer, message_id)


async def hold_unmarked(uow: UnitOfWork, day: date, prayer: str) -> bool:
    """False if the prayer is marked; if not, no mark is made until the unit of work ends."""
    await lock_settings(uow)
    return await uow.prayer_marks.get(day, prayer) is None
