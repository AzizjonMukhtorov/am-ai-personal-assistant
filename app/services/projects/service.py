"""Unknown project offers: create it, pick an existing one, or leave the task alone.

A task naming a project that does not exist is saved without it, and the offer is
a pending action `create_project` with the task ID and the name. Creating the
project is that action's confirmation; picking resolves the action without
creating anything; «Без проекта» drops it. The entry point commits.
"""

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from app.config import PROJECT_NAME_MAX, PROJECT_PICK_LIMIT
from app.db.models import PendingAction as PendingRow
from app.db.models import Project, ProjectStatus
from app.services.errors import InvalidInput, NotFound, PendingExpired, ProjectArchived
from app.services.pending.service import confirm_pending, create_pending, register_tool
from app.services.results import PendingAction, Result
from app.services.tasks.schemas import UpdateTaskData
from app.services.tasks.service import update_task
from app.services.uow import UnitOfWork

PROJECT_TOOL = "create_project"
DONE_MESSAGE = "Действие уже выполнено"


async def match_projects(uow: UnitOfWork, names: Sequence[str]) -> tuple[list[Project], list[str]]:
    """Active projects by name or alias, ignoring case; the names that matched none."""
    by_name: dict[str, Project] = {}
    for project in await uow.projects.list_active():
        for alias in [*(project.aliases or ()), project.name]:  # the name wins over an alias
            by_name[alias.casefold()] = project
    found: dict[int, Project] = {}
    unknown: list[str] = []
    for name in names:
        match = by_name.get(name.casefold())
        if match is None:
            unknown.append(name)
        else:
            found.setdefault(match.id, match)
    return list(found.values()), unknown


async def offer_project(uow: UnitOfWork, task_id: int, name: str) -> PendingAction:
    """Save the offer for one unknown project name; nothing is created yet."""
    return await create_pending(
        uow, PROJECT_TOOL, {"name": name, "task_id": task_id}, summary=f"Создать проект «{name}»?"
    )


def can_create(name: str) -> bool:
    """Whether «Создать» is offered for this name: not longer than PROJECT_NAME_MAX."""
    return 0 < len(name.strip()) <= PROJECT_NAME_MAX


async def create_offered_project(uow: UnitOfWork, pending_id: UUID) -> Result:
    """«Создать»: confirm the offer, which creates the project and links the task."""
    await _offer(uow, pending_id, allow_resolved=True)
    return await confirm_pending(uow, pending_id)


async def project_choices(uow: UnitOfWork, pending_id: UUID) -> list[Project]:
    """«Выбрать»: the user's active projects by name, at most PROJECT_PICK_LIMIT."""
    await _offer(uow, pending_id)
    projects = sorted(await uow.projects.list_active(), key=lambda p: p.name.casefold())
    return projects[:PROJECT_PICK_LIMIT]


async def choose_project(uow: UnitOfWork, pending_id: UUID, project_id: int) -> Result:
    """Link the picked active project to the offer's task and close the offer."""
    row = await _offer(uow, pending_id, allow_resolved=True)
    if row is None:
        return Result(ok=True, message=DONE_MESSAGE)
    project = await uow.projects.get(project_id)
    if project is None or project.status != ProjectStatus.ACTIVE:
        raise NotFound(f"project {project_id}")
    result = await _link(uow, _task_id(row.arguments), project)
    row.resolved_at = uow.clock.now()
    await uow.session.flush()
    return result


async def skip_project(uow: UnitOfWork, pending_id: UUID) -> Result:
    """«Без проекта»: drop the offer, the task stays as it is."""
    row = await _offer(uow, pending_id, allow_resolved=True)
    if row is None:
        return Result(ok=True, message=DONE_MESSAGE)
    await uow.pending.delete(row)
    return Result(ok=True, message="Задача оставлена без проекта")


async def _offer(
    uow: UnitOfWork, pending_id: UUID, *, allow_resolved: bool = False
) -> PendingRow | None:
    """The open offer; None if it is resolved and that is allowed."""
    row = await uow.pending.get(pending_id)
    if row is None or row.tool_name != PROJECT_TOOL:
        raise NotFound(f"project offer {pending_id}")
    if row.resolved_at is not None:
        if not allow_resolved:
            raise NotFound(f"project offer {pending_id}")
        return None
    if row.expires_at <= uow.clock.now():
        raise PendingExpired(f"project offer {pending_id}")
    return row


async def _create_project(uow: UnitOfWork, arguments: dict[str, Any]) -> Result:
    """Pending executor: a project made meanwhile under the same name is reused."""
    name = arguments.get("name")
    if not isinstance(name, str) or not can_create(name):
        raise InvalidInput(f"name must be 1 to {PROJECT_NAME_MAX} characters")
    name = name.strip()
    project = await uow.projects.get_by_name(name)
    if project is not None and project.status != ProjectStatus.ACTIVE:
        raise ProjectArchived("a project with this name is archived")
    if project is None:
        now = uow.clock.now()
        project = Project(name=name, aliases=[], created_at=now, updated_at=now)
        uow.projects.add(project)
        await uow.record("create_project", project, before=None)
    if arguments.get("task_id") is None:
        return Result(ok=True, message=f"Проект «{project.name}» создан", entity_ids=[])
    return await _link(uow, _task_id(arguments), project)


register_tool(PROJECT_TOOL, _create_project)


def _task_id(arguments: dict[str, Any]) -> int:
    task_id = arguments.get("task_id")
    if not isinstance(task_id, int) or isinstance(task_id, bool):
        raise InvalidInput("task_id must be an integer")
    return task_id


async def _link(uow: UnitOfWork, task_id: int, project: Project) -> Result:
    """Add the project to the task's projects through `update_task` (logged, undoable)."""
    current = await uow.tasks.project_ids(task_id)
    if project.id not in current:
        await update_task(uow, task_id, UpdateTaskData(project_ids=[*current, project.id]))
    return Result(
        ok=True, message=f"Задача привязана к проекту «{project.name}»", entity_ids=[task_id]
    )
