"""Marks of the prayers, the count of a day and of a period, the streak (specification, 3.12).

Only the marks are stored; the count and the streak are worked out from them (ADR-042). A day
runs from Fajr to Fajr and is named by the date of its Fajr. Juma is the Zuhr of a Friday:
it is marked and stored as `zuhr`. Buttons, reminders, `/namaz` and the phrases of the AI
all come here, so every argument is checked.

Whether a mark is on time or qaza is settled when it is made, by the times of the place the
owner is at then; a later change of place leaves the days past as they are.
"""

from dataclasses import dataclass
from datetime import date, timedelta

from app.config import PRAYER_MARK_DAYS
from app.db.models import MarkStatus, PrayerMark
from app.services.errors import (
    InvalidInput,
    JumaNotFriday,
    PrayerNotStarted,
    PrayersDisabled,
    TooOldToMark,
)
from app.services.prayer.preferences import (
    PRAYERS,
    counted_from,
    current_date,
    lock_settings,
    paused_days,
    prayer_bounds,
)
from app.services.prayer.times import FRIDAY
from app.services.uow import UnitOfWork

JUMA = "juma"


@dataclass(frozen=True)
class DaySummary:
    on: date
    marks: dict[str, MarkStatus | None]  # by `PRAYERS`; None: not marked
    juma: bool  # the day is a Friday: its `zuhr` is called Juma
    # The day goes into the streak and the periods: not before the count began, not paused,
    # not to come.
    counted: bool
    paused: bool

    @property
    def missed(self) -> list[str]:
        """The prayers not marked, in their order."""
        return [prayer for prayer, status in self.marks.items() if status is None]

    def key(self, prayer: str) -> str:
        """The name a prayer of the day goes by: Juma for the Zuhr of a Friday."""
        return JUMA if self.juma and prayer == "zuhr" else prayer

    @property
    def count(self) -> int:
        """The N of «N из 5»."""
        return self.on_time + self.qaza

    @property
    def on_time(self) -> int:
        return list(self.marks.values()).count(MarkStatus.ON_TIME)

    @property
    def qaza(self) -> int:
        return list(self.marks.values()).count(MarkStatus.QAZA)


@dataclass(frozen=True)
class PeriodSummary:
    """The counted days between `first` and `last`, as asked."""

    first: date
    last: date
    days: int
    count: int
    on_time: int
    qaza: int

    @property
    def total(self) -> int:
        return self.days * len(PRAYERS)


@dataclass(frozen=True)
class MarkResult:
    prayer: str  # of `PRAYERS`
    status: MarkStatus | None  # None: not marked
    changed: bool  # False: it was like this already
    day: DaySummary


async def _checked(
    uow: UnitOfWork, prayer: str, on: date | None
) -> tuple[str, date, date, PrayerMark | None]:
    """The prayer, its day, the current one and the mark, if it may be touched at all.

    A mark that is there may be touched even if its day is still to come by the times of now:
    the place or a correction was changed after it was made.
    Locks the settings row, so that two presses at once go one after the other.
    """
    row = await lock_settings(uow)
    if not row.prayer_enabled:
        raise PrayersDisabled("the prayers are switched off")
    today = await current_date(uow)
    on = today if on is None else on
    if prayer == JUMA:
        if on.weekday() != FRIDAY:
            raise JumaNotFriday("Juma is on a Friday only")
        prayer = "zuhr"
    if prayer not in PRAYERS:
        raise InvalidInput("unknown prayer")
    if (today - on).days > PRAYER_MARK_DAYS:
        raise TooOldToMark("the day is too far back")
    mark = await uow.prayer_marks.get(on, prayer)
    if mark is None and on > today:
        raise PrayerNotStarted("the day has not come")
    return prayer, on, today, mark


