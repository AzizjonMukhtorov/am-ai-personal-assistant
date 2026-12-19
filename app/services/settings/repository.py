"""User settings queries, always limited to one user."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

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
