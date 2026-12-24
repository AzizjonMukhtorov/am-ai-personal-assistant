"""User settings queries, always limited to one user."""

from datetime import time

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import DEFAULT_EVENING_TIME, DEFAULT_REMINDER_MINUTES
from app.db.models import UserSettings


class SettingsRepository:
    def __init__(self, session: AsyncSession, user_id: int) -> None:
        self._session = session
        self._user_id = user_id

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

    async def evening_time(self) -> time:
        """Local time of the evening messages."""
        at = await self._session.scalar(
            select(UserSettings.evening_briefing_time).where(UserSettings.user_id == self._user_id)
        )
        return at or DEFAULT_EVENING_TIME
