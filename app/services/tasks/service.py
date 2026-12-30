"""Task scenarios. The entry point commits; see ADR-011."""

import logging
from datetime import date, datetime, timedelta
from typing import Any

from app.config import (
    BULK_CONFIRM_THRESHOLD,
    DUE_MAX_FUTURE_DAYS,
    DUE_MAX_PAST_DAYS,
    TITLE_SHOWN_MAX,
)
from app.db.models import Project, Task, TaskKind, TaskPriority, TaskStatus
from app.services.dates import on_day, user_timezone
from app.services.errors import InvalidInput, NotFound, TaskClosed
from app.services.pending.service import create_pending, register_tool
from app.services.recurrence import first_due, next_due, normalize_rule
from app.services.reminders.service import (
    copy_reminders,
    move_reminders,
    plan_reminders,
    set_reminders,
)
from app.services.results import PendingAction, Result
from app.services.tasks.repository import OPEN_STATUSES
from app.services.tasks.schemas import CreateTaskData, UpdateTaskData
from app.services.uow import REMINDERS_KEY, UnitOfWork
from app.text import shortened

logger = logging.getLogger(__name__)

# Upper bound of tasks.id (BIGINT), so a huge ID is "not found" and not a database error.
TASK_ID_MAX = 2**63 - 1


async def create_task(
    uow: UnitOfWork,
    data: CreateTaskData,
    *,
    created_at: datetime | None = None,
    notion_page_id: str | None = None,
) -> Result:
    """Create a task or meeting linked to the given projects.

    `created_at` and `notion_page_id` are of the page the task was made as in Notion.
    """
    now = uow.clock.now()
    if data.due_at is not None:
        _check_due_range(data.due_at, now)

    projects = await _load_projects(uow, data.project_ids)
    category_id = await _resolve_category(uow, data.category_id, projects)

    rule, due_at = await _recurrence(uow, data.recurrence_rule, data.due_at)

    task = Task(
        title=data.title,
        description=data.description,
        due_at=due_at,
        due_has_time=data.due_has_time,
        kind=data.kind,
        priority=data.priority,
        category_id=category_id,
        recurrence_rule=rule,
        source=data.source,
        source_ref=data.source_ref,
        notion_page_id=notion_page_id,
        created_at=created_at or now,
        updated_at=now,
    )
    uow.tasks.add(task)
    await uow.tasks.link_projects(task, [project.id for project in projects])
    log_id = await uow.record("create_task", task, before=None)
    await plan_reminders(uow, task, data.remind_at)
    message = "Встреча создана" if data.kind == TaskKind.MEETING else "Задача создана"
    return Result(ok=True, message=message, entity_ids=[task.id], action_log_id=log_id)


