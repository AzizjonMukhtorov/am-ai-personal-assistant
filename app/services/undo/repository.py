"""action_log queries, always limited to one user."""

from sqlalchemy import and_, func, or_, select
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

    async def only_forwarded(self) -> set[int]:
        """IDs of the recipients added by a forward that the owner has not changed since."""
        forwarded = ActionLog.after["forwarded"].astext == "true"
        result = await self._session.scalars(
            select(ActionLog.entity_id)
            .where(ActionLog.user_id == self._user_id, ActionLog.entity_type == "recipient")
            .group_by(ActionLog.entity_id)
            .having(func.bool_and(func.coalesce(forwarded, False)))
        )
        return {entity_id for entity_id in result if entity_id is not None}

    async def with_days(self) -> list[ActionLog]:
        """Task entries that can still be undone and name a due date without a time; locked."""
        result = await self._session.scalars(
            select(ActionLog)
            .where(
                ActionLog.user_id == self._user_id,
                ActionLog.entity_type == "task",
                ActionLog.undone_at.is_(None),
                or_(
                    *(
                        and_(
                            snapshot["due_at"].astext.is_not(None),
                            snapshot["due_has_time"].astext == "false",
                        )
                        for snapshot in (ActionLog.before, ActionLog.after)
                    )
                ),
            )
            .order_by(ActionLog.id)
            .with_for_update()
        )
        return list(result)
