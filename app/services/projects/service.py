"""Projects: finding them by name, creating them, offers for unknown ones.

`propose_project` saves a `create_project` action the owner asked for; the project
appears when it is confirmed. A name or alias belongs to one active project only.

A task naming a project that does not exist is saved without it, and the offer is
a pending action `create_project` with the task ID and the name. Creating the
project is that action's confirmation; picking resolves the action without
creating anything; «Без проекта» drops it. The entry point commits.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from app.config import (
    PROJECT_ALIASES_MAX,
    PROJECT_DESCRIPTION_MAX,
    PROJECT_NAME_MAX,
    PROJECT_PICK_LIMIT,
)
from app.db.models import PendingAction as PendingRow
from app.db.models import Project, ProjectStatus
from app.services.errors import (
    InvalidInput,
    NotFound,
    PendingExpired,
    ProjectArchived,
    ProjectExists,
)
from app.services.pending.service import confirm_pending, create_pending, register_tool
from app.services.results import PendingAction, Result
from app.services.tasks.schemas import UpdateTaskData
from app.services.tasks.service import get_task, update_task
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


async def propose_project(
    uow: UnitOfWork,
    *,
    name: str,
    aliases: Sequence[str] = (),
    default_category_id: int | None = None,
    description: str | None = None,
) -> PendingAction:
    """Ask to create a project; nothing is created until the action is confirmed.

    The summary shows everything that will be saved.
    """
    name = _clean_name(name)
    aliases = _clean_aliases(name, aliases)
    description = _clean_description(description)
    if await _find_namesake(uow, name) is not None:
        raise ProjectExists("a project with this name exists")
    await _check_aliases(uow, aliases)
    summary = [f"Создать проект «{name}»?"]
    if aliases:
        summary.append(f"Псевдонимы: {', '.join(aliases)}")
    if default_category_id is not None:
        category = await uow.categories.get(default_category_id)
        if category is None:
            raise InvalidInput(f"unknown category {default_category_id}")
        summary.append(f"Категория задач: {category.name}")
    if description:
        summary.append(f"Описание: {description}")
    arguments = {
        "name": name,
        "aliases": aliases,
        "default_category_id": default_category_id,
        "description": description,
    }
    return await create_pending(uow, PROJECT_TOOL, arguments, summary="\n".join(summary))


def _clean_name(value: Any) -> str:
    """A project name or alias on one line; raises InvalidInput if empty or too long."""
    name = " ".join(value.split()) if isinstance(value, str) else ""
    if not can_create(name) or "\x00" in name:
        raise InvalidInput(f"name must be 1 to {PROJECT_NAME_MAX} characters")
    return name


def _clean_aliases(name: str, values: Any) -> list[str]:
    """Aliases in the given order without repeats and the project's own name."""
    if not isinstance(values, list | tuple) or len(values) > PROJECT_ALIASES_MAX:
        raise InvalidInput(f"at most {PROJECT_ALIASES_MAX} aliases")
    unique: dict[str, str] = {}
    for alias in map(_clean_name, values):
        unique.setdefault(alias.casefold(), alias)
    unique.pop(name.casefold(), None)
    return list(unique.values())