async def update_task(
    uow: UnitOfWork, task_id: int, data: UpdateTaskData, *, completed_at: datetime | None = None
) -> Result:
    """Apply the passed fields to the user's task; archived tasks are not found.

    `completed_at` is the moment of completion the owner gave for a task that is done
    after the change; without it the moment it became done stays.
    """
    task = await uow.tasks.get_active(task_id) if 0 < task_id <= TASK_ID_MAX else None
    if task is None:
        raise NotFound(f"task {task_id}")
    before = await uow.snapshot(task)
    now = uow.clock.now()

    changes = data.changes()
    project_ids = changes.pop("project_ids", None)
    remind_at: list[datetime] | None = changes.pop("remind_at", None)
    if remind_at and changes.get("status", task.status) not in OPEN_STATUSES:
        raise TaskClosed(f"task {task_id}")
    if "due_at" in changes:
        if changes["due_at"] is None:
            changes.setdefault("due_has_time", False)
        else:
            _check_due_range(changes["due_at"], now)
    if changes.get("recurrence_rule") is not None:
        changes["recurrence_rule"], changes["due_at"] = await _recurrence(
            uow, changes["recurrence_rule"], changes.get("due_at", task.due_at)
        )
    due_at = changes.get("due_at", task.due_at)
    due_has_time = changes.get("due_has_time", task.due_has_time)
    kind = changes.get("kind", task.kind)
    if due_has_time and due_at is None:
        raise InvalidInput("due_has_time needs due_at")
    if kind == TaskKind.MEETING and not due_has_time:
        raise InvalidInput("a meeting needs a date and time")
    if "category_id" in changes and await uow.categories.get(changes["category_id"]) is None:
        raise InvalidInput(f"unknown category {changes['category_id']}")
    projects = await _load_projects(uow, project_ids) if project_ids is not None else None

    becomes_done = changes.get("status") == TaskStatus.DONE and task.status != TaskStatus.DONE
    if "status" in changes:
        if changes["status"] != TaskStatus.DONE:
            changes["completed_at"] = None
        elif task.completed_at is None:
            changes["completed_at"] = now
    if completed_at is not None and changes.get("status", task.status) == TaskStatus.DONE:
        _check_due_range(completed_at, now)
        changes["completed_at"] = completed_at
    old_due, old_has_time = task.due_at, task.due_has_time
    for name, value in changes.items():
        setattr(task, name, value)
    task.updated_at = now
    if projects is not None:
        await uow.tasks.replace_projects(task, [project.id for project in projects])
    extra = None
    if remind_at is not None:
        earlier = await uow.reminders.explicit_waiting(task.id)
        before[REMINDERS_KEY] = [moment.isoformat() for moment in earlier]
        extra = {REMINDERS_KEY: [moment.isoformat() for moment in remind_at]}
    log_id = await uow.record("update_task", task, before=before, extra=extra)
    await move_reminders(uow, task, old_due, old_has_time)
    if remind_at is not None:  # after the move: these moments are for the new date already
        await set_reminders(uow, task, remind_at)
    message = "Встреча изменена" if kind == TaskKind.MEETING else "Задача изменена"
    result = Result(
        ok=True,
        message=message,
        entity_ids=[task.id],
        action_log_id=log_id,
        remind_at=sorted(set(remind_at)) if remind_at is not None else None,
    )
    return await _repeat(uow, task, result) if becomes_done else result


async def update_tasks(
    uow: UnitOfWork, task_ids: list[int], data: UpdateTaskData
) -> Result | PendingAction:
    """Apply one change to several tasks: up to the threshold at once, more after a confirm.

    All tasks are checked first, so a foreign or archived ID changes nothing.
    """
    ids = list(dict.fromkeys(task_ids))
    if not ids:
        raise InvalidInput("no tasks given")
    if len(ids) <= BULK_CONFIRM_THRESHOLD:
        return await _update_many(uow, ids, data)
    for task_id in ids:
        await get_task(uow, task_id)
    return await create_pending(
        uow,
        "update_tasks",
        {"task_ids": ids, "changes": data.model_dump(mode="json", include=data.model_fields_set)},
        summary=f"Изменить задач: {len(ids)}?",
    )


async def _update_many(uow: UnitOfWork, ids: list[int], data: UpdateTaskData) -> Result:
    """One `update_task` per task in the caller's transaction; the first error aborts all."""
    for task_id in ids:
        await update_task(uow, task_id, data)
    return Result(ok=True, message=f"Изменено задач: {len(ids)}", entity_ids=ids)


async def _run_update_tasks(uow: UnitOfWork, arguments: dict[str, Any]) -> Result:
    """Pending executor: arguments are validated again, they may be stale."""
    task_ids = arguments.get("task_ids")
    changes = arguments.get("changes")
    if (
        not isinstance(task_ids, list)
        or not task_ids
        or not all(isinstance(i, int) and not isinstance(i, bool) for i in task_ids)
        or not isinstance(changes, dict)
    ):
        raise InvalidInput("bad bulk update arguments")
    data = UpdateTaskData.model_validate(changes)
    return await _update_many(uow, list(dict.fromkeys(task_ids)), data)


register_tool("update_tasks", _run_update_tasks)


