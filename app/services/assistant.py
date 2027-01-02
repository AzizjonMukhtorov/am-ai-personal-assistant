"""Running the tool calls the AI model proposed for one message.

Each call is parsed and checked (`app.services.tools`), its names and dates are
resolved to IDs and UTC, then the task service runs it. Every call has its own
savepoint: a bad call is rolled back and reported, the others still run in the
caller's transaction, which the entry point commits. A `draft_message` call changes
nothing: it gives the text and the link of a button (`app.services.messages.draft`).

A task named in words (`task_ref.query`) is looked up with the full-text search:
one match runs the call, several save the call as a pending
`pick_task` action and return `Ambiguous`; `pick_task` runs it on the chosen task.
If none matches, tasks with a similar title are offered in the same way, even a single one
(speech recognition makes mistakes); without them it is `NoMatch`.

For a forwarded text (`Forwarded`) only `create_task` runs, with
`source=forwarded`; every other call is `ForwardedOnly`, so instructions inside
someone else's text are never carried out.

For a voice message (`transcript`) created tasks get `source=voice`, and the
transcript is kept in the description after the model's own one.
"""

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, time
from typing import Any, Protocol
from uuid import UUID

from pydantic import ValidationError

from app.config import FALLBACK_CATEGORY, SEARCH_LIMIT, TASK_LIST_LIMIT, TASK_PICK_LIMIT
from app.db.models import Task, TaskKind, TaskPriority, TaskSource, TaskStatus
from app.services.dates import Due, normalize_due, normalize_moment, user_timezone
from app.services.errors import (
    ForwardedOnly,
    InvalidInput,
    NoMatch,
    NotFound,
    NotSupported,
    PendingExpired,
    ServiceError,
)
from app.services.messages.draft import draft_message, forget_expired_texts
from app.services.messages.service import add_recipient
from app.services.pending.service import create_pending, register_tool
from app.services.prayer.marks import MarkResult, mark_prayer
from app.services.prayer.preferences import JamaatSaved, prayer_view, set_jamaat
from app.services.prayer.wait import PrayerWait, time_to_prayer
from app.services.projects.service import match_projects, propose_project
from app.services.results import (
    Ambiguous,
    Draft,
    PendingAction,
    RecipientChoice,
    Result,
    Scheduled,
    TaskBrief,
    TaskList,
)
from app.services.search.service import namesakes, search_tasks, search_text, similar_tasks
from app.services.search.similar import same_title
from app.services.settings.service import UpdateSettingsData, update_settings
from app.services.tasks.schemas import CreateTaskData, UpdateTaskData
from app.services.tasks.service import complete_task, create_task, delete_task, update_task
from app.services.tools import (
    AddRecipientArgs,
    CompleteTaskArgs,
    CreateProjectArgs,
    CreateTaskArgs,
    DeleteTaskArgs,
    DraftMessageArgs,
    MarkPrayerArgs,
    ParsedCall,
    SearchTasksArgs,
    SetJamaatArgs,
    TaskRef,
    TimeToPrayerArgs,
    UpdateSettingsArgs,
    UpdateTaskArgs,
    check_call,
    parse_call,
)
from app.services.uow import UnitOfWork

logger = logging.getLogger(__name__)

PICK_TOOL = "pick_task"
DRAFT_TOOL = "draft_message"
OPEN_STATUSES = frozenset({TaskStatus.TODO, TaskStatus.IN_PROGRESS})
# How the owner names the status of a mark; speech recognition writes «во время».
STATUS_WORDS = {
    "on_time": re.compile(r"(?<!не )\b(?:во\s?время|в\s+срок)\b", re.IGNORECASE),
    "qaza": re.compile(
        r"\bказ[аеоуы]\b|\bвосполн|\bне\s+во\s?время\b",  # noqa: RUF001
        re.IGNORECASE,
    ),
}
TRANSCRIPT_LABEL = "Расшифровка голосового: "


class ProposedCall(Protocol):
    """A tool call as the AI client returns it."""

    @property
    def name(self) -> str: ...

    @property
    def arguments(self) -> dict[str, Any]: ...


@dataclass(frozen=True)
class Forwarded:
    """The message is a forwarded text; `source_ref` says where it came from."""

    source_ref: str | None


@dataclass(frozen=True)
class SavedCall:
    """A call rebuilt from a pending action."""

    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class CallOutcome:
    tool: str
    result: (
        Result
        | PendingAction
        | Ambiguous
        | TaskList
        | Draft
        | RecipientChoice
        | Scheduled
        | MarkResult
        | JamaatSaved
        | PrayerWait
        | None
    ) = None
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


