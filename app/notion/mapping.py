"""Tasks and projects as Notion page properties, and back (F-48).

The table is docs/DATABASE.md, «Соответствие полей Notion». Pure conversion, no
requests. Nothing is dropped silently: a value that cannot be carried over raises
`MappingError` naming the property.

Reading keeps what Notion says, empty included; defaults and conflicts are the
poller's business. «Создана» goes one way: it shows `tasks.created_at`, and an edit
of it in Notion is ignored.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from itertools import groupby
from typing import Any, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.config import END_OF_DAY
from app.db.models import (
    Project,
    ProjectStatus,
    Task,
    TaskKind,
    TaskPriority,
    TaskSource,
    TaskStatus,
)

TITLE = "Название"
DESCRIPTION = "Описание"
STATUS = "Статус"
PRIORITY = "Приоритет"
KIND = "Тип"
CATEGORY = "Категория"
PROJECTS = "Проекты"
DUE = "Дедлайн"
SOURCE = "Источник"
CREATED = "Создана"
COMPLETED = "Выполнена"
ALIASES = "Псевдонимы"

TASK_STATUS_LABELS = {
    TaskStatus.TODO: "К выполнению",
    TaskStatus.IN_PROGRESS: "В работе",
    TaskStatus.DONE: "Выполнено",
    TaskStatus.CANCELLED: "Отменено",
}
PRIORITY_LABELS = {
    TaskPriority.HIGH: "Высокий",
    TaskPriority.MEDIUM: "Средний",
    TaskPriority.LOW: "Низкий",
}
KIND_LABELS = {TaskKind.TASK: "Задача", TaskKind.MEETING: "Встреча"}
SOURCE_LABELS = {
    TaskSource.TEXT: "Текст",
    TaskSource.VOICE: "Голос",
    TaskSource.FORWARDED: "Пересланное",
}
PROJECT_STATUS_LABELS = {ProjectStatus.ACTIVE: "Активен", ProjectStatus.ARCHIVED: "В архиве"}

# Limits of one request to the Notion API.
TEXT_CONTENT_MAX = 2000  # one rich text object, counted in UTF-16 units
TEXT_PARTS_MAX = 100
RELATION_MAX = 100

# The offsets from UTC a time zone may have.
UTC_OFFSET_MIN = timedelta(hours=-12)
UTC_OFFSET_MAX = timedelta(hours=14)
UTC_OFFSET_STEP = timedelta(minutes=15)

# An alias up to the next comma or line. Quotes are special only around a whole alias;
# any other quote is a character of the name.
ALIAS = re.compile(r'[^\S\n]*"((?:[^"]|"")*+)"[^\S\n]*(?=[,\n]|\Z)|([^,\n]*)')
# What an address may lack where it is shown: "example.com" for "https://example.com/".
URL_PREFIX = re.compile(r"^(?:https?://|mailto:|tel:)")


class MappingError(ValueError):
    """A value that cannot be carried between the database and Notion without loss."""


@dataclass(frozen=True)
class Refs:
    """What the conversion needs to know about one user."""

    zone: ZoneInfo
    categories: Mapping[int, str]  # category ID -> name
    project_pages: Mapping[int, str]  # project ID -> Notion page ID


@dataclass(frozen=True)
class TaskFields:
    """The columns of a task that have a Notion property.

    The optional enums and category are None only for a page where they are empty.
    """

    title: str
    description: str | None
    status: TaskStatus | None
    priority: TaskPriority | None
    kind: TaskKind | None
    category_id: int | None
    project_ids: tuple[int, ...]  # ascending
    due_at: datetime | None  # UTC
    due_has_time: bool
    source: TaskSource | None
    completed_at: datetime | None  # UTC
    # Only the database knows it: None for a page read without the stored task.
    created_at: datetime | None = None  # UTC

    @classmethod
    def of(cls, task: Task, project_ids: Sequence[int]) -> Self:
        return cls(
            title=task.title,
            description=task.description,
            status=task.status,
            priority=task.priority,
            kind=task.kind,
            category_id=task.category_id,
            project_ids=tuple(sorted(project_ids)),
            due_at=task.due_at,
            due_has_time=task.due_has_time,
            source=task.source,
            completed_at=task.completed_at,
            created_at=task.created_at,
        )


@dataclass(frozen=True)
class TaskPage:
    """A page of the «Задачи» database as read."""

    fields: TaskFields
    created_at: datetime  # when Notion created the page, not the task
    # Linked pages that are no project of ours; they are not in `fields.project_ids`.
    unknown_project_pages: tuple[str, ...]


@dataclass(frozen=True)
class ProjectFields:
    """The columns of a project that have a Notion property."""

    name: str
    aliases: tuple[str, ...]
    default_category_id: int | None
    status: ProjectStatus | None
    description: str | None

    @classmethod
    def of(cls, project: Project) -> Self:
        return cls(
            name=project.name,
            aliases=tuple(project.aliases),
            default_category_id=project.default_category_id,
            status=project.status,
            description=project.description,
        )


# --- To Notion ---


def task_properties(task: TaskFields, refs: Refs) -> dict[str, Any]:
    """Every property of the task's page, so cleared fields are cleared too.

    Only an unknown `created_at` is left out: what Notion shows stays.
    """
    properties = {
        TITLE: {"title": _write_text(TITLE, task.title)},
        DESCRIPTION: {"rich_text": _write_text(DESCRIPTION, task.description)},
        STATUS: _write_select(STATUS, TASK_STATUS_LABELS, task.status),
        PRIORITY: _write_select(PRIORITY, PRIORITY_LABELS, task.priority),
        KIND: _write_select(KIND, KIND_LABELS, task.kind),
        CATEGORY: _write_select(CATEGORY, refs.categories, task.category_id),
        PROJECTS: {"relation": _write_relation(task.project_ids, refs)},
        DUE: _write_due(DUE, task.due_at, task.due_has_time, refs.zone),
        SOURCE: _write_select(SOURCE, SOURCE_LABELS, task.source),
        COMPLETED: _write_moment(COMPLETED, task.completed_at, refs.zone),
    }
    if task.created_at is not None:
        properties[CREATED] = _write_moment(CREATED, task.created_at, refs.zone)
    return properties


def project_properties(project: ProjectFields, refs: Refs) -> dict[str, Any]:
    """Every property of the project's page except «Задачи», which Notion fills itself."""
    return {
        TITLE: {"title": _write_text(TITLE, project.name)},
        ALIASES: {"rich_text": _write_text(ALIASES, _join_aliases(project.aliases))},
        CATEGORY: _write_select(CATEGORY, refs.categories, project.default_category_id),
        STATUS: _write_select(STATUS, PROJECT_STATUS_LABELS, project.status),
        DESCRIPTION: {"rich_text": _write_text(DESCRIPTION, project.description)},
    }


