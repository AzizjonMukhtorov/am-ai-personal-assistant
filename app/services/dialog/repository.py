"""Dialog history queries, always limited to one user."""

from datetime import datetime

from sqlalchemy import delete, select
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

    def add(self, message: DialogMessage) -> None:
        message.user_id = self._user_id
        self._session.add(message)

    async def prune(self, before: datetime, keep: int) -> None:
        """Delete messages created before `before` and all but the newest `keep`."""
        newest = (
            select(DialogMessage.id)
            .where(DialogMessage.user_id == self._user_id)
            .order_by(DialogMessage.created_at.desc(), DialogMessage.id.desc())
            .limit(keep)
        )
        await self._session.execute(
            delete(DialogMessage).where(
                DialogMessage.user_id == self._user_id,
                (DialogMessage.created_at < before) | DialogMessage.id.not_in(newest),
            )
        )
