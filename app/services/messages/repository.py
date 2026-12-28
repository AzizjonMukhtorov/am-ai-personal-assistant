"""Recipient queries, always limited to one user."""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Recipient


class RecipientRepository:
    def __init__(self, session: AsyncSession, user_id: int) -> None:
        self._session = session
        self._user_id = user_id

    def add(self, recipient: Recipient) -> None:
        if recipient.user_id is None:
            recipient.user_id = self._user_id
        elif recipient.user_id != self._user_id:
            raise ValueError("recipient belongs to another user")
        self._session.add(recipient)

    async def lock(self) -> None:
        """Let one transaction at a time change the user's directory.

        Several forwarded messages arrive at once, and no constraint would stop each of
        them from adding the same person. Released when the transaction ends.
        """
        key = func.hashtextextended(f"recipients:{self._user_id}", 0)
        await self._session.execute(select(func.pg_advisory_xact_lock(key)))

    async def get(self, recipient_id: int) -> Recipient | None:
        return await self._session.scalar(
            select(Recipient).where(
                Recipient.id == recipient_id, Recipient.user_id == self._user_id
            )
        )

    async def list_all(self) -> list[Recipient]:
        """The user's recipients, in no particular order."""
        result = await self._session.scalars(
            select(Recipient).where(Recipient.user_id == self._user_id)
        )
        return list(result)
