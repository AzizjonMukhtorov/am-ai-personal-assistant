"""Pending action queries, always limited to one user."""

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import Text, cast, delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PendingAction


class PendingRepository:
    def __init__(self, session: AsyncSession, user_id: int) -> None:
        self._session = session
        self._user_id = user_id

    def add(self, row: PendingAction) -> None:
        if row.user_id != self._user_id:
            raise ValueError("pending action belongs to another user")
        self._session.add(row)

    async def get(self, pending_id: UUID) -> PendingAction | None:
        """Lock the row so two confirm clicks cannot both run the action."""
        result = await self._session.execute(
            select(PendingAction)
            .where(PendingAction.id == pending_id, PendingAction.user_id == self._user_id)
            .with_for_update()
        )
        return result.scalar_one_or_none()

    async def of_tool(self, tool_name: str) -> list[PendingAction]:
        """Every kept action of this kind, answered or not; locked."""
        result = await self._session.scalars(
            select(PendingAction)
            .where(PendingAction.user_id == self._user_id, PendingAction.tool_name == tool_name)
            .order_by(PendingAction.expires_at, PendingAction.id)
            .with_for_update()
        )
        return list(result)

    async def done_before(self, tool_name: str) -> bool:
        """Whether an action of this kind has ever been carried out."""
        found = await self._session.scalar(
            select(PendingAction.id)
            .where(
                PendingAction.user_id == self._user_id,
                PendingAction.tool_name == tool_name,
                PendingAction.resolved_at.is_not(None),
            )
            .limit(1)
        )
        return found is not None

    async def drop_expired(self, tool_name: str, argument: str, now: datetime) -> None:
        """Remove one argument from the expired actions of this kind; the rows stay."""
        await self._session.execute(
            update(PendingAction)
            .where(
                PendingAction.user_id == self._user_id,
                PendingAction.tool_name == tool_name,
                PendingAction.expires_at <= now,
                PendingAction.arguments.has_key(argument),
            )
            .values(arguments=PendingAction.arguments.op("-")(cast(argument, Text)))
            .execution_options(synchronize_session=False)
        )

    async def forget(self, tool_name: str) -> None:
        """Remove every action of this kind."""
        for row in await self.of_tool(tool_name):
            await self.delete(row)

    async def remove(self, ids: Sequence[UUID]) -> None:
        """Remove these actions at once."""
        await self._session.execute(
            delete(PendingAction).where(
                PendingAction.user_id == self._user_id, PendingAction.id.in_(ids)
            )
        )

    async def delete(self, row: PendingAction) -> None:
        await self._session.delete(row)
        await self._session.flush()