def _write_text(name: str, value: str | None) -> list[dict[str, Any]]:
    """Rich text objects of at most TEXT_CONTENT_MAX, never splitting a character."""
    parts: list[str] = []
    start = size = 0
    text = value or ""
    for index, char in enumerate(text):
        width = 2 if ord(char) > 0xFFFF else 1
        if size + width > TEXT_CONTENT_MAX:
            parts.append(text[start:index])
            start, size = index, 0
        size += width
    if text:
        parts.append(text[start:])
    if len(parts) > TEXT_PARTS_MAX:
        raise MappingError(f"{name}: the text is too long for Notion")
    return [{"type": "text", "text": {"content": part}} for part in parts]


def _write_select[K](name: str, labels: Mapping[K, str], value: K | None) -> dict[str, Any]:
    if value is None:
        return {"select": None}
    if value not in labels:
        raise MappingError(f"{name}: no Notion option for {value}")
    return {"select": {"name": labels[value]}}


def _write_relation(project_ids: Sequence[int], refs: Refs) -> list[dict[str, str]]:
    missing = [project_id for project_id in project_ids if project_id not in refs.project_pages]
    if missing:
        raise MappingError(f"{PROJECTS}: projects {missing} have no Notion page")
    if len(project_ids) > RELATION_MAX:
        raise MappingError(f"{PROJECTS}: more than {RELATION_MAX} links")
    return [{"id": refs.project_pages[project_id]} for project_id in project_ids]


def _write_due(name: str, at: datetime | None, has_time: bool, zone: ZoneInfo) -> dict[str, Any]:
    if at is None:
        return {"date": None}
    local = _in_zone(name, at, zone)
    start = local.isoformat() if has_time else local.date().isoformat()
    return {"date": {"start": start}}