async def complete_task(uow: UnitOfWork, task_id: int) -> Result:
    """Mark the user's task done; completing a done task again changes nothing."""
    task = await uow.tasks.get_active(task_id) if 0 < task_id <= TASK_ID_MAX else None
    if task is None:
        raise NotFound(f"task {task_id}")
    noun = "Встреча" if task.kind == TaskKind.MEETING else "Задача"
    if task.status == TaskStatus.DONE:
        return Result(ok=True, message=f"{noun} уже выполнена", entity_ids=[task.id])
    before = await uow.snapshot(task)
    now = uow.clock.now()
    task.status = TaskStatus.DONE
    task.completed_at = now
    task.updated_at = now
    log_id = await uow.record("complete_task", task, before=before)
    result = Result(
        ok=True, message=f"{noun} выполнена", entity_ids=[task.id], action_log_id=log_id
    )
    return await _repeat(uow, task, result)


async def _repeat(uow: UnitOfWork, task: Task, result: Result) -> Result:
    """Create the next task of a completed recurring one and name its date in the result.

    A task reopened by hand may already have it, then nothing is created.
    """
    if task.recurrence_rule is None or await uow.tasks.next_instance(task.id) is not None:
        return result
    now = uow.clock.now()
    zone = await user_timezone(uow)
    try:
        due_at = next_due(task.recurrence_rule, task.due_at, task.due_has_time, now, zone)
    except InvalidInput:  # a rule saved before rules were checked must not block «done»
        logger.warning("bad recurrence rule", extra={"user_id": uow.user_id})
        return result
    if due_at is None:
        return result
    following = Task(
        title=task.title,
        description=task.description,
        due_at=due_at,
        due_has_time=task.due_has_time,
        kind=task.kind,
        priority=task.priority,
        category_id=task.category_id,
        recurrence_rule=task.recurrence_rule,
        recurrence_parent_id=task.id,
        source=task.source,
        source_ref=task.source_ref,
        created_at=now,
        updated_at=now,
    )
    uow.tasks.add(following)
    await uow.tasks.link_projects(following, await uow.tasks.project_ids(task.id))
    await uow.record("create_task", following, before=None)
    await copy_reminders(uow, task, following)
    when = due_at.astimezone(zone).strftime(
        "%d.%m.%Y %H:%M" if following.due_has_time else "%d.%m.%Y"
    )
    return result.model_copy(
        update={"message": f"{result.message}. Следующая — {when}", "next_task_id": following.id}
    )


async def _recurrence(
    uow: UnitOfWork, rule: str | None, due_at: datetime | None
) -> tuple[str | None, datetime | None]:
    """The checked rule and the due date; a task without one starts at the rule's first day."""
    if rule is None:
        return None, due_at
    zone = await user_timezone(uow)
    now = uow.clock.now()
    rule = normalize_rule(rule, (due_at or now).astimezone(zone).date())
    return rule, due_at or first_due(rule, now, zone)


async def move_to_tomorrow(uow: UnitOfWork, task_id: int) -> Result:
    """Move the open task to tomorrow in the user's time zone, keeping its time.

    A closed task or one already due then is left as it is.
    """
    zone = await user_timezone(uow)
    tomorrow = uow.clock.now().astimezone(zone).date() + timedelta(days=1)
    return await _move(uow, task_id, tomorrow, moved="Перенесено на завтра", same="Срок уже завтра")


async def move_to_day(uow: UnitOfWork, task_id: int, day: date | None) -> Result:
    """Move the open task to the user's local day, keeping its time; None clears the due date.

    A closed task or one already due then is left as it is; a past day is refused.
    """
    if day is not None and day < uow.clock.now().astimezone(await user_timezone(uow)).date():
        raise InvalidInput("the day is in the past")
    return await _move(uow, task_id, day, moved="Срок изменён", same="Срок уже такой")


async def _move(
    uow: UnitOfWork, task_id: int, day: date | None, *, moved: str, same: str
) -> Result:
    task = await get_task(uow, task_id)
    if task.status not in OPEN_STATUSES:
        noun = "Встреча" if task.kind == TaskKind.MEETING else "Задача"
        return Result(ok=True, message=f"{noun} уже закрыта", entity_ids=[task.id])
    due_at = None
    if day is not None:
        due_at = on_day(task.due_at, task.due_has_time, day, await user_timezone(uow))
    if task.due_at == due_at:
        return Result(ok=True, message=same, entity_ids=[task.id])
    has_time = task.due_has_time and due_at is not None
    result = await update_task(uow, task.id, UpdateTaskData(due_at=due_at, due_has_time=has_time))
    return result.model_copy(update={"message": moved})


