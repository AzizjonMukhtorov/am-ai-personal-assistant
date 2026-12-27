"""What an edit made in Notion changes in the bot (F-51, ADR-031).

The page is compared with the record: what differs is what the owner changed, unless the
bot has a change of that property still to be sent. The differences go through the same
service functions, with the same checks, as a change made in Telegram. So does a page the
owner has made: it becomes a task. The text of a page is data only.
"""

from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import Any

from app.config import FALLBACK_CATEGORY
from app.db.models import ActionLog, Project, Task, TaskStatus
from app.notion import mapping
from app.services.errors import ServiceError
from app.services.notion import queued
from app.services.notion.repository import UNSENT
from app.services.projects.service import create_project, update_project
from app.services.tasks.schemas import CreateTaskData, UpdateTaskData
from app.services.tasks.service import archive_task, create_task, get_task, update_task
from app.services.undo.service import undo
from app.services.uow import UnitOfWork

# Property -> the columns it changes and their new values.
Changes = dict[str, dict[str, Any]]
Change = Callable[[dict[str, Any]], Awaitable[None]]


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
    """Apply what can be applied; whether anything was and the refused properties."""

    async def change(values: dict[str, Any]) -> None:
        # What the page says is marked, so that it is not queued back to Notion.
        with _from_page(uow, entity_type, entity_id, values):
            if entity_type == "project":
                await update_project(uow, entity_id, values)
            else:
                await _update_task(uow, entity_id, values)

    return await _apply(uow, changes, change)


async def archive_from_page(uow: UnitOfWork, task: Task, left: Mapping[int, set[str]]) -> None:
    """The owner moved the page of the task to the trash of Notion: the task is archived.

    Nothing is queued for it, and what was queued is dropped: the page takes no changes. What
    was still to be sent is noted at the logged deletion, for the return. Values that are only
    to be written again (F-53) wait for it in the queue.
    """
    queue = await uow.outbox.rows("task", task.id)
    rows = [row for row in queue if queued.refilled(row) is None]
    await uow.outbox.try_afresh([row.id for row in queue if row not in rows])
    logged = await uow.outbox.logged("task", task.id) if rows else []
    names = {name for row in rows for name in queued.unsent(row, rows, logged, left)}
    unsent = {
        name: [log.id for log in queued.behind(name, rows, logged, left)]
        for name in sorted(names - {queued.TRASH})
    }
    with _from_page(uow, "task", task.id, ["archived_at"]):
        await archive_task(uow, task)
    if unsent:
        await uow.outbox.note_unsent("task", task.id, unsent)
    await uow.outbox.delete([row.id for row in rows])


async def restore_from_page(uow: UnitOfWork, task: Task, deletion: ActionLog) -> None:
    """The owner took the page of the deleted task out of the trash: the deletion is undone.

    The page is back already, so only what was not sent before the deletion is queued.
    """
    unsent = (deletion.after or {}).get(UNSENT)
    with _from_page(uow, "task", task.id, ["archived_at"]):
        await undo(uow, deletion.id)
    if unsent:
        await uow.outbox.queue(await uow.outbox.note_unsent("task", task.id, unsent))


async def create_from_page(
    uow: UnitOfWork, page_id: str, page: mapping.TaskPage
) -> tuple[int | None, list[str]]:
    """Create the task of a page the owner made; its ID and the refused properties.

    What the page leaves empty gets the defaults of a task from Telegram. They are not
    written to the page: the owner may be filling it in at this moment.
    """
    task_id: int | None = None

    async def create(values: dict[str, Any]) -> None:
        nonlocal task_id
        closed: dict[str, Any] = {
            name: values.pop(name) for name in ("status", "completed_at") if name in values
        }
        if "completed_at" in closed and closed.get("status") != TaskStatus.DONE:
            raise ValueError("the task is not done")
        _check_text(values)
        projects = await uow.projects.get_many(values.get("project_ids", []))
        if "category_id" not in values and all(p.default_category_id is None for p in projects):
            category = await uow.categories.get_by_name(FALLBACK_CATEGORY)
            values["category_id"] = None if category is None else category.id
        with _from_page(uow, "task", None, queued.TASK_PROPERTIES):
            result = await create_task(
                uow,
                CreateTaskData(**values),
                created_at=min(page.created_at, uow.clock.now()),
                notion_page_id=page_id,
            )
        [task_id] = result.entity_ids
        if closed.get("status", TaskStatus.TODO) != TaskStatus.TODO:
            with _from_page(uow, "task", task_id, closed):
                await _update_task(uow, task_id, closed)

    created, refused = await _apply(uow, _new_task(page.fields), create)
    return task_id if created else None, refused


