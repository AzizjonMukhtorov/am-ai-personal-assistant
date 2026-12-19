"""Recipient queries, always limited to one user."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Recipient


class RecipientRepository:
    def __init__(self, session: AsyncSession, user_id: int) -> None:
        self._session = session
        self._user_id = user_id

    async def list_all(self) -> list[Recipient]:
        """The user's recipients, in no particular order."""
        result = await self._session.scalars(
            select(Recipient).where(Recipient.user_id == self._user_id)
        )
        return list(result)
