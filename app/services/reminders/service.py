"""Reminders of tasks: when to remind and what is due now. The entry point commits.

A task with a time gets one reminder `default_reminder_minutes` before it; reminders the
owner asked for replace that rule. They live in the `reminders` table and are read when
their time comes, so a closed or deleted task needs no cleaning: it is just skipped, and
is reminded of again if that is undone.
"""

from collections.abc import Sequence
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.config import REMINDER_LATE_MINUTES
from app.db.models import Task
from app.services.dates import on_day, user_timezone
from app.services.uow import UnitOfWork


async def plan_reminders(uow: UnitOfWork, task: Task, explicit: Sequence[datetime] = ()) -> None:
    """Reminders of a new task: the given moments, or the one by the rule."""
    for moment in sorted(set(explicit)):
        uow.reminders.add(task.id, moment, is_explicit=True)
    if not explicit:
        await _add_default(uow, task)
    await uow.session.flush()


async def move_reminders(
    uow: UnitOfWork, task: Task, old_due: datetime | None, old_has_time: bool
) -> None:
    """Make unsent reminders follow the task's new due date."""
    if (task.due_at, task.due_has_time) == (old_due, old_has_time):
        return
    zone = await user_timezone(uow)
    waiting = await uow.reminders.explicit(task.id, unsent_only=True)
    for reminder in waiting:
        reminder.remind_at = _moved(reminder.remind_at, old_due, old_has_time, task, zone)
    await uow.reminders.delete_default(task.id)
    if not waiting:
        await _add_default(uow, task)
    await uow.session.flush()


async def copy_reminders(uow: UnitOfWork, task: Task, following: Task) -> None:
    """Reminders of the next task of a recurring one, as far from its date as before."""
    zone = await user_timezone(uow)
    moments = [
        _moved(reminder.remind_at, task.due_at, task.due_has_time, following, zone)
        for reminder in await uow.reminders.explicit(task.id)
    ]
    now = uow.clock.now()
    await plan_reminders(uow, following, [moment for moment in moments if moment > now])


async def due_reminders(uow: UnitOfWork) -> list[int]:
    """IDs of reminders to send now; those missed for long are skipped."""
    now = uow.clock.now()
    return await uow.reminders.due_ids(now - timedelta(minutes=REMINDER_LATE_MINUTES), now)


async def take_reminder(uow: UnitOfWork, reminder_id: int) -> int | None:
    """Mark the reminder sent and return its task ID; None if it is already sent.

    The caller sends the message before the commit, so a failed one is tried again.
    """
    reminder = await uow.reminders.lock_unsent(reminder_id)
    if reminder is None:
        return None
    reminder.sent_at = uow.clock.now()
    await uow.session.flush()
    return reminder.task_id


async def _add_default(uow: UnitOfWork, task: Task) -> None:
    now = uow.clock.now()
    if task.due_at is None or not task.due_has_time or task.due_at <= now:
        return
    moment = task.due_at - timedelta(minutes=await uow.settings.default_reminder_minutes())
    # Too late to remind in advance: remind at the time itself.
    uow.reminders.add(task.id, moment if moment > now else task.due_at, is_explicit=False)


def _moved(
    moment: datetime, old_due: datetime | None, old_has_time: bool, task: Task, zone: ZoneInfo
) -> datetime:
    """The moment moved with the due date: by the same time, or by days if a time is unknown."""
    if old_due is None or task.due_at is None:
        return moment
    if old_has_time and task.due_has_time:
        return moment + (task.due_at - old_due)
    days = task.due_at.astimezone(zone).date() - old_due.astimezone(zone).date()
    return on_day(moment, True, moment.astimezone(zone).date() + days, zone)
