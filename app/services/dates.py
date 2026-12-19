"""Due dates from the model turned into UTC, in the user's time zone.

The model writes dates as the user says them: `YYYY-MM-DD` for a day, or
`YYYY-MM-DDTHH:MM` for a moment, both in the user's time zone (an explicit
offset wins). A day alone means "by the end of that day". The time zone comes
from `user_settings`, never from the server.
"""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select

from app.config import DEFAULT_TIMEZONE, DUE_MAX_FUTURE_DAYS, DUE_MAX_PAST_DAYS
from app.db.models import UserSettings
from app.services.errors import InvalidInput
from app.services.uow import UnitOfWork

END_OF_DAY = time(23, 59, 59)
DATE_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}")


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
            has_time = False
        else:
            local = datetime.fromisoformat(value)
            if local.tzinfo is None:
                local = local.replace(tzinfo=zone)
            has_time = True
    except ValueError:
        raise InvalidInput("due must be an ISO 8601 date or date-time") from None
    at = local.astimezone(UTC)
    earliest = now - timedelta(days=DUE_MAX_PAST_DAYS)
    latest = now + timedelta(days=DUE_MAX_FUTURE_DAYS)
    if not earliest <= at <= latest:
        raise InvalidInput("due is out of range")
    return Due(at=at, has_time=has_time)


async def user_timezone(uow: UnitOfWork) -> ZoneInfo:
    """The user's time zone; the default one if settings are missing or broken."""
    name = await uow.session.scalar(
        select(UserSettings.timezone).where(UserSettings.user_id == uow.user_id)
    )
    try:
        return ZoneInfo(name or DEFAULT_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(DEFAULT_TIMEZONE)


async def normalize_due(uow: UnitOfWork, value: str) -> Due:
    """`parse_due` with the user's time zone and the Unit of Work clock."""
    return parse_due(value, await user_timezone(uow), uow.clock.now())
