"""How long it is until a prayer begins (specification, 3.12). Only reads.

The minutes are counted here, never by the model. They run to the start of the prayer, with
the owner's corrections, not to the jamaat.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.services.dates import user_timezone
from app.services.errors import InvalidInput, PrayersDisabled
from app.services.prayer.marks import JUMA
from app.services.prayer.preferences import (
    JAMAAT_KEYS,
    current_day,
    prayer_bounds,
    prayer_place,
)
from app.services.prayer.times import FRIDAY
from app.services.uow import UnitOfWork

DAYS_AHEAD = 8  # far enough for the next Juma


@dataclass(frozen=True)
class PrayerStart:
    day: date  # of the prayers
    key: str  # of `JAMAAT_KEYS`: Juma for the Zuhr of a Friday
    at: datetime  # in UTC
    preliminary: bool


@dataclass(frozen=True)
class PrayerWait:
    prayer: str  # as asked
    now: datetime
    # The one of today if it has begun, or one that still goes on after midnight.
    begun: PrayerStart | None
    following: PrayerStart | None  # None: there are no times for its day
    place_name: str
    place_timezone: str
    user_timezone: str

    @property
    def minutes(self) -> int | None:
        """Until the next start, as the clock shows it: a minute begun counts whole."""
        if self.following is None:
            return None
        return -((self.now - self.following.at) // timedelta(minutes=1))


async def time_to_prayer(uow: UnitOfWork, prayer: str) -> PrayerWait:
    """The next start of a prayer. Zuhr is Juma on a Friday; Juma is looked for on Fridays."""
    if prayer not in JAMAAT_KEYS:
        raise InvalidInput("unknown prayer")
    if not (await uow.settings.row()).prayer_enabled:
        raise PrayersDisabled("the prayers are switched off")
    place = await prayer_place(uow)
    zone = ZoneInfo(place.timezone)
    now = uow.clock.now()
    today = now.astimezone(zone).date()
    begun = following = None
    # From yesterday: its Isha goes on after midnight, and in the north may begin then.
    for number in range(-1, DAYS_AHEAD + 1):
        day = today + timedelta(days=number)
        friday = day.weekday() == FRIDAY
        if prayer == JUMA and not friday:
            continue
        key = JUMA if prayer == "zuhr" and friday else prayer
        times = await current_day(uow, day)
        bounds = await prayer_bounds(uow, day, key)
        if times is None or bounds is None:
            if day < today:
                continue
            break  # a later day would be named as if this one had no such prayer
        start = PrayerStart(day, key, bounds[0], times.preliminary)
        if start.at > now:
            following = start
            break
        if now < bounds[1] or start.at.astimezone(zone).date() == today:
            begun = start
    return PrayerWait(
        prayer=prayer,
        now=now,
        begun=begun,
        following=following,
        place_name=place.name,
        place_timezone=place.timezone,
        user_timezone=(await user_timezone(uow)).key,
    )
