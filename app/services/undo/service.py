"""Undo of logged actions: restore the "before" snapshot. The entry point commits."""

from datetime import date, datetime, time
from enum import Enum
from typing import Any

from app.db.models import ActionLog, Task, TaskStatus
from app.services.errors import InvalidInput, NotFound
from app.services.results import Result
from app.services.tasks.repository import OPEN_STATUSES
from app.services.uow import SNAPSHOT_SKIP, UnitOfWork

# Upper bound of action_log.id (BIGSERIAL), so a huge ID is "not found" and not a database error.
LOG_ID_MAX = 2**63 - 1
# Never restored: identity, owner and the bot's own due question marks (ADR-020).
KEEP_COLUMNS = {"id", "user_id", "due_asked_at", "due_question_closed_at"}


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
    now = uow.clock.now()
    if log.before is None:
        # The action created the task: undo archives it.
        task.archived_at = now
    else:
        await _restore(uow, task, log.before)
    task.updated_at = now
    log.undone_at = now
    await uow.record("undo", task, before=current)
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


async def _restore(uow: UnitOfWork, task: Task, before: dict[str, Any]) -> None:
    columns = Task.__mapper__.columns
    for name, value in before.items():
        if name in KEEP_COLUMNS or name in SNAPSHOT_SKIP or name not in columns:
            continue
        setattr(task, name, _from_json(columns[name].type.python_type, value))
    project_ids = before.get("project_ids")
    if project_ids is not None:
        await uow.tasks.replace_projects(task, list(project_ids))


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
