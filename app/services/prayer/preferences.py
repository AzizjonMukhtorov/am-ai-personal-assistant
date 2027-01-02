"""The owner's settings of the prayers: place, jamaat, corrections, reminders, pause.

Changes are made to the current place. Every change locks the settings row first, so that
two presses at once do not count from the same old value. Coordinates of a geolocation are
kept in the database only: no message of an error here holds them.
"""

import math
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.config import (
    PRAYER_CORRECTION_MAX_MINUTES,
    PRAYER_DEFAULT_JAMAAT,
    PRAYER_PAUSE_DAYS,
    PRAYER_SAME_PLACE_KM,
)
from app.db.models import UserSettings
from app.services.dates import user_timezone
from app.services.errors import (
    InvalidInput,
    JamaatOutOfBounds,
    MaghribBeforeSunset,
    NoPrayerTimes,
    NotFound,
)
from app.services.prayer.places import GEO_PREFIX, PLACES, Place
from app.services.prayer.times import PrayerDay, jamaat_date, prayer_day
from app.services.prayer.zone_change import keep_jamaat
from app.services.results import Result
from app.services.settings.service import SAVED, UpdateSettingsData, update_settings
from app.services.uow import UnitOfWork

PRAYERS = ("fajr", "zuhr", "asr", "maghrib", "isha")
# Juma is the Zuhr of a Friday and has a jamaat of its own.
JAMAAT_KEYS = ("fajr", "zuhr", "juma", "asr", "maghrib", "isha")
# Their jamaat is a time of the clock, the others' is an offset from the start.
FIXED_TIME = frozenset({"zuhr", "juma"})
GEO_NAME = "Своя точка"


@dataclass(frozen=True)
class PrayerView:
    """The settings of the prayers and what they give today. Moments are in UTC."""

    enabled: bool
    enabled_at: datetime | None
    place_key: str
    place_name: str
    place_timezone: str | None  # None: a point whose zone is not chosen yet
    user_timezone: str
    on: date  # today at the place
    day: PrayerDay | None  # corrected
    # By `JAMAAT_KEYS`; Juma is of the coming Friday. None: not set, or no times.
    jamaat: dict[str, datetime | None]
    starts: dict[str, datetime | None]
    ends: dict[str, datetime | None]
    corrections: dict[str, int]
    muted: tuple[str, ...]
    paused_until: date | None  # the pause may begin only tomorrow, see `open_pauses`

    @property
    def zone_to_offer(self) -> str | None:
        """The zone of the place if the owner's is another one."""
        return None if self.place_timezone == self.user_timezone else self.place_timezone


@dataclass(frozen=True)
class JamaatSaved:
    """A jamaat changed by a phrase and the settings after it."""

    key: str  # of `JAMAAT_KEYS`
    view: PrayerView


@dataclass(frozen=True)
class _Current:
    row: UserSettings
    place: Place
    zone_chosen: bool
    today: date


def is_geo(place_key: str) -> bool:
    return place_key.startswith(GEO_PREFIX)


async def _current(uow: UnitOfWork, *, lock: bool = False) -> _Current:
    row = await (lock_settings(uow) if lock else uow.settings.row())
    place = PLACES.get(row.prayer_place)
    zone_chosen = True
    if place is None:
        point = await uow.prayer.place(int(row.prayer_place.removeprefix(GEO_PREFIX)))
        if point is None:
            raise NotFound("prayer place")
        zone_chosen = point.timezone is not None
        place = Place(
            row.prayer_place,
            GEO_NAME,
            point.timezone or row.timezone,
            latitude=point.latitude,
            longitude=point.longitude,
        )
    today = uow.clock.now().astimezone(ZoneInfo(place.timezone)).date()
    return _Current(row, place, zone_chosen, today)


def _earliest_maghrib(day: PrayerDay) -> datetime:
    """No correction moves Maghrib before this. The table has it before its sunset at times."""
    return min(day.sunset, day.maghrib)