def _write_moment(name: str, at: datetime | None, zone: ZoneInfo) -> dict[str, Any]:
    if at is None:
        return {"date": None}
    return {"date": {"start": _in_zone(name, at, zone).isoformat(timespec="milliseconds")}}


def _in_zone(name: str, at: datetime, zone: tzinfo) -> datetime:
    try:
        return at.astimezone(zone)
    except OverflowError:
        raise MappingError(f"{name}: the date is out of range") from None


def _join_aliases(aliases: Sequence[str]) -> str:
    """Comma-separated; an alias with a comma or a leading quote is quoted as in CSV."""
    return ", ".join(
        '"' + alias.replace('"', '""') + '"' if "," in alias or alias.startswith('"') else alias
        for alias in aliases
    )


# --- From Notion ---


def parse_task_page(
    page: Mapping[str, Any], refs: Refs, known: TaskFields | None = None
) -> TaskPage:
    """Read a page object of the «Задачи» database.

    `known` is the task as stored: a date Notion shows the same way keeps the stored
    moment, so seconds Notion dropped or an old end of day do not look like an edit.
    `created_at` always comes from it, whatever the page says.
    """
    properties = page["properties"]
    project_ids, unknown = _read_relation(properties, refs)
    due_at, due_has_time = _read_date(properties, DUE, refs.zone)
    completed_at, completed_has_time = _read_date(properties, COMPLETED, refs.zone)
    if known is not None:
        if _same_date(DUE, due_at, due_has_time, known.due_at, known.due_has_time, refs.zone):
            due_at = known.due_at
        if _same_completion(completed_at, completed_has_time, known.completed_at, refs.zone):
            completed_at = known.completed_at
    fields = TaskFields(
        title=_read_text(properties, TITLE, "title"),
        description=_read_description(properties),
        status=_read_select(properties, STATUS, TASK_STATUS_LABELS),
        priority=_read_select(properties, PRIORITY, PRIORITY_LABELS),
        kind=_read_select(properties, KIND, KIND_LABELS),
        category_id=_read_select(properties, CATEGORY, refs.categories),
        project_ids=project_ids,
        due_at=due_at,
        due_has_time=due_has_time,
        source=_read_select(properties, SOURCE, SOURCE_LABELS),
        completed_at=completed_at,
        created_at=None if known is None else known.created_at,
    )
    _value(properties, CREATED, "date")  # not read, but it must be there to be written
    created = _parse_moment(CREATED, page["created_time"], refs.zone)
    return TaskPage(fields=fields, created_at=created, unknown_project_pages=unknown)


def parse_project_page(page: Mapping[str, Any], refs: Refs) -> ProjectFields:
    """Read a page object of the «Проекты» database."""
    properties = page["properties"]
    return ProjectFields(
        name=_read_text(properties, TITLE, "title"),
        aliases=_split_aliases(_read_text(properties, ALIASES, "rich_text")),
        default_category_id=_read_select(properties, CATEGORY, refs.categories),
        status=_read_select(properties, STATUS, PROJECT_STATUS_LABELS),
        description=_read_description(properties),
    )


def _value(properties: Mapping[str, Any], name: str, kind: str) -> Any:
    """The value of a property of the expected type; missing is not the same as empty."""
    prop = properties.get(name)
    if prop is None or prop.get("type") != kind or kind not in prop:
        raise MappingError(f"{name}: no property of type {kind}")
    return prop[kind]


def _read_text(properties: Mapping[str, Any], name: str, kind: str) -> str:
    """The visible text; formatting and link addresses are left out."""
    return "".join(part["plain_text"] for part in _value(properties, name, kind))


def _read_description(properties: Mapping[str, Any]) -> str | None:
    """The text with the address of every link after it: the database keeps text only.

    An address that is already visible is not repeated, so reading what the bot wrote
    adds nothing.
    """
    parts = _value(properties, DESCRIPTION, "rich_text")
    # One link may be cut into parts by formatting.
    links = [
        (href, "".join(part["plain_text"] for part in group))
        for href, group in groupby(parts, key=lambda part: part.get("href"))
    ]
    result = ""
    for index, (href, text) in enumerate(links):
        result += text
        if not href or _bare_url(href) in map(_bare_url, text.split()):
            continue
        address = f" ({href})"
        if not "".join(after for _, after in links[index + 1 :]).startswith(address):
            visible = result.rstrip()
            result = visible + address + result[len(visible) :]
    return result or None


