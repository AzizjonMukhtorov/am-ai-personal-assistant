"""Task scenarios. The entry point commits; see ADR-011."""

from datetime import timedelta

from app.config import DUE_MAX_FUTURE_DAYS, DUE_MAX_PAST_DAYS
from app.db.models import Project, Task, TaskKind
from app.services.errors import InvalidInput
from app.services.results import Result
from app.services.tasks.schemas import CreateTaskData
from app.services.uow import UnitOfWork


async def create_task(uow: UnitOfWork, data: CreateTaskData) -> Result:
    """Create a task or meeting linked to the given projects."""
    now = uow.clock.now()
    if data.due_at is not None:
        earliest = now - timedelta(days=DUE_MAX_PAST_DAYS)
        latest = now + timedelta(days=DUE_MAX_FUTURE_DAYS)
        if not earliest <= data.due_at <= latest:
            raise InvalidInput("due_at is out of range")

    projects = await _load_projects(uow, data.project_ids)
    category_id = await _resolve_category(uow, data.category_id, projects)

    task = Task(
        title=data.title,
        description=data.description,
        due_at=data.due_at,
        due_has_time=data.due_has_time,
        kind=data.kind,
        priority=data.priority,
        category_id=category_id,
        recurrence_rule=data.recurrence_rule,
        source=data.source,
        source_ref=data.source_ref,
        created_at=now,
        updated_at=now,
    )
    uow.tasks.add(task)
    await uow.tasks.link_projects(task, [project.id for project in projects])
    log_id = await uow.record("create_task", task, before=None)
    message = "Встреча создана" if data.kind == TaskKind.MEETING else "Задача создана"
    return Result(ok=True, message=message, entity_ids=[task.id], action_log_id=log_id)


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
