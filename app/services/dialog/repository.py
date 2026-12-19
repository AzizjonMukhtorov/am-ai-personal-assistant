"""Dialog history queries, always limited to one user."""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import DialogMessage


class DialogRepository:
    def __init__(self, session: AsyncSession, user_id: int) -> None:
        self._session = session
        self._user_id = user_id

    async def recent(self, since: datetime, limit: int) -> list[DialogMessage]:
        """The last `limit` messages created at or after `since`, oldest first."""
        result = await self._session.scalars(
            select(DialogMessage)
            .where(DialogMessage.user_id == self._user_id, DialogMessage.created_at >= since)
            .order_by(DialogMessage.created_at.desc(), DialogMessage.id.desc())
            .limit(limit)
        )
        return list(reversed(list(result)))
