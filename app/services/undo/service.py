"""Undo of logged actions: put back what the action changed. The entry point commits.

Only the columns and project links that differ between the action's `before` and `after`
are restored, so later changes of other fields stay (ADR-013).
"""

from datetime import date, datetime, time
from enum import Enum
from typing import Any

from app.db.models import ActionLog, Task, TaskKind, TaskStatus
from app.services.errors import InvalidInput, NotFound
from app.services.reminders.service import move_reminders, restore_reminders
from app.services.results import Result
from app.services.tasks.repository import OPEN_STATUSES
from app.services.uow import REMINDERS_KEY, SNAPSHOT_SKIP, UnitOfWork

# Upper bound of action_log.id (BIGSERIAL), so a huge ID is "not found" and not a database error.
LOG_ID_MAX = 2**63 - 1
# Never restored: identity, owner and the bot's own due question marks (ADR-020).
KEEP_COLUMNS = {"id", "user_id", "due_asked_at", "due_question_closed_at"}
# Columns that make sense only together: if one is restored, all are.
LINKED_COLUMNS = ({"due_at", "due_has_time"}, {"status", "completed_at"})


async def undo(uow: UnitOfWork, action_log_id: int) -> Result:
    """Revert one logged action; undoing the same action again changes nothing."""
    log = (
        await uow.action_log.get_for_update(action_log_id)
        if 0 < action_log_id <= LOG_ID_MAX
        else None
    )
    if log is None:
        raise NotFound(f"action {action_log_id}")
    if log.entity_type != "task" or log.entity_id is None:
        raise InvalidInput(f"cannot undo {log.entity_type} actions")
    task = await uow.tasks.get_for_update(log.entity_id)
    if task is None:
        raise NotFound(f"task {log.entity_id}")
    if log.undone_at is not None:
        return Result(ok=True, message="Действие уже отменено", entity_ids=[task.id])

    current = await uow.snapshot(task)
    old_due, old_has_time = task.due_at, task.due_has_time
    now = uow.clock.now()
    if log.before is None:
        # The action created the task: undo archives it.
        task.archived_at = now
    else:
        await _restore(uow, task, log.before, log.after or {})
    task.updated_at = now
    log.undone_at = now
    await uow.record("undo", task, before=current)
    await move_reminders(uow, task, old_due, old_has_time, undoing=True)
    if log.before is not None and REMINDERS_KEY in log.before:
        moments = [datetime.fromisoformat(value) for value in log.before[REMINDERS_KEY]]
        await restore_reminders(uow, task, moments)
    if _was_completion(log):
        await _drop_next_instance(uow, task)
    return Result(ok=True, message="Действие отменено", entity_ids=[task.id])


def _was_completion(log: ActionLog) -> bool:
    before, after = log.before or {}, log.after or {}
    return before.get("status") != TaskStatus.DONE and after.get("status") == TaskStatus.DONE


async def _drop_next_instance(uow: UnitOfWork, task: Task) -> None:
    """Archive the task the completion made, unless it is done or cancelled itself."""
    following = await uow.tasks.next_instance(task.id)
    if following is None or following.status not in OPEN_STATUSES:
        return
    before = await uow.snapshot(following)
    following.archived_at = following.updated_at = uow.clock.now()
    await uow.record("undo", following, before=before)


async def _restore(
    uow: UnitOfWork, task: Task, before: dict[str, Any], after: dict[str, Any]
) -> None:
    """Restore what the action changed; InvalidInput if later changes do not allow it."""
    changed = {name for name, value in before.items() if name not in after or after[name] != value}
    for linked in LINKED_COLUMNS:
        if changed & linked:
            changed |= linked & before.keys()
    current_projects = await uow.tasks.project_ids(task.id)

    columns = Task.__mapper__.columns
    for name in changed - KEEP_COLUMNS - SNAPSHOT_SKIP:
        if name in columns:
            setattr(task, name, _from_json(columns[name].type.python_type, before[name]))
    # Checked before the next query: it would send the task to the database.
    if task.kind == TaskKind.MEETING and not task.due_has_time:
        raise InvalidInput("a meeting needs a date and time")

    if "project_ids" in changed:
        old, new = set(before["project_ids"] or ()), set(after.get("project_ids") or ())
        wanted = (set(current_projects) - (new - old)) | (old - new)
        await uow.tasks.replace_projects(task, sorted(wanted))


def _from_json(python_type: type, value: Any) -> Any:
    """Inverse of the snapshot encoding for one column value."""
    if value is None:
        return None
    if python_type is datetime:
        return datetime.fromisoformat(value)
    if python_type is date:
        return date.fromisoformat(value)
    if python_type is time:
        return time.fromisoformat(value)
    if issubclass(python_type, Enum):
        return python_type(value)
    return value