async def _day(uow: UnitOfWork, place: Place, on: date) -> PrayerDay | None:
    """`prayer_day` with the owner's corrections of the place."""
    day = await prayer_day(uow, place, on)
    if day is None:
        return None
    corrections = await uow.prayer.corrections(place.key)
    changes = {
        prayer: getattr(day, prayer) + timedelta(minutes=minutes)
        for prayer, minutes in corrections.items()
        if minutes
    }
    if "maghrib" in changes:
        changes["maghrib"] = max(changes["maghrib"], _earliest_maghrib(day))
        changes["maghrib_end"] = day.maghrib_end + (changes["maghrib"] - day.maghrib)
    corrected = replace(day, **changes)
    return replace(corrected, maghrib_end=min(corrected.maghrib_end, corrected.isha))


async def prayer_place(uow: UnitOfWork) -> Place:
    """The owner's place. A point without a zone of its own is on the owner's clocks."""
    return (await _current(uow)).place


async def place_zone(uow: UnitOfWork) -> ZoneInfo:
    """The zone of the clocks of the owner's place."""
    return ZoneInfo((await _current(uow)).place.timezone)


async def current_day(uow: UnitOfWork, on: date) -> PrayerDay | None:
    """The bounds of a day at the owner's place, corrected."""
    return await _day(uow, (await _current(uow)).place, on)


def _expected_fajr(day: PrayerDay) -> datetime:
    """The Fajr after the day when the next one has no times."""
    return day.fajr + timedelta(days=1)


async def _date_at(uow: UnitOfWork, place: Place, moment: datetime) -> date:
    """The day of the prayers the moment is in: from its Fajr to the next one.

    With no times for the date the day before lasts as its Isha does. With none for that day
    either there is no Fajr to go by, so it is the date at the place.
    """
    today = moment.astimezone(ZoneInfo(place.timezone)).date()
    # Far in the north Fajr may be calculated before midnight.
    following = await _day(uow, place, today + timedelta(days=1))
    if following and moment >= following.fajr:
        return following.on
    day = await _day(uow, place, today)
    if day:
        fajr = day.fajr
    else:
        before = await _day(uow, place, today - timedelta(days=1))
        if before is None:
            return today
        fajr = _expected_fajr(before)
    return today if moment >= fajr else today - timedelta(days=1)


async def current_date(uow: UnitOfWork) -> date:
    """The day of the prayers that is going on at the owner's place."""
    return await _date_at(uow, (await _current(uow)).place, uow.clock.now())


async def counted_from(uow: UnitOfWork) -> date | None:
    """The first day that is counted; None while the prayers are switched off."""
    row = await uow.settings.row()
    if not row.prayer_enabled or row.prayer_enabled_at is None:
        return None
    if row.prayer_counted_from is not None:
        return row.prayer_counted_from
    # Switched on before the day was stored; `lock_settings` stores it at the first change.
    place = (await _current(uow)).place
    return await _date_at(uow, place, row.prayer_enabled_at) + timedelta(days=1)


async def lock_settings(uow: UnitOfWork) -> UserSettings:
    """The settings row, locked for a change of the prayers or of a mark.

    The first counted day is stored if it was not yet: worked out after a change of the place
    or of a correction, it could be another one.
    """
    row = await uow.settings.lock()
    if row.prayer_counted_from is None:
        row.prayer_counted_from = await counted_from(uow)
        await uow.session.flush()
    return row


def _start(day: PrayerDay, key: str) -> datetime:
    moment: datetime = getattr(day, "zuhr" if key == "juma" else key)
    return moment


async def _bounds(uow: UnitOfWork, place: Place, day: PrayerDay, key: str) -> datetime:
    """When the prayer is over."""
    if key == "isha":
        following = await _day(uow, place, day.on + timedelta(days=1))
        return following.fajr if following else _expected_fajr(day)
    ends = {
        "fajr": day.sunrise,
        "zuhr": day.asr,
        "juma": day.asr,
        "asr": day.sunset,
        "maghrib": day.isha,
    }
    return ends[key]


