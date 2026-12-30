"""Reminders of tasks: when to remind and what is due now. The entry point commits.

A task with a time gets one reminder `default_reminder_minutes` before it; reminders the
owner asked for replace that rule. They live in the `reminders` table and are read when
their time comes, so a closed or deleted task needs no cleaning: it is just skipped, and
is reminded of again if that is undone.
"""

from collections.abc import Sequence
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.db.models import Task, TaskKind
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
    uow: UnitOfWork,
    task: Task,
    old_due: datetime | None,
    old_has_time: bool,
    *,
    undoing: bool = False,
) -> None:
    """Make the reminders follow the task's new due date.

    One already sent moves too: it is sent again if its new moment is ahead. One that ends up
    in the past gives way to the default reminder. A date set after a cleared one says nothing
    about the owner's reminder: it stays where it is, with the default ones beside it. Undoing
    the clearing just returns the old date.
    """
    if (task.due_at, task.due_has_time) == (old_due, old_has_time):
        return
    zone = await user_timezone(uow)
    now = uow.clock.now()
    beside = (old_due is None and not undoing) or (
        await uow.reminders.has_default(task.id)
        and await uow.reminders.replaces_default(task.id, now)
    )
    for reminder in await uow.reminders.explicit(task.id):
        reminder.remind_at = _moved(reminder.remind_at, old_due, old_has_time, task, zone)
    await uow.reminders.delete_default(task.id)
    await uow.session.flush()
    if not await uow.reminders.replaces_default(task.id, now):
        await _add_default(uow, task)
    elif beside:
        await _add_default(uow, task)
        await _add_evening(uow, task, zone)
    await uow.session.flush()


async def set_reminders(uow: UnitOfWork, task: Task, moments: Sequence[datetime]) -> None:
    """Remind of an existing task at these moments only; none cancels what is still to come.

    Sent ones stay: the next task of a recurring one takes its reminders from them.
    """
    await uow.reminders.delete_unsent(task.id)
    for moment in sorted(set(moments)):
        uow.reminders.add(task.id, moment, is_explicit=True)
    await uow.session.flush()


async def restore_reminders(uow: UnitOfWork, task: Task, moments: Sequence[datetime]) -> None:
    """Undo `set_reminders`: the owner's earlier moments still ahead, else the rule."""
    now = uow.clock.now()
    await set_reminders(uow, task, [moment for moment in moments if moment > now])
    if not await uow.reminders.replaces_default(task.id, now):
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
    return await uow.reminders.due_ids(uow.clock.now())


async def take_reminder(uow: UnitOfWork, reminder_id: int) -> int | None:
    """Mark the reminder sent and return its task ID; None if it is not to be sent any more.

    The task may have been moved or closed since `due_reminders`, so all is checked again.
    The caller sends the message before the commit, so a failed one is tried again.
    """
    now = uow.clock.now()
    reminder = await uow.reminders.lock_due(reminder_id, now)
    if reminder is None:
        return None
    reminder.sent_at = now
    await uow.session.flush()
    return reminder.task_id


async def _add_default(uow: UnitOfWork, task: Task) -> None:
    now = uow.clock.now()
    if task.due_at is None or not task.due_has_time or task.due_at <= now:
        return
    moment = task.due_at - timedelta(minutes=await uow.settings.default_reminder_minutes())
    # Too late to remind in advance: remind at the time itself.
    uow.reminders.add(task.id, moment if moment > now else task.due_at, is_explicit=False)


async def _add_evening(uow: UnitOfWork, task: Task, zone: ZoneInfo) -> None:
    """Remind on the evening before: the common evening message skips the task."""
    if task.due_at is None or task.kind != TaskKind.TASK:
        return
    eve = task.due_at.astimezone(zone).date() - timedelta(days=1)
    moment = datetime.combine(eve, await uow.settings.evening_time(), tzinfo=zone)
    if moment > uow.clock.now():
        uow.reminders.add(task.id, moment, is_explicit=False)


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
