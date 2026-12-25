"""Due dates from the model turned into UTC, in the user's time zone.

The model writes dates as the user says them: `YYYY-MM-DD` for a day, or
`YYYY-MM-DDTHH:MM[:SS]` for a moment, both in the user's time zone (an explicit
`Z` or `±HH:MM` offset wins). Other ISO 8601 forms are rejected: `20260306`
would otherwise become midnight "with a time". A day alone means "by the end of
that day". Reminders and `send_at` are moments only (`parse_moment`). The time
zone comes from `user_settings`, never from the server.
"""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.config import DEFAULT_TIMEZONE, DUE_MAX_FUTURE_DAYS, DUE_MAX_PAST_DAYS
from app.services.errors import InvalidInput
from app.services.uow import UnitOfWork

END_OF_DAY = time(23, 59, 59)
DATE_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}")
DATE_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?(Z|[+-]\d{2}:\d{2})?")


@dataclass(frozen=True)
class Due:
    at: datetime  # UTC
    has_time: bool


def parse_due(value: str, zone: ZoneInfo, now: datetime) -> Due:
    """Parse a due date; raises InvalidInput if it is malformed or out of range."""
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    value = value.strip()
    try:
        if DATE_ONLY.fullmatch(value):
            local = datetime.combine(date.fromisoformat(value), END_OF_DAY, tzinfo=zone)
            at, has_time = local.astimezone(UTC), False
        else:
            at, has_time = parse_iso_moment(value, zone), True
    except ValueError:
        raise InvalidInput("due must be YYYY-MM-DD or YYYY-MM-DDTHH:MM") from None
    earliest = now - timedelta(days=DUE_MAX_PAST_DAYS)
    latest = now + timedelta(days=DUE_MAX_FUTURE_DAYS)
    if not earliest <= at <= latest:
        raise InvalidInput("due is out of range")
    return Due(at=at, has_time=has_time)


def parse_moment(value: str, zone: ZoneInfo, now: datetime) -> datetime:
    """A reminder or send time in UTC; raises InvalidInput if malformed, past or too far."""
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    try:
        at = parse_iso_moment(value.strip(), zone)
    except ValueError:
        raise InvalidInput("time must be YYYY-MM-DDTHH:MM") from None
    # The current minute still counts: "remind me now" is written without seconds.
    earliest = now.replace(second=0, microsecond=0)
    latest = now + timedelta(days=DUE_MAX_FUTURE_DAYS)
    if not earliest <= at <= latest:
        raise InvalidInput("time is out of range")
    return at


def parse_iso_moment(value: str, zone: ZoneInfo) -> datetime:
    """`YYYY-MM-DDTHH:MM[:SS][Z|±HH:MM]` in UTC, local to `zone` without an offset."""
    if not DATE_TIME.fullmatch(value):
        raise ValueError("not a strict ISO 8601 date-time")
    local = datetime.fromisoformat(value)
    if local.tzinfo is None:
        local = local.replace(tzinfo=zone)
    return local.astimezone(UTC)


def on_day(at: datetime | None, has_time: bool, day: date, zone: ZoneInfo) -> datetime:
    """The due date `at` moved to the local `day` in UTC: a time is kept, else the day's end."""
    local_time = at.astimezone(zone).time() if at is not None and has_time else END_OF_DAY
    return datetime.combine(day, local_time, tzinfo=zone).astimezone(UTC)


async def user_timezone(uow: UnitOfWork) -> ZoneInfo:
    """The user's time zone; the default one if settings are missing or broken."""
    name = await uow.settings.timezone()
    try:
        return ZoneInfo(name or DEFAULT_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError, OSError):  # OSError: a directory, like Europe
        return ZoneInfo(DEFAULT_TIMEZONE)


async def normalize_due(uow: UnitOfWork, value: str) -> Due:
    """`parse_due` with the user's time zone and the Unit of Work clock."""
    return parse_due(value, await user_timezone(uow), uow.clock.now())


async def normalize_moment(uow: UnitOfWork, value: str) -> datetime:
    """`parse_moment` with the user's time zone and the Unit of Work clock."""
    return parse_moment(value, await user_timezone(uow), uow.clock.now())