async def prayer_bounds(uow: UnitOfWork, on: date, key: str) -> tuple[datetime, datetime] | None:
    """When the prayer of the day begins and is over at the owner's place; None: no times."""
    place = (await _current(uow)).place
    day = await _day(uow, place, on)
    if day is None:
        return None
    return _start(day, key), await _bounds(uow, place, day, key)


async def _rules(uow: UnitOfWork, place: Place) -> dict[str, int | time | None]:
    """Offset in minutes or time of the clock by prayer; None: no jamaat."""
    rules: dict[str, int | time | None] = dict.fromkeys(JAMAAT_KEYS)
    rules.update(PRAYER_DEFAULT_JAMAAT.get(place.key, {}))
    for prayer, row in (await uow.prayer.jamaat(place.key)).items():
        rules[prayer] = row.at_time if row.at_time is not None else row.offset_minutes
    return rules


def _moment(
    rule: int | time | None, day: PrayerDay | None, key: str, zone: ZoneInfo
) -> datetime | None:
    """A time of the clock gives way to the start of the prayer on the days it is later."""
    if rule is None or day is None:
        return None
    if isinstance(rule, time):
        return max(datetime.combine(day.on, rule, zone).astimezone(UTC), _start(day, key))
    return _start(day, key) + timedelta(minutes=rule)


async def jamaat_times(uow: UnitOfWork, on: date) -> dict[str, datetime | None]:
    """The jamaat of the day at the owner's place, by `JAMAAT_KEYS`; None: there is none."""
    place = (await _current(uow)).place
    day = await _day(uow, place, on)
    rules = await _rules(uow, place)
    zone = ZoneInfo(place.timezone)
    return {key: _moment(rules[key], day, key, zone) for key in JAMAAT_KEYS}


async def prayer_view(uow: UnitOfWork) -> PrayerView:
    current = await _current(uow)
    place, today, row = current.place, current.today, current.row
    zone = ZoneInfo(place.timezone)
    day = await _day(uow, place, today)
    friday = jamaat_date("juma", today)
    juma_day = day if friday == today else await _day(uow, place, friday)
    rules = await _rules(uow, place)
    jamaat: dict[str, datetime | None] = {}
    starts: dict[str, datetime | None] = {}
    ends: dict[str, datetime | None] = {}
    for key in JAMAAT_KEYS:
        of = juma_day if key == "juma" else day
        jamaat[key] = _moment(rules[key], of, key, zone)
        starts[key] = _start(of, key) if of else None
        ends[key] = await _bounds(uow, place, of, key) if of else None
    corrections = await uow.prayer.corrections(place.key)
    pauses = await uow.prayer.open_pauses(today)
    return PrayerView(
        enabled=row.prayer_enabled,
        enabled_at=row.prayer_enabled_at,
        place_key=place.key,
        place_name=place.name,
        place_timezone=place.timezone if current.zone_chosen else None,
        user_timezone=row.timezone,
        on=today,
        day=day,
        jamaat=jamaat,
        starts=starts,
        ends=ends,
        corrections={prayer: corrections.get(prayer, 0) for prayer in PRAYERS},
        muted=tuple(prayer for prayer in PRAYERS if prayer in row.prayer_muted),
        paused_until=pauses[0].to_day if pauses else None,
    )


async def set_enabled(uow: UnitOfWork, enabled: bool) -> Result:
    row = await lock_settings(uow)
    if enabled and not row.prayer_enabled:
        row.prayer_enabled_at = uow.clock.now()
        row.prayer_counted_from = await current_date(uow) + timedelta(days=1)
    row.prayer_enabled = enabled
    await uow.session.flush()
    return _saved()


async def set_city(uow: UnitOfWork, key: str) -> Result:
    """Choose a place of the list. The owner's time zone is not touched."""
    if key not in PLACES:
        raise InvalidInput("unknown place")
    row = await lock_settings(uow)
    row.prayer_place = key
    await uow.session.flush()
    return _saved()


