"""Changing the user's settings: briefing and report times, time zone, storage language.

The scheduler is not touched here: the entry point reschedules the jobs after the commit.
"""

from datetime import time
from typing import Literal
from zoneinfo import ZoneInfo, available_timezones

from pydantic import BaseModel, ConfigDict

from app.config import EVENING_EARLIEST
from app.services.dates import user_timezone
from app.services.errors import InvalidInput, NightEveningTime
from app.services.notion.schema import broken_fields
from app.services.prayer.places import PLACES
from app.services.prayer.zone_change import keep_jamaat_of_points
from app.services.results import MessageSchedule, Result, SettingsView
from app.services.tasks.zone_change import keep_local_dates
from app.services.uow import UnitOfWork

SAVED = "Настройки сохранены"
# Names zoneinfo lists that are not places.
NOT_ZONES = frozenset({"localtime", "Factory"})


class UpdateSettingsData(BaseModel):
    """Only the given fields change."""

    model_config = ConfigDict(extra="forbid")

    morning_briefing_time: time | None = None
    morning_briefing_enabled: bool | None = None
    evening_briefing_time: time | None = None
    evening_briefing_enabled: bool | None = None
    weekly_report_time: time | None = None
    weekly_report_enabled: bool | None = None
    monthly_report_time: time | None = None
    monthly_report_enabled: bool | None = None
    timezone: str | None = None
    storage_language: Literal["ru"] | None = None


async def update_settings(uow: UnitOfWork, data: UpdateSettingsData) -> Result:
    """Store the changes, all or none.

    An evening briefing before `EVENING_EARLIEST` is `NightEveningTime`: it would be about
    the day that has just begun (the owner's decision). Other messages may be at any time.
    In a new time zone tasks without a time keep their local date, and the jamaat of a point
    whose own zone is not chosen keeps its moment.
    """
    changes = data.model_dump(exclude_none=True)
    if not changes:
        raise InvalidInput("nothing to change")
    evening = data.evening_briefing_time
    if evening is not None and evening < EVENING_EARLIEST:
        raise NightEveningTime("evening briefing at night")
    zone = data.timezone
    if zone is not None and (zone in NOT_ZONES or zone not in available_timezones()):
        raise InvalidInput("unknown time zone")
    # Locked: two changes of the zone at once would count the dates from the same old one.
    row = await uow.settings.lock()
    old_zone = await user_timezone(uow)
    for name, value in changes.items():
        setattr(row, name, value)
    await uow.session.flush()
    if zone is not None:
        await keep_local_dates(uow, old_zone, ZoneInfo(zone))
        await keep_jamaat_of_points(uow, old_zone, ZoneInfo(zone))
    return Result(ok=True, message=SAVED)


async def settings_view(uow: UnitOfWork) -> SettingsView:
    """The user's settings as `/settings` shows them."""
    row = await uow.settings.row()
    return SettingsView(
        morning_briefing=MessageSchedule(
            enabled=row.morning_briefing_enabled, at=row.morning_briefing_time
        ),
        evening_briefing=MessageSchedule(
            enabled=row.evening_briefing_enabled, at=row.evening_briefing_time
        ),
        weekly_report=MessageSchedule(enabled=row.weekly_report_enabled, at=row.weekly_report_time),
        monthly_report=MessageSchedule(
            enabled=row.monthly_report_enabled, at=row.monthly_report_time
        ),
        weekly_report_weekday=row.weekly_report_weekday,
        monthly_report_day=row.monthly_report_day,
        timezone=row.timezone,
        storage_language=row.storage_language,
        notion_connected=row.notion_enabled,
        notion_broken=await broken_fields(uow) if row.notion_enabled else [],
        prayer_enabled=row.prayer_enabled,
        prayer_city=place.name if (place := PLACES.get(row.prayer_place)) else None,
    )
