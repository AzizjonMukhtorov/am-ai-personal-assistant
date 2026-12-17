"""action_log queries, always limited to one user."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ActionLog


class ActionLogRepository:
    def __init__(self, session: AsyncSession, user_id: int) -> None:
        self._session = session
        self._user_id = user_id

    async def get_for_update(self, log_id: int) -> ActionLog | None:
        """The user's log entry, locked until the transaction ends."""
        result = await self._session.execute(
            select(ActionLog)
            .where(ActionLog.id == log_id, ActionLog.user_id == self._user_id)
            .with_for_update()
        )
        return result.scalar_one_or_none()
