"""What an edit made in Notion changes in the bot (F-51, ADR-031).

The page is compared with the record: what differs is what the owner changed, unless the
bot has a change of that property still to be sent. The differences go through the same
service functions, with the same checks, as a change made in Telegram. The text of a
page is data only.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from app.db.models import Project, Task, TaskStatus
from app.notion import mapping
from app.services.errors import ServiceError
from app.services.projects.service import update_project
from app.services.tasks.schemas import UpdateTaskData
from app.services.tasks.service import get_task, update_task
from app.services.uow import UnitOfWork

# Property -> the columns it changes and their new values.
Changes = dict[str, dict[str, Any]]


def task_changes(
    task: Task,
    project_ids: Sequence[int],
    project_pages: Mapping[int, str],
    page: mapping.TaskFields,
) -> Changes:
    """How the page differs from the task. «Создана» and «Источник» are the bot's own.

    An empty title or choice keeps what the task has; an empty description, date or
    relation clears it.
    """
    changes: Changes = {}
    title = page.title.strip()
    if title and title != task.title:
        changes[mapping.TITLE] = {"title": title}
    description = _text(page.description)
    if description != _text(task.description):
        changes[mapping.DESCRIPTION] = {"description": description}
    for name, column, value in (
        (mapping.STATUS, "status", page.status),
        (mapping.PRIORITY, "priority", page.priority),
        (mapping.KIND, "kind", page.kind),
        (mapping.CATEGORY, "category_id", page.category_id),
    ):
        if value is not None and value != getattr(task, column):
            changes[name] = {column: value}
    if (page.due_at, page.due_has_time) != (task.due_at, task.due_has_time):
        changes[mapping.DUE] = {"due_at": page.due_at, "due_has_time": page.due_has_time}
    done = (page.status or task.status) == TaskStatus.DONE
    if done and page.completed_at is not None and page.completed_at != task.completed_at:
        changes[mapping.COMPLETED] = {"completed_at": page.completed_at}
    # A project without a page cannot be among the links, so its absence says nothing.
    wanted = set(page.project_ids) | (set(project_ids) - set(project_pages))
    if wanted != set(project_ids):
        changes[mapping.PROJECTS] = {"project_ids": sorted(wanted)}
    return changes


def project_changes(project: Project, page: mapping.ProjectFields) -> Changes:
    """How the page differs from the project. An empty name or status keeps the old one."""
    changes: Changes = {}
    name = " ".join(page.name.split())
    if name and name != project.name:
        changes[mapping.TITLE] = {"name": name}
    if list(page.aliases) != list(project.aliases):
        changes[mapping.ALIASES] = {"aliases": list(page.aliases)}
    if page.default_category_id != project.default_category_id:
        changes[mapping.CATEGORY] = {"default_category_id": page.default_category_id}
    if page.status is not None and page.status != project.status:
        changes[mapping.STATUS] = {"status": page.status}
    description = _text(page.description)
    if description != _text(project.description):
        changes[mapping.DESCRIPTION] = {"description": description}
    return changes


async def apply_changes(
    uow: UnitOfWork, entity_type: str, entity_id: int, changes: Changes
) -> tuple[bool, list[str]]:
    """Apply what can be applied; whether anything was and the refused properties.

    All go at once. If the service refuses that, it is found out which of them go together,
    and those are applied as one change: applied apart, one could make the service set what
    the page says itself, such as the date of completion.
    """
    if await _attempt(uow, entity_type, entity_id, changes):
        return True, []
    taken: Changes = {}
    left = dict(changes)
    progress = True
    while progress:  # a meeting needs its time first
        progress = False
        for name in list(left):
            more = {**taken, name: left[name]}
            if await _attempt(uow, entity_type, entity_id, more, keep=False):
                taken = more
                del left[name]
                progress = True
    applied = bool(taken) and await _attempt(uow, entity_type, entity_id, taken)
    return applied, sorted(left)


async def _attempt(
    uow: UnitOfWork, entity_type: str, entity_id: int, changes: Changes, *, keep: bool = True
) -> bool:
    """Apply the changes in a savepoint; False if they are refused. Without `keep` only try."""
    values = {column: value for part in changes.values() for column, value in part.items()}
    # What the page says is marked, so that it is not queued back to Notion.
    uow.from_page[entity_type, entity_id] = set(values)
    try:
        async with uow.session.begin_nested() as savepoint:
            if entity_type == "project":
                await update_project(uow, entity_id, values)
            else:
                await _update_task(uow, entity_id, values)
            if not keep:
                await savepoint.rollback()
    except (ServiceError, ValueError):
        return False
    finally:
        del uow.from_page[entity_type, entity_id]
    return True


async def _update_task(uow: UnitOfWork, task_id: int, values: dict[str, Any]) -> None:
    completed_at = values.pop("completed_at", None)
    for text in (values.get("title"), values.get("description")):
        if text is not None and "\x00" in text:
            raise ValueError("a NUL character cannot be stored")
    if not values:  # only the date of completion, of a task that is to stay done
        if (await get_task(uow, task_id)).status != TaskStatus.DONE:
            raise ValueError("the task is not done")
        values = {"status": TaskStatus.DONE}
    await update_task(uow, task_id, UpdateTaskData(**values), completed_at=completed_at)


def _text(value: str | None) -> str | None:
    return (value or "").strip() or None