async def mark_prayer(
    uow: UnitOfWork, prayer: str, on: date | None = None, status: str | None = None
) -> MarkResult:
    """Mark a prayer as read; `on` is its day, the current one if not named.

    Without a `status` the mark is on time or qaza by the moment it is made, and a mark that
    is already there stays as it is. A `status` also corrects such a mark.
    """
    chosen = None
    if status is not None:
        if status not in MarkStatus:
            raise InvalidInput("unknown status")
        chosen = MarkStatus(status)
    prayer, on, today, mark = await _checked(uow, prayer, on)
    changed = mark is None
    if mark is None:
        now = uow.clock.now()
        # None when the day has no times: then its start and end cannot be checked.
        bounds = await prayer_bounds(uow, on, prayer)
        if bounds and now < bounds[0]:
            raise PrayerNotStarted("the time of the prayer has not come")
        if chosen is None:
            in_time = now < bounds[1] if bounds else on == today
            chosen = MarkStatus.ON_TIME if in_time else MarkStatus.QAZA
        await uow.prayer_marks.add(PrayerMark(day=on, prayer=prayer, status=chosen, marked_at=now))
    elif chosen is not None and mark.status != chosen:
        mark.status = chosen
        changed = True
        await uow.session.flush()
    summary = await _summary(uow, on, today)
    return MarkResult(prayer, summary.marks[prayer], changed, summary)


async def mark_missed(uow: UnitOfWork, prayer: str, status: str, on: date) -> MarkResult:
    """Mark a prayer that is not marked; a mark made since is left as it is."""
    _, day, today, mark = await _checked(uow, prayer, on)
    if mark is not None:
        return MarkResult(
            mark.prayer, MarkStatus(mark.status), False, await _summary(uow, day, today)
        )
    return await mark_prayer(uow, prayer, day, status)


async def correct_mark(
    uow: UnitOfWork, prayer: str, status: str, on: date | None = None
) -> MarkResult:
    """Change the status of a mark that is there; nothing happens if there is none."""
    _, day, today, mark = await _checked(uow, prayer, on)
    if mark is None:
        return MarkResult(prayer, None, False, await _summary(uow, day, today))
    return await mark_prayer(uow, prayer, day, status)


async def unmark_prayer(uow: UnitOfWork, prayer: str, on: date | None = None) -> MarkResult:
    """Take a mark back; nothing happens if there is none."""
    prayer, on, today, mark = await _checked(uow, prayer, on)
    if mark is not None:
        await uow.prayer_marks.delete(mark)
    return MarkResult(prayer, None, mark is not None, await _summary(uow, on, today))


async def _summary(uow: UnitOfWork, on: date, today: date) -> DaySummary:
    stored = {
        mark.prayer: MarkStatus(mark.status) for mark in await uow.prayer_marks.between(on, on)
    }
    start = await counted_from(uow)
    paused = bool(await paused_days(uow, on, on))
    return DaySummary(
        on=on,
        marks={prayer: stored.get(prayer) for prayer in PRAYERS},
        juma=on.weekday() == FRIDAY,
        counted=start is not None and start <= on <= today and not paused,
        paused=paused,
    )


async def day_summary(uow: UnitOfWork, on: date | None = None) -> DaySummary:
    """The marks of a day, of the current one if not named."""
    today = await current_date(uow)
    return await _summary(uow, today if on is None else on, today)


async def period_summary(uow: UnitOfWork, first: date, last: date) -> PeriodSummary:
    """The figures of the counted days from `first` to `last`, the current one included."""
    start = await counted_from(uow)
    days: set[date] = set()
    if start is not None:
        since, until = max(first, start), min(last, await current_date(uow))
        days = {since + timedelta(days=n) for n in range((until - since).days + 1)}
        days -= await paused_days(uow, since, until)
    marks = [
        mark.status for mark in await uow.prayer_marks.between(first, last) if mark.day in days
    ]
    return PeriodSummary(
        first=first,
        last=last,
        days=len(days),
        count=len(marks),
        on_time=marks.count(MarkStatus.ON_TIME),
        qaza=marks.count(MarkStatus.QAZA),
    )


async def streak(uow: UnitOfWork) -> int:
    """Days in a row with all five; paused days are stepped over.

    The current day adds to it when it is full and does not break it while it is not over.
    """
    start = await counted_from(uow)
    if start is None:
        return 0
    today = await current_date(uow)
    full = await uow.prayer_marks.days_with(len(PRAYERS), start, today)
    paused = await paused_days(uow, start, today)
    found = 0
    day = today
    while day >= start:
        if day not in paused:
            if day in full:
                found += 1
            elif day != today:
                break
        day -= timedelta(days=1)
    return found
