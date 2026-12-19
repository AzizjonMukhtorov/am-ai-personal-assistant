"""Running the tool calls the AI model proposed for one message.

Each call is parsed and checked (`app.services.tools`), its names and dates are
resolved to IDs and UTC, then the task service runs it. Every call has its own
savepoint: a bad call is rolled back and reported, the others still run in the
caller's transaction, which the entry point commits. Tools of later features
(search, projects, messages, settings, task references by text) are reported
as `NotSupported`.
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import ValidationError

from app.config import FALLBACK_CATEGORY
from app.db.models import Project, Task, TaskKind, TaskPriority
from app.services.dates import normalize_due, user_timezone
from app.services.errors import InvalidInput, NotFound, NotSupported, ServiceError
from app.services.results import PendingAction, Result
from app.services.tasks.schemas import CreateTaskData, UpdateTaskData
from app.services.tasks.service import complete_task, create_task, delete_task, update_task
from app.services.tools import (
    CompleteTaskArgs,
    CreateTaskArgs,
    DeleteTaskArgs,
    ParsedCall,
    TaskRef,
    UpdateTaskArgs,
    check_call,
    parse_call,
)
from app.services.uow import UnitOfWork

logger = logging.getLogger(__name__)


class ProposedCall(Protocol):
    """A tool call as the AI client returns it."""

    @property
    def name(self) -> str: ...

    @property
    def arguments(self) -> dict[str, Any]: ...


@dataclass(frozen=True)
class CallOutcome:
    tool: str
    result: Result | PendingAction | None = None
    error: ServiceError | None = None
    # Project names the model gave that match no active project (buttons: F-26).
    unknown_projects: tuple[str, ...] = ()


@dataclass(frozen=True)
class TaskView:
    """A task with the names its card shows."""

    task: Task
    category: str
    projects: list[str]
    timezone: str


async def execute_calls(uow: UnitOfWork, calls: Sequence[ProposedCall]) -> list[CallOutcome]:
    """Run the calls in order; one outcome per call, failures included."""
    outcomes = []
    for call in calls:
        savepoint = await uow.session.begin_nested()
        try:
            outcome = await _execute(uow, call)
        except ServiceError as exc:
            await savepoint.rollback()
            logger.info(
                "tool call %s rejected: %s",
                call.name[:40],
                type(exc).__name__,
                extra={"user_id": uow.user_id, "action": "tool_call_rejected"},
            )
            outcomes.append(CallOutcome(tool=call.name, error=exc))
            continue
        await savepoint.commit()
        outcomes.append(outcome)
    return outcomes


async def task_view(uow: UnitOfWork, task_id: int) -> TaskView:
    """The user's task with its category and project names; NotFound if missing."""
    task = await uow.tasks.get(task_id)
    if task is None:
        raise NotFound(f"task {task_id}")
    category = await uow.categories.get(task.category_id)
    projects = await uow.projects.get_many(await uow.tasks.project_ids(task.id))
    zone = await user_timezone(uow)
    return TaskView(
        task=task,
        category=category.name if category is not None else "",
        projects=sorted((project.name for project in projects), key=str.casefold),
        timezone=zone.key,
    )


async def _execute(uow: UnitOfWork, call: ProposedCall) -> CallOutcome:
    parsed = parse_call(call.name, call.arguments)
    await check_call(uow, parsed)
    args = parsed.args
    if isinstance(args, CreateTaskArgs):
        return await _create(uow, parsed, args)
    if isinstance(args, UpdateTaskArgs):
        data = await _update_data(uow, args)
        return _outcome(parsed, await update_task(uow, _task_id(args.task_ref), data))
    if isinstance(args, CompleteTaskArgs):
        return _outcome(parsed, await complete_task(uow, _task_id(args.task_ref)))
    if isinstance(args, DeleteTaskArgs):
        return _outcome(parsed, await delete_task(uow, _task_id(args.task_ref)))
    raise NotSupported(parsed.name)


def _outcome(parsed: ParsedCall, result: Result | PendingAction) -> CallOutcome:
    return CallOutcome(tool=parsed.name, result=result)


def _task_id(ref: TaskRef) -> int:
    if ref.id is None:
        raise NotSupported("task_ref.query")  # text references: F-28
    return ref.id


async def _create(uow: UnitOfWork, parsed: ParsedCall, args: CreateTaskArgs) -> CallOutcome:
    projects, unknown = await _match_projects(uow, args.projects)
    category_id = await _category_id(uow, args.category) if args.category else None
    if category_id is None and not any(p.default_category_id is not None for p in projects):
        category_id = await _category_id(uow, FALLBACK_CATEGORY)
    due = await normalize_due(uow, args.due) if args.due is not None else None
    try:
        data = CreateTaskData(
            title=args.title,
            description=args.description,
            due_at=due.at if due else None,
            due_has_time=due.has_time if due else False,
            kind=args.kind or TaskKind.TASK,
            priority=args.priority or TaskPriority.MEDIUM,
            category_id=category_id,
            project_ids=[project.id for project in projects],
            recurrence_rule=args.recurrence,
        )
    except ValidationError as exc:
        raise InvalidInput(f"create_task: {exc.error_count()} invalid fields") from None
    result = await create_task(uow, data)
    return CallOutcome(tool=parsed.name, result=result, unknown_projects=tuple(unknown))


async def _update_data(uow: UnitOfWork, args: UpdateTaskArgs) -> UpdateTaskData:
    changes = args.changes
    given = changes.model_fields_set
    fields: dict[str, Any] = {
        name: getattr(changes, name)
        for name in ("title", "description", "kind", "priority", "status")
        if name in given
    }
    if "due" in given:
        if changes.due is None:
            fields["due_at"] = None
        else:
            due = await normalize_due(uow, changes.due)
            fields["due_at"] = due.at
            fields["due_has_time"] = due.has_time
    if "category" in given and changes.category is not None:
        fields["category_id"] = await _category_id(uow, changes.category)
    if "projects" in given and changes.projects is not None:
        projects, unknown = await _match_projects(uow, changes.projects)
        if unknown:
            raise InvalidInput(f"unknown projects: {len(unknown)}")
        fields["project_ids"] = [project.id for project in projects]
    if "recurrence" in given:
        fields["recurrence_rule"] = changes.recurrence
    try:
        return UpdateTaskData(**fields)
    except ValidationError as exc:
        raise InvalidInput(f"update_task: {exc.error_count()} invalid fields") from None


async def _category_id(uow: UnitOfWork, name: str) -> int:
    category = await uow.categories.get_by_name(name)
    if category is None:
        raise InvalidInput("unknown category")
    return category.id


async def _match_projects(uow: UnitOfWork, names: Sequence[str]) -> tuple[list[Project], list[str]]:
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