async def create_project_from_page(
    uow: UnitOfWork, page_id: str, page: mapping.ProjectFields, created_at: datetime
) -> tuple[int | None, list[str]]:
    """Create the project of a page the owner made; its ID and the refused properties.

    As with a task, what the page leaves empty is not written to it.
    """
    project_id: int | None = None

    async def create(values: dict[str, Any]) -> None:
        nonlocal project_id
        if "name" not in values:
            raise ValueError("a project needs a name")
        with _from_page(uow, "project", None, queued.PROJECT_PROPERTIES):
            project = await create_project(
                uow,
                **values,
                created_at=min(created_at, uow.clock.now()),
                notion_page_id=page_id,
            )
        project_id = project.id

    changes: Changes = {
        mapping.TITLE: {"name": page.name},
        mapping.ALIASES: {"aliases": list(page.aliases) or None},
        mapping.CATEGORY: {"default_category_id": page.default_category_id},
        mapping.STATUS: {"status": page.status},
        mapping.DESCRIPTION: {"description": _text(page.description)},
    }
    created, refused = await _apply(uow, _given(changes), create)
    return project_id if created else None, refused


def readable[T](
    page: Mapping[str, Any], parse: Callable[[Mapping[str, Any]], T]
) -> tuple[T, list[str]]:
    """The page as read, with what cannot be read taken for empty, and the names of that."""
    properties = dict(page["properties"])
    skipped: list[str] = []
    while True:
        try:
            return parse({**page, "properties": properties}), skipped
        except mapping.MappingError as error:
            name = str(error).split(":")[0]
            if name in skipped or name not in properties:
                raise
            kind = properties[name]["type"]
            empty: list[Any] | None = [] if kind in ("title", "rich_text", "relation") else None
            properties[name] = {"type": kind, kind: empty}
            skipped.append(name)


def _new_task(page: mapping.TaskFields) -> Changes:
    """What the page says of a task that does not exist yet; empty properties are left out."""
    changes: Changes = {
        mapping.TITLE: {"title": page.title},
        mapping.DESCRIPTION: {"description": _text(page.description)},
        mapping.STATUS: {"status": page.status},
        mapping.PRIORITY: {"priority": page.priority},
        mapping.KIND: {"kind": page.kind},
        mapping.CATEGORY: {"category_id": page.category_id},
        mapping.PROJECTS: {"project_ids": list(page.project_ids) or None},
        mapping.DUE: {"due_at": page.due_at, "due_has_time": page.due_has_time},
        mapping.COMPLETED: {
            "completed_at": page.completed_at if page.status == TaskStatus.DONE else None
        },
    }
    return _given(changes)


def _given(changes: Changes) -> Changes:
    """Without the properties the page leaves empty."""
    return {
        name: values
        for name, values in changes.items()
        if next(iter(values.values())) is not None  # the first column of each says it all
    }


async def _apply(uow: UnitOfWork, changes: Changes, change: Change) -> tuple[bool, list[str]]:
    """Make the change with all that can be taken; whether it was made and what is refused.

    All go at once. If the service refuses that, it is found out which of them go together,
    and those are applied as one change: applied apart, one could make the service set what
    the page says itself, such as the date of completion.
    """
    if await _attempt(uow, changes, change):
        return True, []
    taken: Changes = {}
    left = dict(changes)
    progress = True
    while progress:  # a meeting needs its time first
        progress = False
        for name in list(left):
            more = {**taken, name: left[name]}
            if await _attempt(uow, more, change, keep=False):
                taken = more
                del left[name]
                progress = True
    applied = bool(taken) and await _attempt(uow, taken, change)
    return applied, sorted(left)


async def _attempt(uow: UnitOfWork, changes: Changes, change: Change, *, keep: bool = True) -> bool:
    """Make the change in a savepoint; False if it is refused. Without `keep` only try."""
    values = {column: value for part in changes.values() for column, value in part.items()}
    try:
        async with uow.session.begin_nested() as savepoint:
            await change(values)
            if not keep:
                await savepoint.rollback()
    except (ServiceError, ValueError):
        return False
    return True


@contextmanager
def _from_page(
    uow: UnitOfWork, entity_type: str, entity_id: int | None, columns: Iterable[str]
) -> Iterator[None]:
    """Mark the columns as taken from the page for the changes recorded inside."""
    uow.from_page[entity_type, entity_id] = set(columns)
    try:
        yield
    finally:
        del uow.from_page[entity_type, entity_id]


async def _update_task(uow: UnitOfWork, task_id: int, values: dict[str, Any]) -> None:
    completed_at = values.pop("completed_at", None)
    _check_text(values)
    if not values:  # only the date of completion, of a task that is to stay done
        if (await get_task(uow, task_id)).status != TaskStatus.DONE:
            raise ValueError("the task is not done")
        values = {"status": TaskStatus.DONE}
    await update_task(uow, task_id, UpdateTaskData(**values), completed_at=completed_at)


def _check_text(values: Mapping[str, Any]) -> None:
    if any("\x00" in (values.get(name) or "") for name in ("title", "description")):
        raise ValueError("a NUL character cannot be stored")


def _text(value: str | None) -> str | None:
    return (value or "").strip() or None