def _clean_description(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > PROJECT_DESCRIPTION_MAX or "\x00" in value:
        raise InvalidInput(f"description must be up to {PROJECT_DESCRIPTION_MAX} characters")
    return value.strip() or None


async def _find_namesake(uow: UnitOfWork, name: str) -> Project | None:
    """The active project called `name` or having it as an alias; an archived one is an error."""
    project = await uow.projects.get_by_name(name)
    if project is not None and project.status != ProjectStatus.ACTIVE:
        raise ProjectArchived("a project with this name is archived")
    found, _ = await match_projects(uow, [name])
    return project or (found[0] if found else None)


async def create_project(
    uow: UnitOfWork,
    *,
    name: Any,
    aliases: Sequence[str] = (),
    default_category_id: int | None = None,
    status: ProjectStatus = ProjectStatus.ACTIVE,
    description: str | None = None,
    created_at: datetime | None = None,
    notion_page_id: str | None = None,
) -> Project:
    """Create the project, checked and logged; `ProjectExists` if the name or an alias is taken.

    `created_at` and the page are given for a project that was made in Notion.
    """
    name = _clean_name(name)
    aliases = _clean_aliases(name, aliases)
    description = _clean_description(description)
    if await _find_namesake(uow, name) is not None:
        raise ProjectExists("a project with this name exists")
    await _check_aliases(uow, aliases)
    if default_category_id is not None and await uow.categories.get(default_category_id) is None:
        raise InvalidInput("unknown category")
    now = uow.clock.now()
    project = Project(
        name=name,
        aliases=aliases,
        default_category_id=default_category_id,
        status=status,
        description=description,
        notion_page_id=notion_page_id,
        created_at=created_at or now,
        updated_at=now,
    )
    uow.projects.add(project)
    await uow.record("create_project", project, before=None)
    return project


async def _check_aliases(uow: UnitOfWork, aliases: Sequence[str]) -> None:
    taken, _ = await match_projects(uow, aliases)
    if taken:
        raise ProjectExists("an alias is taken by another project")


async def update_project(uow: UnitOfWork, project_id: int, changes: dict[str, Any]) -> None:
    """Change the passed columns of the user's project, all or none; checked as a new one.

    Takes `name`, `aliases`, `default_category_id`, `status` and `description`.
    """
    project = await uow.projects.get(project_id)
    if project is None:
        raise NotFound(f"project {project_id}")
    before = await uow.snapshot(project)
    values = dict(changes)
    name = project.name
    if "name" in values:
        name = values["name"] = _clean_name(values["name"])
    if "aliases" in values:
        values["aliases"] = _clean_aliases(name, values["aliases"])
    if "description" in values:
        values["description"] = _clean_description(values["description"])
    category_id = values.get("default_category_id")
    if category_id is not None and await uow.categories.get(category_id) is None:
        raise InvalidInput(f"unknown category {category_id}")

    # Only a name or alias that is new to the active projects may clash with another one.
    revived = values.get("status") == ProjectStatus.ACTIVE != project.status
    taken: list[str] = []
    if "name" in values or revived:
        namesake = await uow.projects.get_by_name(name)
        if namesake is not None and namesake.id != project.id:
            raise ProjectExists("a project with this name exists")
        taken.append(name)
    if "aliases" in values or revived:
        taken.extend(values.get("aliases", project.aliases))
    found, _ = await match_projects(uow, taken)
    if any(other.id != project.id for other in found):
        raise ProjectExists("a name or alias is taken by another project")

    if all(getattr(project, column) == value for column, value in values.items()):
        return
    for column, value in values.items():
        setattr(project, column, value)
    project.updated_at = uow.clock.now()
    await uow.record("update_project", project, before=before)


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
    return await active_projects(uow)


async def active_projects(uow: UnitOfWork) -> list[Project]:
    """The user's active projects by name, at most PROJECT_PICK_LIMIT: one button each."""
    projects = sorted(await uow.projects.list_active(), key=lambda p: p.name.casefold())
    return projects[:PROJECT_PICK_LIMIT]


async def toggle_project(uow: UnitOfWork, task_id: int, project_id: int | None) -> Result:
    """Link the active project to the task or unlink a linked one; None unlinks them all."""
    linked = await uow.tasks.project_ids((await get_task(uow, task_id)).id)
    if project_id is None:
        wanted: list[int] = []
    elif project_id in linked:
        wanted = [linked_id for linked_id in linked if linked_id != project_id]
    else:
        project = await uow.projects.get(project_id)
        if project is None or project.status != ProjectStatus.ACTIVE:
            raise NotFound(f"project {project_id}")
        wanted = [*linked, project_id]
    if wanted == linked:
        return Result(ok=True, message="Задача уже без проекта", entity_ids=[task_id])
    result = await update_task(uow, task_id, UpdateTaskData(project_ids=wanted))
    message = "Проект добавлен" if len(wanted) > len(linked) else "Проект убран"
    return result.model_copy(update={"message": message})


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
    # Checked again: the arguments may be stale. An offer has only the name and the task.
    project = await _find_namesake(uow, _clean_name(arguments.get("name")))
    created = project is None
    if project is None:
        project = await create_project(
            uow,
            name=arguments.get("name"),
            aliases=arguments.get("aliases", []),
            default_category_id=arguments.get("default_category_id"),
            description=arguments.get("description"),
        )
    if arguments.get("task_id") is None:
        state = "создан" if created else "уже есть"
        return Result(ok=True, message=f"Проект «{project.name}» {state}")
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
