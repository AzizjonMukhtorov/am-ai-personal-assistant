"""Reminder queries, always limited to one user."""

from datetime import datetime

from sqlalchemy import Select, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Reminder, Task
from app.services.reminders.conditions import in_force, unsent, waiting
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

    async def explicit(self, task_id: int) -> list[Reminder]:
        """The task's reminders the owner asked for, sent ones too, soonest first."""
        query = select(Reminder).where(
            Reminder.user_id == self._user_id,
            Reminder.task_id == task_id,
            Reminder.is_explicit,
        )
        return list(await self._session.scalars(query.order_by(Reminder.remind_at, Reminder.id)))

    async def explicit_waiting(self, task_id: int) -> list[datetime]:
        """The moments the owner asked for that are not sent yet, soonest first."""
        query = select(Reminder.remind_at).where(
            Reminder.user_id == self._user_id,
            Reminder.task_id == task_id,
            Reminder.is_explicit,
            unsent(),
        )
        return list(await self._session.scalars(query.order_by(Reminder.remind_at)))

    async def delete_unsent(self, task_id: int) -> None:
        """Drop all reminders of the task still to come, the owner's own too."""
        await self._session.execute(
            delete(Reminder).where(
                Reminder.user_id == self._user_id, Reminder.task_id == task_id, unsent()
            )
        )

    async def replaces_default(self, task_id: int, now: datetime) -> bool:
        """Whether a reminder the owner asked for stands in place of the one by the rule."""
        found = await self._session.scalar(
            select(Reminder.id)
            .where(
                Reminder.user_id == self._user_id,
                Reminder.task_id == task_id,
                in_force(now),
            )
            .limit(1)
        )
        return found is not None

    async def has_default(self, task_id: int) -> bool:
        """Whether the task has an unsent reminder made by the rules."""
        found = await self._session.scalar(
            select(Reminder.id)
            .where(
                Reminder.user_id == self._user_id,
                Reminder.task_id == task_id,
                Reminder.is_explicit.is_(False),
                Reminder.sent_at.is_(None),
            )
            .limit(1)
        )
        return found is not None

    async def delete_default(self, task_id: int) -> None:
        """Drop the task's unsent reminders made by the rules."""
        await self._session.execute(
            delete(Reminder).where(
                Reminder.user_id == self._user_id,
                Reminder.task_id == task_id,
                Reminder.is_explicit.is_(False),
                Reminder.sent_at.is_(None),
            )
        )

    async def default_of_days(self) -> list[tuple[Reminder, datetime]]:
        """Unsent reminders made by the rules for tasks due on a day without a time."""
        rows = await self._session.execute(
            select(Reminder, Task.due_at)
            .join(Task, Task.id == Reminder.task_id)
            .where(
                Reminder.user_id == self._user_id,
                Task.user_id == self._user_id,
                Reminder.is_explicit.is_(False),
                Reminder.sent_at.is_(None),
                Task.due_at.is_not(None),
                Task.due_has_time.is_(False),
            )
            .with_for_update(of=Reminder)
        )
        return [(reminder, due_at) for reminder, due_at in rows if due_at is not None]

    async def due_ids(self, now: datetime) -> list[int]:
        """Reminders of open tasks to send now, soonest first."""
        query = self._due(now).order_by(Reminder.remind_at, Reminder.id)
        return [reminder.id for reminder in await self._session.scalars(query)]

    async def lock_due(self, reminder_id: int, now: datetime) -> Reminder | None:
        """The reminder if it is still to be sent now and no one else is sending it."""
        query = self._due(now).where(Reminder.id == reminder_id)
        result = await self._session.scalars(query.with_for_update(of=Reminder, skip_locked=True))
        return result.first()

    def _due(self, now: datetime) -> Select[Reminder]:
        return (
            select(Reminder)
            .join(Task, Task.id == Reminder.task_id)
            .where(
                Reminder.user_id == self._user_id,
                Task.user_id == self._user_id,
                waiting(now),
                Reminder.remind_at <= now,
                Task.archived_at.is_(None),
                Task.status.in_(OPEN_STATUSES),
            )
        )
