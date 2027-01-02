"""Registry of the tools the AI model may call, with their argument schemas.

The model only proposes a call. `parse_call` checks its shape (known tool, known
fields, valid enums and formats) and `check_call` checks it against the user's
data (task IDs, category names) before anything is executed. `user_id` is never
taken from the model: it is dropped here and comes from the Unit of Work.
Dates stay strings here: `app.services.dates.normalize_due` turns them into
UTC (F-22); executing the calls is F-24.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Annotated, Any, ClassVar, Literal, Self, get_args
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

from app.db.models import RecipientKind, TaskKind, TaskPriority, TaskStatus
from app.services.dates import DATE_ONLY, DATE_TIME
from app.services.errors import InvalidInput, NotFound
from app.services.uow import UnitOfWork

BIGINT_MAX = 2**63 - 1
SEARCH_LIMIT_DEFAULT = 20
SEARCH_LIMIT_MAX = 100
# Error messages stay short and never repeat long model input (keys included).
ERROR_VALUE_PREVIEW = 40
ERROR_REASON_PREVIEW = 80
ERROR_MAX_ITEMS = 3


class UnknownTool(InvalidInput):
    """The model asked for a tool that is not in the registry."""


# --- field types -----------------------------------------------------------------------------

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
OptionalText = Annotated[str, StringConstraints(strip_whitespace=True)]
ClockTime = Annotated[str, StringConstraints(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]


def _iso_date_or_datetime(value: str) -> str:
    """`YYYY-MM-DD` or a strict date-time (see `app.services.dates`); the string is kept."""
    if DATE_ONLY.fullmatch(value):
        _check(date.fromisoformat, value, "must be YYYY-MM-DD or YYYY-MM-DDTHH:MM")
        return value
    return _iso_datetime(value)


def _iso_datetime(value: str) -> str:
    """`YYYY-MM-DDTHH:MM[:SS][Z|±HH:MM]`; other ISO 8601 forms are rejected."""
    if not DATE_TIME.fullmatch(value):
        raise ValueError("must be YYYY-MM-DDTHH:MM")
    _check(datetime.fromisoformat, value, "must be YYYY-MM-DDTHH:MM")
    return value


def _check(parse: Callable[[str], object], value: str, message: str) -> None:
    try:
        parse(value)
    except ValueError:
        raise ValueError(message) from None


def _iso_day(value: str) -> str:
    """`YYYY-MM-DD` only."""
    if not DATE_ONLY.fullmatch(value):
        raise ValueError("must be YYYY-MM-DD")
    _check(date.fromisoformat, value, "must be YYYY-MM-DD")
    return value


IsoDay = Annotated[str, AfterValidator(_iso_day)]
IsoDate = Annotated[str, AfterValidator(_iso_date_or_datetime)]
IsoDateTime = Annotated[str, AfterValidator(_iso_datetime)]


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Fields where an explicit null clears the value. None: null means "not given"
    # (create-style arguments); a set: null is rejected for every other field.
    _null_clears: ClassVar[frozenset[str] | None] = None

    @model_validator(mode="before")
    @classmethod
    def _drop_user_id(cls, data: Any) -> Any:
        # The user comes from the Telegram update, never from the model.
        if isinstance(data, dict):
            return {key: value for key, value in data.items() if key != "user_id"}
        return data

    @model_validator(mode="after")
    def _null_only_where_it_clears(self) -> Self:
        if self._null_clears is not None:
            for field in sorted(self.model_fields_set - self._null_clears):
                if getattr(self, field) is None:
                    raise ValueError(f"{field} cannot be null")
        return self


class _NewArgs(_Args):
    """Arguments for something new: an empty optional one is one not given.

    Models fill the arguments they have nothing for with "" or null. Not for changes, where
    an empty value could wipe what is stored.
    """

    @model_validator(mode="before")
    @classmethod
    def _empty_is_not_given(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        optional = {name for name, field in cls.model_fields.items() if not field.is_required()}
        given = {key: v for key, v in data.items() if key not in optional or not _empty(v)}
        return {
            key: [item for item in v if not _empty(item)]
            if key in optional and isinstance(v, list)
            else v
            for key, v in given.items()
        }


def _empty(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


class TaskRef(_Args):
    """A task by ID or by a text query; exactly one of them."""

    id: int | None = Field(
        default=None, ge=1, le=BIGINT_MAX, description="ID задачи, если он известен из контекста"
    )
    query: Text | None = Field(
        default=None, description="Слова из названия задачи, если ID неизвестен"
    )

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        if (self.id is None) == (self.query is None):
            raise ValueError("give either id or query")
        return self


# --- tool arguments, see docs/API.md ---------------------------------------------------------

DUE_HELP = (
    "Срок: YYYY-MM-DD без времени или YYYY-MM-DDTHH:MM, если время названо; "
    "часовой пояс пользователя. Если пользователь поправил время или день, — последнее названное"
)
CATEGORY_HELP = "Название одной из категорий пользователя из контекста"
TASK_REF_HELP = "Какая задача: ровно одно из id или query"


class CreateTaskArgs(_NewArgs):
    """Create a task or a meeting."""

    title: Text = Field(description="Короткое название задачи на русском")
    description: OptionalText | None = Field(default=None, description="Подробности задачи")
    due: IsoDate | None = Field(default=None, description=DUE_HELP)
    kind: TaskKind | None = Field(
        default=None, description="task — задача, meeting — встреча (нужны дата и время)"
    )
    priority: TaskPriority | None = Field(default=None, description="Важность; по умолчанию medium")
    category: Text | None = Field(default=None, description=CATEGORY_HELP)
    projects: list[Text] = Field(default=[], description="Названия или псевдонимы проектов")
    reminders: list[IsoDateTime] = Field(
        default=[], description="Явные напоминания: YYYY-MM-DDTHH:MM в часовом поясе пользователя"
    )
    recurrence: OptionalText | None = Field(
        default=None, description="Повтор в формате RRULE, например FREQ=WEEKLY;BYDAY=MO"
    )


class TaskChanges(_Args):
    """Fields to change; at least one."""

    _null_clears = frozenset({"description", "due", "recurrence"})

    title: Text | None = Field(default=None, description="Новое название")
    description: OptionalText | None = Field(
        default=None, description="Новые подробности; null очищает"
    )
    due: IsoDate | None = Field(default=None, description=DUE_HELP + "; null снимает срок")
    kind: TaskKind | None = Field(default=None, description="task или meeting")
    priority: TaskPriority | None = Field(default=None, description="Новая важность")
    category: Text | None = Field(default=None, description=CATEGORY_HELP)
    projects: list[Text] | None = Field(
        default=None, description="Новый полный список проектов; [] отвязывает все"
    )
    recurrence: OptionalText | None = Field(
        default=None, description="Повтор в формате RRULE; null отменяет повтор"
    )
    status: TaskStatus | None = Field(default=None, description="Новый статус")
    reminders: list[IsoDateTime] | None = Field(
        default=None,
        description="Когда напомнить про задачу: YYYY-MM-DDTHH:MM в часовом поясе "
        "пользователя, вместо прежних напоминаний; срок не меняет. [] отменяет напоминания",
    )

    @model_validator(mode="before")
    @classmethod
    def _empty_reminders_not_given(cls, data: Any) -> Any:
        """[] cancels only on its own: beside other changes it is a field filled with nothing."""
        if isinstance(data, dict) and "reminders" in data:
            given = data["reminders"]
            if given is None or (given == [] and len(data) > 1):
                return {key: value for key, value in data.items() if key != "reminders"}
        return data

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("nothing to change")
        return self


class UpdateTaskArgs(_Args):
    """Change a task."""

    task_ref: TaskRef = Field(description=TASK_REF_HELP)
    changes: TaskChanges = Field(description="Только поля, которые нужно изменить")


class CompleteTaskArgs(_Args):
    """Mark a task as done."""

    task_ref: TaskRef = Field(description=TASK_REF_HELP)


class DeleteTaskArgs(_Args):
    """Delete (archive) a task; always asks for confirmation."""

    task_ref: TaskRef = Field(description=TASK_REF_HELP)


class Period(_Args):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    from_: IsoDate | None = Field(default=None, alias="from", description="Начало, YYYY-MM-DD")
    to: IsoDate | None = Field(default=None, description="Конец включительно, YYYY-MM-DD")


# TaskStatus values plus the pseudo-status for overdue tasks.
SearchStatus = Literal["todo", "in_progress", "done", "cancelled", "overdue"]
assert set(get_args(SearchStatus)) == {*TaskStatus, "overdue"}


class SearchTasksArgs(_Args):
    """Find tasks by period, status, projects, categories and keywords."""

    period: Period | None = Field(default=None, description="Период по сроку задач")
    status: list[SearchStatus] = Field(default=[], description="Статусы; overdue — просроченные")
    projects: list[Text] = Field(default=[], description="Названия или псевдонимы проектов")
    categories: list[Text] = Field(default=[], description="Названия категорий из контекста")
    keywords: Text | None = Field(default=None, description="Слова для полнотекстового поиска")
    kind: TaskKind | None = Field(default=None, description="task или meeting")
    limit: int = Field(
        default=SEARCH_LIMIT_DEFAULT,
        ge=1,
        le=SEARCH_LIMIT_MAX,
        description=f"Сколько задач вернуть, от 1 до {SEARCH_LIMIT_MAX}",
    )


class CreateProjectArgs(_NewArgs):
    """Create a project; always asks for confirmation."""

    name: Text = Field(description="Название проекта")
    aliases: list[Text] = Field(default=[], description="Другие имена проекта")
    default_category: Text | None = Field(
        default=None, description="Категория задач проекта по умолчанию: " + CATEGORY_HELP.lower()
    )
    description: OptionalText | None = Field(default=None, description="Описание проекта")


class AddRecipientArgs(_NewArgs):
    """Add a person or a group to the recipients of messages, or complete one of them.

    Only when the user asks to remember a recipient, not to make a task.
    """

    name: Text = Field(description="Имя получателя или группы в именительном падеже: «Анвар»")
    username: Text | None = Field(
        default=None,
        description="@username или ссылка t.me, только если названы в сообщении; не выдумывай",
    )
    aliases: list[Text] = Field(
        default=[], description="Как ещё называют получателя: «жена», «команда»"
    )
    kind: RecipientKind | None = Field(default=None, description="person — человек, group — группа")


class DraftMessageArgs(_NewArgs):
    """Draft a message for the owner to send; the bot never sends it itself."""

    recipient: Text = Field(
        description="Получатель так, как его назвал владелец, в именительном падеже. "  # noqa: RUF001
        "Не заменяй на похожее имя из списка получателей"  # noqa: RUF001
    )
    intent: Text = Field(
        description="Готовый текст сообщения от лица владельца: вежливый, деловой, без "
        "выдуманных подробностей. При verbatim=true — слова владельца без изменений"
    )
    verbatim: bool = Field(
        default=False,
        description="true — владелец просит передать его слова дословно",  # noqa: RUF001
    )
    send_at: IsoDateTime | None = Field(
        default=None,
        description="Только если просят прислать или отправить позже («завтра в 9 напиши "
        "команде про отчёт»): YYYY-MM-DDTHH:MM в часовом поясе пользователя. Время внутри "
        "самого сообщения («напиши, что завтра в 9 встреча») сюда не ставь",
    )


class UpdateSettingsArgs(_Args):
    """Change briefing and report times, time zone and storage language."""

    _null_clears = frozenset()

    morning_briefing_time: ClockTime | None = Field(
        default=None, description="Время утреннего брифинга, HH:MM"
    )
    morning_briefing_enabled: bool | None = Field(
        default=None, description="Включить утренний брифинг"
    )
    evening_briefing_time: ClockTime | None = Field(
        default=None, description="Время вечернего брифинга, HH:MM"
    )
    evening_briefing_enabled: bool | None = Field(
        default=None, description="Включить вечерний брифинг"
    )
    weekly_report_time: ClockTime | None = Field(
        default=None, description="Время недельного отчёта, HH:MM"
    )
    weekly_report_enabled: bool | None = Field(default=None, description="Включить недельный отчёт")
    monthly_report_time: ClockTime | None = Field(
        default=None, description="Время месячного отчёта, HH:MM"
    )
    monthly_report_enabled: bool | None = Field(default=None, description="Включить месячный отчёт")
    timezone: str | None = Field(
        default=None, description="Часовой пояс IANA, например Asia/Dushanbe"
    )
    storage_language: Literal["ru"] | None = Field(
        default=None, description="Язык хранения задач; в MVP только ru"
    )

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return value
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, OSError):  # OSError: a directory, like Europe
            raise ValueError("unknown IANA time zone") from None
        return value

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("nothing to change")
        return self


# The prayers of `app.services.prayer.preferences.JAMAAT_KEYS`.
PrayerName = Literal["fajr", "zuhr", "juma", "asr", "maghrib", "isha"]
PRAYER_HELP = (
    "Намаз: fajr — Фаджр, zuhr — Зухр, juma — Джума (пятничный), asr — Аср, "  # noqa: RUF001
    "maghrib — Магриб, isha — Иша"
)


class MarkPrayerArgs(_NewArgs):
    """Mark a prayer the user says they have read or made up."""

    prayer: PrayerName = Field(description=PRAYER_HELP)
    day: IsoDay | None = Field(
        default=None,
        description="День намазов, YYYY-MM-DD, только если назван другой день («вчерашний»); "
        "без него — идущий день",
    )
    status: Literal["on_time", "qaza"] | None = Field(
        default=None,
        description="Только если пользователь сам сказал «вовремя» (on_time) или «каза» (qaza); "
        "иначе не указывай, система определит по времени",
    )


class SetJamaatArgs(_Args):
    """Change the time of the jamaat (congregational prayer) of a prayer."""

    prayer: PrayerName = Field(description=PRAYER_HELP)
    time: ClockTime = Field(
        description="Время джамаата, HH:MM, 24 часа: «иша в 8» — 20:00, «фаджр в 5:30» — 05:30"
    )


class TimeToPrayerArgs(_Args):
    """Tell how many minutes are left until a prayer and when it begins; changes nothing."""

    prayer: PrayerName = Field(description=PRAYER_HELP)


TOOLS: dict[str, type[_Args]] = {
    "create_task": CreateTaskArgs,
    "update_task": UpdateTaskArgs,
    "complete_task": CompleteTaskArgs,
    "delete_task": DeleteTaskArgs,
    "search_tasks": SearchTasksArgs,
    "create_project": CreateProjectArgs,
    "add_recipient": AddRecipientArgs,
    "draft_message": DraftMessageArgs,
    "update_settings": UpdateSettingsArgs,
    "mark_prayer": MarkPrayerArgs,
    "set_jamaat": SetJamaatArgs,
    "time_to_prayer": TimeToPrayerArgs,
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
                "parameters": _flat_schema(schema),
            },
        }
        for name, schema in TOOLS.items()
    ]


def _flat_schema(schema: type[_Args]) -> dict[str, Any]:
    """JSON schema without $ref/$defs, titles or null variants: providers differ on those."""
    raw = schema.model_json_schema(by_alias=True)
    flat: dict[str, Any] = _flatten(raw, raw.get("$defs", {}))
    flat.pop("description", None)  # the tool description already says it
    return flat


def _flatten(node: Any, defs: dict[str, Any]) -> Any:
    if isinstance(node, list):
        return [_flatten(item, defs) for item in node]
    if not isinstance(node, dict):
        return node
    if "$ref" in node:
        target = defs[node["$ref"].rsplit("/", 1)[1]]
        rest = {key: value for key, value in node.items() if key != "$ref"}
        return _flatten({**target, **rest}, defs)  # the field's description wins
    options = node.get("anyOf")
    if isinstance(options, list) and {"type": "null"} in options and len(options) == 2:
        # Optional fields are simply left out; where null clears a value, the
        # field description says so and parse_call accepts it.
        other = next(option for option in options if option != {"type": "null"})
        rest = {key: value for key, value in node.items() if key != "anyOf"}
        return _flatten({**other, **rest}, defs)
    flat: dict[str, Any] = {}
    for key, value in node.items():
        if key in ("title", "$defs") or (key == "default" and value is None):
            continue
        if key == "properties":
            flat[key] = {name: _flatten(field, defs) for name, field in value.items()}
        elif key == "const":
            flat["enum"] = [value]
        else:
            flat[key] = _flatten(value, defs)
    return flat


def parse_call(name: str, arguments: dict[str, Any]) -> ParsedCall:
    """Check the shape of a proposed call; raises UnknownTool or InvalidInput."""
    schema = TOOLS.get(name)
    if schema is None:
        raise UnknownTool(f"unknown tool {_preview(name)!r}")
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
            raise InvalidInput(f"unknown category {_preview(unknown[0])!r}")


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
    """Field paths and reasons, without echoing what the model sent.

    Unknown field names come from the model too, so every path part is cut.
    """
    errors = exc.errors(include_input=False, include_url=False)
    parts = []
    for error in errors[:ERROR_MAX_ITEMS]:
        path = ".".join(_preview(str(item)) for item in error["loc"]) or "arguments"
        parts.append(f"{path}: {error['msg'][:ERROR_REASON_PREVIEW]}")
    if len(errors) > ERROR_MAX_ITEMS:
        parts.append(f"+{len(errors) - ERROR_MAX_ITEMS} more")
    return "; ".join(parts)


def _preview(value: str) -> str:
    return value if len(value) <= ERROR_VALUE_PREVIEW else value[:ERROR_VALUE_PREVIEW] + "…"