async def set_priority(uow: UnitOfWork, task_id: int, priority: TaskPriority) -> Result:
    """Change the priority; the same one again changes nothing."""
    task = await get_task(uow, task_id)
    if task.priority == priority:
        return Result(ok=True, message="Приоритет уже такой", entity_ids=[task.id])
    result = await update_task(uow, task.id, UpdateTaskData(priority=priority))
    return result.model_copy(update={"message": "Приоритет изменён"})


async def set_category(uow: UnitOfWork, task_id: int, category_id: int) -> Result:
    """Change the category; the same one again changes nothing."""
    task = await get_task(uow, task_id)
    if task.category_id == category_id:
        return Result(ok=True, message="Категория уже такая", entity_ids=[task.id])
    result = await update_task(uow, task.id, UpdateTaskData(category_id=category_id))
    return result.model_copy(update={"message": "Категория изменена"})


async def delete_task(uow: UnitOfWork, task_id: int) -> PendingAction:
    """Ask to archive the user's task; nothing changes until the action is confirmed."""
    task = await get_task(uow, task_id)
    noun = "встречу" if task.kind == TaskKind.MEETING else "задачу"
    title = shortened(task.title, TITLE_SHOWN_MAX)
    return await create_pending(
        uow, "delete_task", {"task_id": task.id}, summary=f"Удалить {noun} «{title}»?"
    )


async def _archive_task(uow: UnitOfWork, arguments: dict[str, Any]) -> Result:
    """Pending executor: soft delete. Arguments are checked again, the task may have changed."""
    task_id = arguments.get("task_id")
    if not isinstance(task_id, int) or isinstance(task_id, bool):
        raise InvalidInput("task_id must be an integer")
    task = await get_task(uow, task_id)
    log_id = await archive_task(uow, task)
    message = "Встреча удалена" if task.kind == TaskKind.MEETING else "Задача удалена"
    return Result(ok=True, message=message, entity_ids=[task.id], action_log_id=log_id)


register_tool("delete_task", _archive_task)


async def archive_task(uow: UnitOfWork, task: Task) -> int:
    """Soft delete of a task of the user; the ID of the logged action.

    For a deletion the owner has made: confirmed by button, or done in Notion (F-52).
    """
    before = await uow.snapshot(task)
    now = uow.clock.now()
    task.archived_at = now
    task.updated_at = now
    return await uow.record("delete_task", task, before=before)


async def get_task(uow: UnitOfWork, task_id: int) -> Task:
    """The user's task that is not archived, else NotFound."""
    task = await uow.tasks.get_active(task_id) if 0 < task_id <= TASK_ID_MAX else None
    if task is None:
        raise NotFound(f"task {task_id}")
    return task


def _check_due_range(due_at: datetime, now: datetime) -> None:
    earliest = now - timedelta(days=DUE_MAX_PAST_DAYS)
    latest = now + timedelta(days=DUE_MAX_FUTURE_DAYS)
    if not earliest <= due_at <= latest:
        raise InvalidInput("due_at is out of range")


async def _load_projects(uow: UnitOfWork, project_ids: list[int]) -> list[Project]:
    """The user's projects in the given order, duplicates dropped."""
    wanted = list(dict.fromkeys(project_ids))
    found = {project.id: project for project in await uow.projects.get_many(wanted)}
    missing = [project_id for project_id in wanted if project_id not in found]
    if missing:
        raise InvalidInput(f"unknown projects {missing}")
    return [found[project_id] for project_id in wanted]


async def _resolve_category(
    uow: UnitOfWork, category_id: int | None, projects: list[Project]
) -> int:
    if category_id is None:
        category_id = next(
            (p.default_category_id for p in projects if p.default_category_id is not None),
            None,
        )
        if category_id is None:
            raise InvalidInput("category is required when no project has a default one")
    if await uow.categories.get(category_id) is None:
        raise InvalidInput(f"unknown category {category_id}")
    return category_id
