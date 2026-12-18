"""Registry of the tools the AI model may call, with their argument schemas.

The model only proposes a call. `parse_call` checks its shape (known tool, known
fields, valid enums and formats) and `check_call` checks it against the user's
data (task IDs, category names) before anything is executed. `user_id` is never
taken from the model: it is dropped here and comes from the Unit of Work.
Turning dates into UTC is F-22; executing the calls is F-24.
"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Annotated, Any, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from app.db.models import TaskKind, TaskPriority, TaskStatus
from app.services.errors import InvalidInput, NotFound
from app.services.uow import UnitOfWork

BIGINT_MAX = 2**63 - 1
SEARCH_LIMIT_DEFAULT = 20
SEARCH_LIMIT_MAX = 100
# Longer rejected values are not repeated in error messages.
ERROR_VALUE_PREVIEW = 40


class UnknownTool(InvalidInput):
    """The model asked for a tool that is not in the registry."""


# --- field types -----------------------------------------------------------------------------

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
OptionalText = Annotated[str, StringConstraints(strip_whitespace=True)]
ClockTime = Annotated[str, StringConstraints(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]


def _iso_date_or_datetime(value: str) -> str:
    """`YYYY-MM-DD` or an ISO 8601 date-time; the string itself is kept for F-22."""
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            date.fromisoformat(value)
        else:
            datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("must be an ISO 8601 date or date-time") from None
    return value


def _iso_datetime(value: str) -> str:
    try:
        datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("must be an ISO 8601 date-time") from None
    return value


IsoDate = Annotated[str, AfterValidator(_iso_date_or_datetime)]
IsoDateTime = Annotated[str, AfterValidator(_iso_datetime)]


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _drop_user_id(cls, data: Any) -> Any:
        # The user comes from the Telegram update, never from the model.
        if isinstance(data, dict):
            return {key: value for key, value in data.items() if key != "user_id"}
        return data


class TaskRef(_Args):
    """A task by ID or by a text query; exactly one of them."""

    id: int | None = Field(default=None, ge=1, le=BIGINT_MAX)
    query: Text | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        if (self.id is None) == (self.query is None):
            raise ValueError("give either id or query")
        return self


# --- tool arguments, see docs/API.md ---------------------------------------------------------


class CreateTaskArgs(_Args):
    """Create a task or a meeting."""

    title: Text
    description: OptionalText | None = None
    due: IsoDate | None = None
    kind: TaskKind | None = None
    priority: TaskPriority | None = None
    category: Text | None = None
    projects: list[Text] = []
    reminders: list[IsoDateTime] = []
    recurrence: OptionalText | None = None


class TaskChanges(_Args):
    """Fields to change; at least one."""

    title: Text | None = None
    description: OptionalText | None = None
    due: IsoDate | None = None
    kind: TaskKind | None = None
    priority: TaskPriority | None = None
    category: Text | None = None
    projects: list[Text] | None = None
    recurrence: OptionalText | None = None
    status: TaskStatus | None = None

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("nothing to change")
        return self


class UpdateTaskArgs(_Args):
    """Change a task."""

    task_ref: TaskRef
    changes: TaskChanges


class CompleteTaskArgs(_Args):
    """Mark a task as done."""

    task_ref: TaskRef


class DeleteTaskArgs(_Args):
    """Delete (archive) a task; always asks for confirmation."""

    task_ref: TaskRef


class Period(_Args):
    from_: IsoDate | None = Field(default=None, alias="from")
    to: IsoDate | None = None

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class SearchTasksArgs(_Args):
    """Find tasks by period, status, projects, categories and keywords."""

    period: Period | None = None
    status: list[TaskStatus | Literal["overdue"]] = []
    projects: list[Text] = []
    categories: list[Text] = []
    keywords: Text | None = None
    kind: TaskKind | None = None
    limit: int = Field(default=SEARCH_LIMIT_DEFAULT, ge=1, le=SEARCH_LIMIT_MAX)


class CreateProjectArgs(_Args):
    """Create a project; always asks for confirmation."""

    name: Text
    aliases: list[Text] = []
    default_category: Text | None = None
    description: OptionalText | None = None


class DraftMessageArgs(_Args):
    """Draft a message for the owner to send; the bot never sends it itself."""

    recipient: Text
    intent: Text
    verbatim: bool = False
    send_at: IsoDateTime | None = None


class UpdateSettingsArgs(_Args):
    """Change briefing and report times, time zone and storage language."""

    morning_briefing_time: ClockTime | None = None
    morning_briefing_enabled: bool | None = None
    evening_briefing_time: ClockTime | None = None
    evening_briefing_enabled: bool | None = None
    weekly_report_time: ClockTime | None = None
    weekly_report_enabled: bool | None = None
    monthly_report_time: ClockTime | None = None
    monthly_report_enabled: bool | None = None
    timezone: str | None = None
    storage_language: Literal["ru"] | None = None

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return value
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("unknown IANA time zone") from None
        return value

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("nothing to change")
        return self


TOOLS: dict[str, type[_Args]] = {
    "create_task": CreateTaskArgs,
    "update_task": UpdateTaskArgs,
    "complete_task": CompleteTaskArgs,
    "delete_task": DeleteTaskArgs,
    "search_tasks": SearchTasksArgs,
    "create_project": CreateProjectArgs,
    "draft_message": DraftMessageArgs,
    "update_settings": UpdateSettingsArgs,
}


@dataclass(frozen=True)
class ParsedCall:
    name: str
    args: _Args


def tool_definitions() -> list[dict[str, Any]]:
    """Tool definitions in the OpenAI-compatible format the AI client sends."""
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": (schema.__doc__ or name).strip(),
                "parameters": schema.model_json_schema(by_alias=True),
            },
        }
        for name, schema in TOOLS.items()
    ]


def parse_call(name: str, arguments: dict[str, Any]) -> ParsedCall:
    """Check the shape of a proposed call; raises UnknownTool or InvalidInput."""
    schema = TOOLS.get(name)
    if schema is None:
        raise UnknownTool(f"unknown tool {name[:ERROR_VALUE_PREVIEW]!r}")
    try:
        return ParsedCall(name=name, args=schema.model_validate(arguments))
    except ValidationError as exc:
        raise InvalidInput(f"{name}: {_describe(exc)}") from None


async def check_call(uow: UnitOfWork, call: ParsedCall) -> None:
    """Check a parsed call against the user's data; raises NotFound or InvalidInput.

    Task references by query and project names are resolved later (search and
    project buttons), so they are not checked here.
    """
    for task_id in _task_ids(call.args):
        task = await uow.tasks.get(task_id)
        if task is None or task.archived_at is not None:
            raise NotFound(f"task {task_id}")
    names = _category_names(call.args)
    if names:
        known = await uow.categories.names()
        unknown = [name for name in names if name.casefold() not in known]
        if unknown:
            raise InvalidInput(f"unknown category {unknown[0][:ERROR_VALUE_PREVIEW]!r}")


def _task_ids(args: _Args) -> list[int]:
    ref = getattr(args, "task_ref", None)
    return [ref.id] if isinstance(ref, TaskRef) and ref.id is not None else []


_CATEGORY_FIELDS: dict[type[_Args], Callable[[Any], Sequence[str | None]]] = {
    CreateTaskArgs: lambda a: [a.category],
    UpdateTaskArgs: lambda a: [a.changes.category],
    SearchTasksArgs: lambda a: a.categories,
    CreateProjectArgs: lambda a: [a.default_category],
}


def _category_names(args: _Args) -> list[str]:
    extract = _CATEGORY_FIELDS.get(type(args))
    return [name for name in extract(args) if name] if extract else []


def _describe(exc: ValidationError) -> str:
    """Field paths and reasons, without echoing what the model sent."""
    parts = []
    for error in exc.errors(include_input=False, include_url=False):
        path = ".".join(str(item) for item in error["loc"]) or "arguments"
        parts.append(f"{path}: {error['msg'][:80]}")
    return "; ".join(parts[:5])