def _bare_url(url: str) -> str:
    return URL_PREFIX.sub("", url).rstrip("/")


def _read_select[K](properties: Mapping[str, Any], name: str, labels: Mapping[K, str]) -> K | None:
    option = _value(properties, name, "select")
    if option is None:
        return None
    for value, label in labels.items():
        if label == option["name"]:
            return value
    raise MappingError(f"{name}: unknown option {option['name']!r}")


def _read_relation(
    properties: Mapping[str, Any], refs: Refs
) -> tuple[tuple[int, ...], tuple[str, ...]]:
    links = _value(properties, PROJECTS, "relation")
    if properties[PROJECTS].get("has_more"):
        raise MappingError(f"{PROJECTS}: the page does not carry all of its links")
    by_page = {_page_key(page_id): project for project, page_id in refs.project_pages.items()}
    known: list[int] = []
    unknown: list[str] = []
    for link in links:
        project_id = by_page.get(_page_key(link["id"]))
        if project_id is None:
            unknown.append(link["id"])
        else:
            known.append(project_id)
    return tuple(sorted(known)), tuple(unknown)


def _page_key(page_id: str) -> str:
    """Notion writes the same ID with or without dashes."""
    return page_id.replace("-", "").lower()


def _read_date(
    properties: Mapping[str, Any], name: str, zone: ZoneInfo
) -> tuple[datetime | None, bool]:
    """The start of a date in UTC and whether it has a time; a day alone is its end."""
    value = _value(properties, name, "date")
    if value is None:
        return None, False
    start: str = value["start"]
    if "T" not in start:
        try:
            day = date.fromisoformat(start)
        except ValueError:
            raise MappingError(f"{name}: not a date: {start!r}") from None
        return _in_zone(name, datetime.combine(day, END_OF_DAY, tzinfo=zone), UTC), False
    if value.get("time_zone"):
        try:
            zone = ZoneInfo(value["time_zone"])
        except (ZoneInfoNotFoundError, ValueError, OSError):
            raise MappingError(f"{name}: unknown time zone {value['time_zone']!r}") from None
    return _parse_moment(name, start, zone), True


def _parse_moment(name: str, value: str, zone: ZoneInfo) -> datetime:
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise MappingError(f"{name}: not a date: {value!r}") from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=zone)
    return _in_zone(name, moment, UTC)


def _same_date(
    name: str,
    read: datetime | None,
    read_has_time: bool,
    stored: datetime | None,
    stored_has_time: bool,
    zone: ZoneInfo,
) -> bool:
    """Whether Notion shows the stored value: the same minute, or the same day."""
    if read is None or stored is None or read_has_time != stored_has_time:
        return False
    if read_has_time:
        return read.replace(second=0, microsecond=0) == stored.replace(second=0, microsecond=0)
    return _in_zone(name, read, zone).date() == _in_zone(name, stored, zone).date()


def _same_completion(
    read: datetime | None, read_has_time: bool, stored: datetime | None, zone: ZoneInfo
) -> bool:
    """Whether Notion shows the stored moment of completion, which always has a time.

    A day alone is the same if the task was done on it. It may also have been stored as
    the end of that day in a time zone the owner has left since.
    """
    if read is None or stored is None or read_has_time:
        return _same_date(COMPLETED, read, read_has_time, stored, True, zone)
    day = _in_zone(COMPLETED, read, zone).date()
    if day == _in_zone(COMPLETED, stored, zone).date():
        return True
    offset = datetime.combine(day, END_OF_DAY, tzinfo=UTC) - stored
    return UTC_OFFSET_MIN <= offset <= UTC_OFFSET_MAX and not offset % UTC_OFFSET_STEP


def _split_aliases(text: str) -> tuple[str, ...]:
    """Aliases separated by commas or lines, quoted where `_join_aliases` quoted them."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    aliases: list[str] = []
    start = 0
    while start < len(text):
        match = ALIAS.match(text, start)
        assert match is not None  # the second branch matches anything, an empty string too
        quoted, plain = match.groups()
        alias = (plain if quoted is None else quoted.replace('""', '"')).strip()
        if alias:
            aliases.append(alias)
        start = match.end() + 1
    return tuple(aliases)