def _distance_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Good enough for points a few kilometres apart."""
    north = a[0] - b[0]
    east = ((a[1] - b[1] + 180) % 360 - 180) * math.cos(math.radians((a[0] + b[0]) / 2))
    return math.hypot(north, east) * 111.2


async def set_location(uow: UnitOfWork, latitude: float, longitude: float) -> int:
    """Make the point the place of the prayers; returns its ID.

    The owner's time zone is not touched.
    """
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):  # NaN fails too
        raise InvalidInput("coordinates are out of range")
    # About a hundred metres: the times need no more.
    point = (round(latitude, 3), round(longitude, 3))
    row = await lock_settings(uow)
    near = [
        (distance, place.id, place)
        for place in await uow.prayer.places()
        if (distance := _distance_km(point, (place.latitude, place.longitude)))
        <= PRAYER_SAME_PLACE_KM
    ]
    if near:
        place = min(near, key=lambda found: found[:2])[2]
        place.latitude, place.longitude = point
    else:
        place = await uow.prayer.add_place(*point)
    row.prayer_place = f"{GEO_PREFIX}{place.id}"
    await uow.session.flush()
    return place.id


async def set_place_zone(uow: UnitOfWork, place_id: int, zone: str) -> Result:
    """The zone of a point, chosen by the owner; the owner's own time moves to it too.

    The jamaat stays at the same moments.
    """
    await lock_settings(uow)
    point = await uow.prayer.place(place_id)
    if point is None:
        raise NotFound("prayer place")
    # Without a zone of its own the point follows the owner's, and `update_settings` keeps
    # its jamaat.
    await update_settings(uow, UpdateSettingsData(timezone=zone))
    if point.timezone is not None:
        key = f"{GEO_PREFIX}{point.id}"
        await keep_jamaat(uow, key, ZoneInfo(point.timezone), ZoneInfo(zone))
    point.timezone = zone
    await uow.session.flush()
    return _saved()


async def _jamaat_day(uow: UnitOfWork, current: _Current, key: str) -> PrayerDay:
    if key not in JAMAAT_KEYS:
        raise InvalidInput("unknown prayer")
    day = await _day(uow, current.place, jamaat_date(key, current.today))
    if day is None:
        raise NoPrayerTimes("no prayer times for the day")
    return day


async def _store_jamaat(
    uow: UnitOfWork, place: Place, day: PrayerDay, key: str, moment: datetime
) -> Result:
    start = _start(day, key)
    if not start <= moment < await _bounds(uow, place, day, key):
        raise JamaatOutOfBounds("jamaat outside the time of the prayer")
    if key in FIXED_TIME:
        at = moment.astimezone(ZoneInfo(place.timezone)).time()
        await uow.prayer.set_jamaat(place.key, key, at=at)
    else:
        offset = (moment - start) // timedelta(minutes=1)
        await uow.prayer.set_jamaat(place.key, key, offset=offset)
    return _saved()


async def set_jamaat(uow: UnitOfWork, key: str, at: time) -> Result:
    """Set the jamaat to a time the owner names, on the clocks of the owner's zone."""
    current = await _current(uow, lock=True)
    day = await _jamaat_day(uow, current, key)
    zone = await user_timezone(uow)
    start, end = _start(day, key), await _bounds(uow, current.place, day, key)
    # The time may fall on the next date: Isha goes past midnight.
    moments = [
        datetime.combine(day.on + timedelta(days=shift), at, zone).astimezone(UTC)
        for shift in (0, 1, -1)
    ]
    moment = next((m for m in moments if start <= m < end), moments[0])
    return await _store_jamaat(uow, current.place, day, key, moment)


