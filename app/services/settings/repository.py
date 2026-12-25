"""User settings queries, always limited to one user."""

from datetime import time

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import (
    DEFAULT_EVENING_TIME,
    DEFAULT_MONTHLY_REPORT_DAY,
    DEFAULT_MONTHLY_REPORT_TIME,
    DEFAULT_MORNING_TIME,
    DEFAULT_REMINDER_MINUTES,
    DEFAULT_WEEKLY_REPORT_TIME,
    DEFAULT_WEEKLY_REPORT_WEEKDAY,
)
from app.db.models import UserSettings


class SettingsRepository:
    def __init__(self, session: AsyncSession, user_id: int) -> None:
        self._session = session
        self._user_id = user_id

    async def row(self) -> UserSettings:
        """The user's settings row; one with the defaults is added if it is missing."""
        row = await self._session.get(UserSettings, self._user_id)
        if row is None:
            row = UserSettings(user_id=self._user_id)
            self._session.add(row)
            await self._session.flush()
            await self._session.refresh(row)
        return row

    async def lock(self) -> UserSettings:
        """`row`, as stored now and locked until the transaction ends."""
        row = await self.row()
        await self._session.refresh(row, with_for_update=True)
        return row

    async def timezone(self) -> str | None:
        """The stored time zone name; None if the user has no settings row."""
        return await self._session.scalar(
            select(UserSettings.timezone).where(UserSettings.user_id == self._user_id)
        )

    async def default_reminder_minutes(self) -> int:
        """How long before a task with a time to remind of it."""
        minutes = await self._session.scalar(
            select(UserSettings.default_reminder_minutes).where(
                UserSettings.user_id == self._user_id
            )
        )
        return DEFAULT_REMINDER_MINUTES if minutes is None else minutes

    async def morning_briefing_time(self) -> time | None:
        """Local time of the morning briefing; None if it is switched off."""
        row = (
            await self._session.execute(
                select(
                    UserSettings.morning_briefing_enabled, UserSettings.morning_briefing_time
                ).where(UserSettings.user_id == self._user_id)
            )
        ).one_or_none()
        if row is None:
            return DEFAULT_MORNING_TIME
        return row.morning_briefing_time if row.morning_briefing_enabled else None

    async def evening_briefing_time(self) -> time | None:
        """Local time of the evening briefing; None if it is switched off."""
        row = (
            await self._session.execute(
                select(
                    UserSettings.evening_briefing_enabled, UserSettings.evening_briefing_time
                ).where(UserSettings.user_id == self._user_id)
            )
        ).one_or_none()
        if row is None:
            return DEFAULT_EVENING_TIME
        return row.evening_briefing_time if row.evening_briefing_enabled else None

    async def weekly_report_schedule(self) -> tuple[int, time] | None:
        """ISO weekday and local time of the weekly report; None if it is switched off."""
        row = (
            await self._session.execute(
                select(
                    UserSettings.weekly_report_enabled,
                    UserSettings.weekly_report_weekday,
                    UserSettings.weekly_report_time,
                ).where(UserSettings.user_id == self._user_id)
            )
        ).one_or_none()
        if row is None:
            return DEFAULT_WEEKLY_REPORT_WEEKDAY, DEFAULT_WEEKLY_REPORT_TIME
        if not row.weekly_report_enabled:
            return None
        return row.weekly_report_weekday, row.weekly_report_time

    async def monthly_report_schedule(self) -> tuple[int, time] | None:
        """Day of the month and local time of the monthly report; None if it is switched off."""
        row = (
            await self._session.execute(
                select(
                    UserSettings.monthly_report_enabled,
                    UserSettings.monthly_report_day,
                    UserSettings.monthly_report_time,
                ).where(UserSettings.user_id == self._user_id)
            )
        ).one_or_none()
        if row is None:
            return DEFAULT_MONTHLY_REPORT_DAY, DEFAULT_MONTHLY_REPORT_TIME
        if not row.monthly_report_enabled:
            return None
        return row.monthly_report_day, row.monthly_report_time

    async def evening_time(self) -> time:
        """Local time of the evening messages."""
        at = await self._session.scalar(
            select(UserSettings.evening_briefing_time).where(UserSettings.user_id == self._user_id)
        )
        return at or DEFAULT_EVENING_TIME