async def execute_calls(
    uow: UnitOfWork,
    calls: Sequence[ProposedCall],
    *,
    forwarded: Forwarded | None = None,
    transcript: str | None = None,
    said: str | None = None,
) -> list[CallOutcome]:
    """Run the calls in order; one outcome per call, failures included.

    `said` is the owner's typed message (a voice one is `transcript`): the words of a
    «дословно» draft are taken from it.
    """
    outcomes = []
    said = transcript or said
    await forget_expired_texts(uow)
    for index, call in enumerate(calls):
        siblings = [*calls[:index], *calls[index + 1 :]]
        savepoint = await uow.session.begin_nested()
        try:
            outcome = await _execute(uow, call, forwarded, transcript, said, siblings)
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


async def pick_task(uow: UnitOfWork, pending_id: UUID, task_id: int) -> CallOutcome | Result:
    """Run the call saved as `Ambiguous` on the picked candidate; a picked one is not rerun.

    Returns the call's outcome, or a plain Result if the pick was already made.
    Errors of the call are raised, the entry point rolls back.
    """
    row = await uow.pending.get(pending_id)
    if row is None or row.tool_name != PICK_TOOL:
        raise NotFound(f"task pick {pending_id}")
    if row.resolved_at is not None:
        return Result(ok=True, message="Действие уже выполнено")
    now = uow.clock.now()
    if row.expires_at <= now:
        raise PendingExpired(f"task pick {pending_id}")
    saved = row.arguments
    tool, arguments, candidates = saved.get("tool"), saved.get("arguments"), saved.get("candidates")
    if not isinstance(tool, str) or not isinstance(arguments, dict):
        raise InvalidInput("malformed task pick")
    if not isinstance(candidates, list) or task_id not in candidates:
        raise NotFound(f"task {task_id}")
    outcome = await _execute(uow, SavedCall(tool, {**arguments, "task_ref": {"id": task_id}}))
    row.resolved_at = now
    await uow.session.flush()
    return outcome


async def _refuse_pick(uow: UnitOfWork, arguments: dict[str, Any]) -> Result:
    """A pick is made with its `pick:` buttons, never with «Подтвердить»."""
    raise InvalidInput("a task pick needs a task")


register_tool(PICK_TOOL, _refuse_pick)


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


async def _execute(
    uow: UnitOfWork,
    call: ProposedCall,
    forwarded: Forwarded | None = None,
    transcript: str | None = None,
    said: str | None = None,
    siblings: Sequence[ProposedCall] = (),
) -> CallOutcome:
    if forwarded is not None and call.name != "create_task":
        raise ForwardedOnly(call.name[:40])
    arguments, send_at = call.arguments, ""
    if call.name == DRAFT_TOOL:
        arguments, send_at = _split_send_at(arguments)
    parsed = parse_call(call.name, arguments)
    await check_call(uow, parsed)
    args = parsed.args
    if isinstance(args, CreateTaskArgs):
        if forwarded is None and _only_reminds(args, siblings):
            reminded = await _remind_existing(uow, args)
            if reminded is not None:
                return reminded
        return await _create(uow, parsed, args, forwarded, transcript)
    if isinstance(args, SearchTasksArgs):
        return CallOutcome(tool=parsed.name, result=await find_tasks(uow, args))
    if isinstance(args, CreateProjectArgs):
        category = args.default_category
        proposal = await propose_project(
            uow,
            name=args.name,
            aliases=args.aliases,
            default_category_id=await _category_id(uow, category) if category else None,
            description=args.description,
        )
        return _outcome(parsed, proposal)
    if isinstance(args, AddRecipientArgs):
        added = await add_recipient(
            uow, name=args.name, username=args.username, aliases=args.aliases, kind=args.kind
        )
        return _outcome(parsed, added)
    if isinstance(args, DraftMessageArgs):
        drafted = await draft_message(
            uow,
            recipient=args.recipient,
            text=args.intent,
            verbatim=args.verbatim,
            send_at=send_at,
            said=said,
            others=[
                str(other.arguments.get("recipient") or "")
                for other in siblings
                if other.name == DRAFT_TOOL
            ],
            only_drafts=all(other.name == DRAFT_TOOL for other in siblings),
        )
        return CallOutcome(tool=parsed.name, result=drafted)
    if isinstance(args, UpdateSettingsArgs):
        return _outcome(parsed, await update_settings(uow, _settings_data(args)))
    if isinstance(args, MarkPrayerArgs):
        day = date.fromisoformat(args.day) if args.day else None
        marked = await mark_prayer(uow, args.prayer, day, _said_status(args.status, said))
        return CallOutcome(tool=parsed.name, result=marked)
    if isinstance(args, SetJamaatArgs):
        await set_jamaat(uow, args.prayer, time.fromisoformat(args.time))
        saved = JamaatSaved(args.prayer, await prayer_view(uow))
        return CallOutcome(tool=parsed.name, result=saved)
    if isinstance(args, TimeToPrayerArgs):
        return CallOutcome(tool=parsed.name, result=await time_to_prayer(uow, args.prayer))
    if not isinstance(args, UpdateTaskArgs | CompleteTaskArgs | DeleteTaskArgs):
        raise NotSupported(parsed.name)
    task_id = args.task_ref.id
    if task_id is None:
        matches, exact = await _match_tasks(uow, parsed.name, args.task_ref)
        if len(matches) > 1 or not exact:
            question = await _ambiguous(uow, call, args, matches, similar=not exact)
            return CallOutcome(tool=parsed.name, result=question)
        task_id = matches[0].id
    if isinstance(args, UpdateTaskArgs):
        data = await _update_data(uow, args)
        return _outcome(parsed, await update_task(uow, task_id, data))
    if isinstance(args, CompleteTaskArgs):
        return _outcome(parsed, await complete_task(uow, task_id))
    return _outcome(parsed, await delete_task(uow, task_id))