async def shift_jamaat(uow: UnitOfWork, key: str, minutes: int) -> Result:
    """Move the jamaat; with none set, the minutes are counted from the start of the prayer."""
    current = await _current(uow, lock=True)
    day = await _jamaat_day(uow, current, key)
    rule = (await _rules(uow, current.place))[key]
    base = _moment(rule, day, key, ZoneInfo(current.place.timezone)) or _start(day, key)
    return await _store_jamaat(uow, current.place, day, key, base + timedelta(minutes=minutes))


async def jamaat_at_start(uow: UnitOfWork, key: str) -> Result:
    current = await _current(uow, lock=True)
    day = await _jamaat_day(uow, current, key)
    return await _store_jamaat(uow, current.place, day, key, _start(day, key))


async def clear_jamaat(uow: UnitOfWork, key: str) -> Result:
    if key not in JAMAAT_KEYS:
        raise InvalidInput("unknown prayer")
    current = await _current(uow, lock=True)
    await uow.prayer.set_jamaat(current.place.key, key)
    return _saved()


async def _check_maghrib(uow: UnitOfWork, current: _Current, minutes: int) -> None:
    """By the day of today; on days with a later sunset `_day` holds Maghrib at it.

    A correction saved before this rule may still be reduced step by step.
    """
    day = await prayer_day(uow, current.place, current.today)
    if day is None or day.maghrib + timedelta(minutes=minutes) >= _earliest_maghrib(day):
        return
    if minutes <= (await uow.prayer.corrections(current.place.key)).get("maghrib", 0):
        raise MaghribBeforeSunset("Maghrib before sunset")


async def set_correction(uow: UnitOfWork, prayer: str, minutes: int) -> Result:
    if prayer not in PRAYERS or abs(minutes) > PRAYER_CORRECTION_MAX_MINUTES:
        raise InvalidInput("unknown prayer or too large a correction")
    current = await _current(uow, lock=True)
    if prayer == "maghrib" and minutes < 0:
        await _check_maghrib(uow, current, minutes)
    await uow.prayer.set_correction(current.place.key, prayer, minutes)
    return _saved()


async def shift_correction(uow: UnitOfWork, prayer: str, minutes: int) -> Result:
    current = await _current(uow, lock=True)
    now = (await uow.prayer.corrections(current.place.key)).get(prayer, 0)
    return await set_correction(uow, prayer, now + minutes)


async def set_prayer_reminder(uow: UnitOfWork, prayer: str, enabled: bool) -> Result:
    if prayer not in PRAYERS:
        raise InvalidInput("unknown prayer")
    row = await lock_settings(uow)
    muted = set(row.prayer_muted) - {prayer}
    if not enabled:
        muted.add(prayer)
    row.prayer_muted = [name for name in PRAYERS if name in muted]
    await uow.session.flush()
    return _saved()


async def pause_prayers(uow: UnitOfWork, days: int) -> Result:
    """No reminders and no counting for `days` days, today included."""
    if days not in PRAYER_PAUSE_DAYS:
        raise InvalidInput("unknown length of a pause")
    today = (await _current(uow, lock=True)).today
    await _end_pauses(uow, today)
    await uow.prayer.add_pause(today, today + timedelta(days=days - 1))
    return _saved()


async def resume_prayers(uow: UnitOfWork) -> Result:
    """End the pause; the days before today stay paused."""
    await _end_pauses(uow, (await _current(uow, lock=True)).today)
    return _saved()


async def _end_pauses(uow: UnitOfWork, today: date) -> None:
    for pause in await uow.prayer.open_pauses(today):
        if pause.from_day >= today:
            await uow.prayer.delete_pause(pause)
        else:
            pause.to_day = today - timedelta(days=1)
    await uow.session.flush()


async def paused_days(uow: UnitOfWork, first: date, last: date) -> set[date]:
    """The paused days between the two, both included."""
    return {
        day
        for pause in await uow.prayer.pauses(first, last)
        for number in range((pause.to_day - pause.from_day).days + 1)
        if first <= (day := pause.from_day + timedelta(days=number)) <= last
    }


def _saved() -> Result:
    return Result(ok=True, message=SAVED)
