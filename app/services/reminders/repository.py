"""Reminder queries, always limited to one user."""

from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Reminder, Task
from app.services.tasks.repository import OPEN_STATUSES


class ReminderRepository:
    def __init__(self, session: AsyncSession, user_id: int) -> None:
        self._session = session
        self._user_id = user_id

    def add(self, task_id: int, remind_at: datetime, *, is_explicit: bool) -> None:
        self._session.add(
            Reminder(
                user_id=self._user_id,
                task_id=task_id,
                remind_at=remind_at,
                is_explicit=is_explicit,
            )
        )

    async def explicit(self, task_id: int, *, unsent_only: bool = False) -> list[Reminder]:
        """The task's reminders the owner asked for, soonest first."""
        query = select(Reminder).where(
            Reminder.user_id == self._user_id,
            Reminder.task_id == task_id,
            Reminder.is_explicit,
        )
        if unsent_only:
            query = query.where(Reminder.sent_at.is_(None))
        return list(await self._session.scalars(query.order_by(Reminder.remind_at, Reminder.id)))

    async def delete_default(self, task_id: int) -> None:
        """Drop the task's unsent reminder made by the rule."""
        await self._session.execute(
            delete(Reminder).where(
                Reminder.user_id == self._user_id,
                Reminder.task_id == task_id,
                Reminder.is_explicit.is_(False),
                Reminder.sent_at.is_(None),
            )
        )

    async def due_ids(self, since: datetime, now: datetime) -> list[int]:
        """Unsent reminders of open tasks from `since` to `now`, soonest first."""
        result = await self._session.scalars(
            select(Reminder.id)
            .join(Task, Task.id == Reminder.task_id)
            .where(
                Reminder.user_id == self._user_id,
                Task.user_id == self._user_id,
                Reminder.sent_at.is_(None),
                Reminder.remind_at >= since,
                Reminder.remind_at <= now,
                Task.archived_at.is_(None),
                Task.status.in_(OPEN_STATUSES),
            )
            .order_by(Reminder.remind_at, Reminder.id)
        )
        return list(result)

    async def lock_unsent(self, reminder_id: int) -> Reminder | None:
        """The reminder if it is still unsent and no one else is sending it."""
        result = await self._session.scalars(
            select(Reminder)
            .where(
                Reminder.id == reminder_id,
                Reminder.user_id == self._user_id,
                Reminder.sent_at.is_(None),
            )
            .with_for_update(skip_locked=True)
        )
        return result.first()
