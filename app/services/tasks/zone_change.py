"""Due dates without a time after a change of the user's time zone (ADR-029).

Such a date is stored as the end of its day, so in another zone the same moment may be
another day. The moment is counted anew and the date the owner sees stays.
"""

from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.services.dates import on_day
from app.services.messages.draft import move_delayed
from app.services.reminders.conditions import LATE
from app.services.uow import UnitOfWork


async def keep_local_dates(uow: UnitOfWork, old: ZoneInfo, new: ZoneInfo) -> None:
    """Move the dates without a time to the same local days of the new zone.

    Closed and archived tasks move too: they may be reopened, and a recurring one counts
    its next date from its own. It is no edit of a task: the date in Notion is the same, so
    nothing is logged or queued. The action log moves along, for «Отменить» gives back a
    moment from it. The settings must already hold the new zone.
    """
    if old.key == new.key:
        return

    def moved(at: datetime) -> datetime:
        return on_day(None, False, at.astimezone(old).date(), new)

    # The log before the tasks, as `undo` locks them.
    logs = await uow.action_log.with_days()
    # By task and not by moment: zones a day apart turn one date into another's old moment.
    by_moment: defaultdict[datetime, list[int]] = defaultdict(list)
    for task_id, due_at in await uow.tasks.lock_days():
        by_moment[moved(due_at)].append(task_id)
    for due_at, task_ids in by_moment.items():
        await uow.tasks.set_day(task_ids, due_at)
    for log in logs:
        log.before = _moved_snapshot(log.before, moved)
        log.after = _moved_snapshot(log.after, moved)
    await _move_evening_reminders(uow, new)
    await move_delayed(uow, old, new)
    await uow.session.flush()


def _moved_snapshot(
    snapshot: dict[str, Any] | None, moved: Callable[[datetime], datetime]
) -> dict[str, Any] | None:
    if snapshot is None or not snapshot.get("due_at") or snapshot.get("due_has_time"):
        return snapshot
    return {**snapshot, "due_at": moved(datetime.fromisoformat(snapshot["due_at"])).isoformat()}


async def _move_evening_reminders(uow: UnitOfWork, zone: ZoneInfo) -> None:
    """Reminders of the rules on the evening before; the owner's own and sent ones stay.

    One whose evening is already over in the new zone comes at once: it was not sent yet.
    """
    now = uow.clock.now()
    at = await uow.settings.evening_time()
    for reminder, due_at in await uow.reminders.default_of_days():
        eve = due_at.astimezone(zone).date() - timedelta(days=1)
        moment = datetime.combine(eve, at, tzinfo=zone)
        if moment < now < due_at and reminder.remind_at >= now - LATE:
            moment = now
        reminder.remind_at = moment