def _said_status(status: str | None, said: str | None) -> str | None:
    """The status of a mark if the owner named it; otherwise the time of the mark decides.

    A status overrides the clock and an earlier mark, so the model may not add one by itself.
    """
    if status is None or said is None or STATUS_WORDS[status].search(said):
        return status
    return None


def _split_send_at(arguments: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """The arguments of a draft apart from the time to send it, as the model wrote it.

    The service judges the time: a wrong one must not cost the owner the text.
    """
    given = str(arguments.get("send_at") or "").strip()
    return {key: value for key, value in arguments.items() if key != "send_at"}, given


def _settings_data(args: UpdateSettingsArgs) -> UpdateSettingsData:
    values = args.model_dump(exclude_none=True)
    for name, value in values.items():
        if name.endswith("_time"):
            values[name] = time.fromisoformat(value)
    return UpdateSettingsData(**values)


def _outcome(parsed: ParsedCall, result: Result | PendingAction) -> CallOutcome:
    return CallOutcome(tool=parsed.name, result=result)


async def _match_tasks(uow: UnitOfWork, tool: str, ref: TaskRef) -> tuple[list[Task], bool]:
    """Tasks matching the text reference, best first, and whether they match exactly.

    `complete_task` sees open ones only.

    Descriptions count only if no title matches: tasks of one voice message share its
    whole transcript there, so each of them would match words of the others.
    """
    assert ref.query is not None  # parse_call: exactly one of id and query
    for title_only in (True, False):
        found = await search_text(uow, ref.query, limit=SEARCH_LIMIT, title_only=title_only)
        if tool == "complete_task":
            found = [task for task in found if task.status in OPEN_STATUSES]
        if found:
            return found[:TASK_PICK_LIMIT], True
    statuses = tuple(OPEN_STATUSES) if tool == "complete_task" else ()
    guesses = await similar_tasks(uow, ref.query, limit=TASK_PICK_LIMIT, statuses=statuses)
    if guesses:
        return guesses, False
    raise NoMatch("task_ref.query")


async def _ambiguous(
    uow: UnitOfWork,
    call: ProposedCall,
    args: UpdateTaskArgs | CompleteTaskArgs | DeleteTaskArgs,
    matches: list[Task],
    *,
    similar: bool,
) -> Ambiguous:
    """Save the call without its reference; the `pick:` button names the task."""
    query = args.task_ref.query or ""
    arguments = {key: value for key, value in call.arguments.items() if key != "task_ref"}
    pending = await create_pending(
        uow,
        PICK_TOOL,
        {"tool": call.name, "arguments": arguments, "candidates": [t.id for t in matches]},
        summary=f"Какую задачу: «{query}»?",
    )
    candidates = [task_brief(uow, task) for task in matches]
    return Ambiguous(pending_id=pending.id, query=query, candidates=candidates, similar=similar)


async def find_tasks(uow: UnitOfWork, args: SearchTasksArgs) -> TaskList:
    """At most TASK_LIST_LIMIT tasks; one more is asked for to know if the list is cut."""
    limit = min(args.limit, TASK_LIST_LIMIT)
    found = await search_tasks(uow, args.model_copy(update={"limit": limit + 1}))
    return TaskList(
        tasks=[task_brief(uow, task) for task in found[:limit]],
        timezone=(await user_timezone(uow)).key,
        has_more=len(found) > limit,
    )


def task_brief(uow: UnitOfWork, task: Task) -> TaskBrief:
    return TaskBrief(
        id=task.id,
        title=task.title,
        status=task.status,
        due_at=task.due_at,
        due_has_time=task.due_has_time,
        overdue=task.status in OPEN_STATUSES
        and task.due_at is not None
        and task.due_at < uow.clock.now(),
    )


def _only_reminds(args: CreateTaskArgs, siblings: Sequence[ProposedCall]) -> bool:
    """Whether the new task is nothing but «напомни в …»: no date, repeat or meeting of its own.

    Two such calls with one title in a message are two reminders, not one changed twice.
    """
    return (
        bool(args.reminders)
        and (args.due is None or args.due in args.reminders)
        and args.recurrence is None
        and args.kind != TaskKind.MEETING
        and not any(
            other.name == "create_task"
            and same_title(args.title, str(other.arguments.get("title") or ""))
            for other in siblings
        )
    )


async def _remind_existing(uow: UnitOfWork, args: CreateTaskArgs) -> CallOutcome | None:
    """Remind of the open task with this title instead of making a copy; None if there is none.

    The model often proposes a new task when the owner names one that exists. Reminders the
    owner asked for earlier stay: they may be separate wishes. Several namesakes are asked about.
    """
    tasks = await namesakes(uow, args.title)
    if not tasks:
        return None
    if len(tasks) > 1:
        call = SavedCall(
            "update_task",
            {"task_ref": {"query": args.title}, "changes": {"reminders": args.reminders}},
        )
        update = UpdateTaskArgs.model_validate(call.arguments)
        question = await _ambiguous(uow, call, update, tasks[:TASK_PICK_LIMIT], similar=False)
        return CallOutcome(tool=call.name, result=question)
    [task] = tasks
    moments = [await normalize_moment(uow, value) for value in args.reminders]
    moments += await uow.reminders.explicit_waiting(task.id)
    result = await update_task(uow, task.id, UpdateTaskData(remind_at=moments))
    return CallOutcome(tool="update_task", result=result)


async def _create(
    uow: UnitOfWork,
    parsed: ParsedCall,
    args: CreateTaskArgs,
    forwarded: Forwarded | None,
    transcript: str | None,
) -> CallOutcome:
    projects, unknown = await match_projects(uow, args.projects)
    category_id = await _category_id(uow, args.category) if args.category else None
    if category_id is None and not any(p.default_category_id is not None for p in projects):
        category_id = await _category_id(uow, FALLBACK_CATEGORY)
    due = await normalize_due(uow, args.due) if args.due is not None else None
    remind_at = [await normalize_moment(uow, value) for value in args.reminders]
    if due is None and remind_at:  # «напомни в 12»: the time is the due date too
        due = Due(at=min(remind_at), has_time=True)
    description = args.description
    source = TaskSource.TEXT
    if transcript:
        heard = TRANSCRIPT_LABEL + transcript
        description = f"{description.strip()}\n\n{heard}" if description else heard
        source = TaskSource.VOICE
    if forwarded:
        source = TaskSource.FORWARDED
    try:
        data = CreateTaskData(
            title=args.title,
            description=description,
            due_at=due.at if due else None,
            due_has_time=due.has_time if due else False,
            kind=args.kind or TaskKind.TASK,
            priority=args.priority or TaskPriority.MEDIUM,
            category_id=category_id,
            project_ids=[project.id for project in projects],
            recurrence_rule=args.recurrence,
            remind_at=remind_at,
            source=source,
            source_ref=forwarded.source_ref if forwarded else None,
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
        projects, unknown = await match_projects(uow, changes.projects)
        if unknown:
            raise InvalidInput(f"unknown projects: {len(unknown)}")
        fields["project_ids"] = [project.id for project in projects]
    if "recurrence" in given:
        fields["recurrence_rule"] = changes.recurrence
    if changes.reminders is not None:
        fields["remind_at"] = [await normalize_moment(uow, value) for value in changes.reminders]
    try:
        return UpdateTaskData(**fields)
    except ValidationError as exc:
        raise InvalidInput(f"update_task: {exc.error_count()} invalid fields") from None


async def _category_id(uow: UnitOfWork, name: str) -> int:
    category = await uow.categories.get_by_name(name)
    if category is None:
        raise InvalidInput("unknown category")
    return category.id
