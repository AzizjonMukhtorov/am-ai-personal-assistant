"""F-48: tasks and projects turned into Notion page properties and back.

The table is docs/DATABASE.md, «Соответствие полей Notion». Pure functions: no
network, no token, no database. Pages are built in the shape the Notion API
returns them; properties are checked in the shape it accepts them.
"""

import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from app.db.models import (
    Project,
    ProjectStatus,
    Task,
    TaskKind,
    TaskPriority,
    TaskSource,
    TaskStatus,
)
from app.notion.mapping import (
    MappingError,
    ProjectFields,
    Refs,
    TaskFields,
    parse_project_page,
    parse_task_page,
    project_properties,
    task_properties,
)

DUSHANBE = ZoneInfo("Asia/Dushanbe")  # UTC+5
CATEGORIES = {1: "Teaching", 3: "Development", 5: "Startup & Business"}
SOFTCLUB = "1f0c2a54-6b7e-4f0e-9d0a-2f4f6b8c9d10"
COURSE = "2a1d3b65-7c8f-4a1f-ae1b-3a5a7c9dae21"
REFS = Refs(zone=DUSHANBE, categories=CATEGORIES, project_pages={7: SOFTCLUB, 9: COURSE})

FULL = TaskFields(
    title="Подготовить урок",
    description="напомни подготовить урок в пятницу в 15:00",
    status=TaskStatus.IN_PROGRESS,
    priority=TaskPriority.HIGH,
    kind=TaskKind.MEETING,
    category_id=5,
    project_ids=(7, 9),
    due_at=datetime(2026, 3, 6, 10, 0, tzinfo=UTC),
    due_has_time=True,
    source=TaskSource.VOICE,
    completed_at=datetime(2026, 3, 6, 11, 30, 15, tzinfo=UTC),
)
EMPTY = TaskFields(
    title="Купить хлеб",
    description=None,
    status=TaskStatus.TODO,
    priority=TaskPriority.MEDIUM,
    kind=TaskKind.TASK,
    category_id=1,
    project_ids=(),
    due_at=None,
    due_has_time=False,
    source=TaskSource.TEXT,
    completed_at=None,
)
PROJECT = ProjectFields(
    name="SoftClub Online",
    aliases=("Софтклаб", "SoftClub"),
    default_category_id=3,
    status=ProjectStatus.ACTIVE,
    description="Онлайн-школа",
)

CREATED = "2026-03-01T09:00:00.000Z"
ANNOTATIONS = {
    "bold": False,
    "italic": False,
    "strikethrough": False,
    "underline": False,
    "code": False,
    "color": "default",
}


def fragment(content: str) -> dict[str, Any]:
    """One rich text object of an API response."""
    return {
        "type": "text",
        "text": {"content": content, "link": None},
        "annotations": dict(ANNOTATIONS),
        "plain_text": content,
        "href": None,
    }


def as_value(name: str, written: dict[str, Any]) -> dict[str, Any]:
    """A written property as the API returns it."""
    ((kind, value),) = written.items()
    result: dict[str, Any] = {"id": name[:4], "type": kind}
    if kind in ("title", "rich_text"):
        result[kind] = [fragment(part["text"]["content"]) for part in value]
    elif kind == "select":
        result[kind] = None if value is None else {"id": "opt", "color": "gray", **value}
    elif kind == "date":
        result[kind] = None if value is None else {"end": None, "time_zone": None, **value}
    else:
        result[kind] = value
        result["has_more"] = False
    return result


def as_page(properties: dict[str, Any], *, task: bool = True) -> dict[str, Any]:
    values = {name: as_value(name, value) for name, value in properties.items()}
    if task:
        values.setdefault("Создана", {"id": "crt", "type": "date", "date": None})
    else:
        values["Задачи"] = {"id": "tsk", "type": "relation", "relation": [], "has_more": False}
    return {
        "object": "page",
        "id": str(uuid.uuid4()),
        "created_time": CREATED,
        "last_edited_time": CREATED,
        "archived": False,
        "properties": values,
    }


def page_with(name: str, **value: Any) -> dict[str, Any]:
    """The full task's page with one property's value replaced."""
    page = as_page(task_properties(FULL, REFS))
    page["properties"][name].update(value)
    return page


def date_value(start: str, end: str | None = None, time_zone: str | None = None) -> dict[str, Any]:
    return {"start": start, "end": end, "time_zone": time_zone}


def text_of(prop: dict[str, Any]) -> str:
    (parts,) = prop.values()
    return "".join(part["text"]["content"] for part in parts)


def select(name: str) -> dict[str, Any]:
    return {"select": {"name": name}}


def rich(content: str) -> list[dict[str, Any]]:
    return [{"type": "text", "text": {"content": content}}]


# --- Task to Notion ---


def test_task_properties_in_api_format() -> None:
    assert task_properties(FULL, REFS) == {
        "Название": {"title": rich("Подготовить урок")},
        "Описание": {"rich_text": rich("напомни подготовить урок в пятницу в 15:00")},
        "Статус": select("В работе"),
        "Приоритет": select("Высокий"),
        "Тип": select("Встреча"),
        "Категория": select("Startup & Business"),
        "Проекты": {"relation": [{"id": SOFTCLUB}, {"id": COURSE}]},
        "Дедлайн": {"date": {"start": "2026-03-06T15:00:00+05:00"}},
        "Источник": select("Голос"),
        "Выполнена": {"date": {"start": "2026-03-06T16:30:15.000+05:00"}},
    }


def test_empty_fields_clear_the_notion_values() -> None:
    properties = task_properties(EMPTY, REFS)

    # Every writable property is sent, so a cleared field is cleared in Notion too.
    assert properties["Описание"] == {"rich_text": []}
    assert properties["Проекты"] == {"relation": []}
    assert properties["Дедлайн"] == {"date": None}
    assert properties["Выполнена"] == {"date": None}
    assert set(properties) == set(task_properties(FULL, REFS))


def test_the_created_date_of_the_task_is_written() -> None:
    created_at = datetime(2025, 11, 3, 4, 30, 15, tzinfo=UTC)

    properties = task_properties(replace(FULL, created_at=created_at), REFS)

    assert properties["Создана"] == {"date": {"start": "2025-11-03T09:30:15.000+05:00"}}


@pytest.mark.parametrize(
    ("field", "value", "prop", "label"),
    [
        ("status", TaskStatus.TODO, "Статус", "К выполнению"),
        ("status", TaskStatus.IN_PROGRESS, "Статус", "В работе"),
        ("status", TaskStatus.DONE, "Статус", "Выполнено"),
        ("status", TaskStatus.CANCELLED, "Статус", "Отменено"),
        ("priority", TaskPriority.HIGH, "Приоритет", "Высокий"),
        ("priority", TaskPriority.MEDIUM, "Приоритет", "Средний"),
        ("priority", TaskPriority.LOW, "Приоритет", "Низкий"),
        ("kind", TaskKind.TASK, "Тип", "Задача"),
        ("kind", TaskKind.MEETING, "Тип", "Встреча"),
        ("source", TaskSource.TEXT, "Источник", "Текст"),
        ("source", TaskSource.VOICE, "Источник", "Голос"),
        ("source", TaskSource.FORWARDED, "Источник", "Пересланное"),
    ],
)
def test_select_values_both_ways(field: str, value: str, prop: str, label: str) -> None:
    properties = task_properties(replace(FULL, **{field: value}), REFS)

    assert properties[prop] == select(label)
    assert getattr(parse_task_page(as_page(properties), REFS).fields, field) is value


def test_due_without_time_is_a_local_date() -> None:
    # 2026-03-06 23:59:59 in Dushanbe.
    task = replace(EMPTY, due_at=datetime(2026, 3, 6, 18, 59, 59, tzinfo=UTC))

    assert task_properties(task, REFS)["Дедлайн"] == {"date": {"start": "2026-03-06"}}


def test_the_day_is_taken_in_the_owners_time_zone() -> None:
    # End of 6 March in New York is already 7 March in UTC.
    refs = replace(REFS, zone=ZoneInfo("America/New_York"))
    task = replace(EMPTY, due_at=datetime(2026, 3, 7, 4, 59, 59, tzinfo=UTC))

    properties = task_properties(task, refs)

    assert properties["Дедлайн"] == {"date": {"start": "2026-03-06"}}
    assert parse_task_page(as_page(properties), refs).fields == task


@pytest.mark.parametrize(
    "changes",
    [
        {"category_id": 99},
        {"project_ids": (7, 8)},  # project 8 has no Notion page yet
    ],
)
def test_a_link_without_a_notion_counterpart_is_an_error(changes: dict[str, Any]) -> None:
    # Leaving the link out would erase it here once the page is read back.
    with pytest.raises(MappingError):
        task_properties(replace(FULL, **changes), REFS)


def test_more_projects_than_one_request_takes_is_an_error() -> None:
    pages = {number: str(uuid.uuid4()) for number in range(101)}
    refs = replace(REFS, project_pages=pages)

    with pytest.raises(MappingError):
        task_properties(replace(EMPTY, project_ids=tuple(pages)), refs)


# --- Long text ---


def utf16_length(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


@pytest.mark.parametrize(
    "value",
    [
        "а" * 2000,
        "а" * 2001,
        "слово \n" * 1500,
        "🚀" * 2500,  # two UTF-16 units each
        "а" + "🚀" * 1000,  # an emoji on the border
    ],
)
def test_long_text_is_split_and_joined_back(value: str) -> None:
    task = replace(FULL, title=value, description=value)

    properties = task_properties(task, REFS)

    for name in ("Название", "Описание"):
        (parts,) = properties[name].values()
        assert all(utf16_length(part["text"]["content"]) <= 2000 for part in parts)
        assert len(parts) <= 100
        assert text_of(properties[name]) == value
    assert parse_task_page(as_page(properties), REFS).fields == task


@pytest.mark.parametrize("field", ["title", "description"])
def test_text_beyond_notion_limits_is_an_error_not_cut(field: str) -> None:
    with pytest.raises(MappingError):
        task_properties(replace(FULL, **{field: "а" * 200_001}), REFS)


# --- Notion to task ---


@pytest.mark.parametrize(
    "task",
    [
        FULL,
        EMPTY,
        replace(EMPTY, due_at=datetime(2026, 3, 6, 18, 59, 59, tzinfo=UTC)),
        # Exactly the end of a day, but the time was said.
        replace(EMPTY, due_at=datetime(2026, 3, 6, 18, 59, 59, tzinfo=UTC), due_has_time=True),
        replace(EMPTY, description="  с отступом\nи, запятыми  "),
    ],
)
def test_round_trip(task: TaskFields) -> None:
    page = parse_task_page(as_page(task_properties(task, REFS)), REFS)

    assert page.fields == task
    assert page.unknown_project_pages == ()
    assert page.created_at == datetime(2026, 3, 1, 9, 0, tzinfo=UTC)


def test_fields_of_a_stored_task() -> None:
    task = Task(
        title=FULL.title,
        description=FULL.description,
        status=FULL.status,
        priority=FULL.priority,
        kind=FULL.kind,
        category_id=FULL.category_id,
        due_at=FULL.due_at,
        due_has_time=FULL.due_has_time,
        source=FULL.source,
        completed_at=FULL.completed_at,
    )

    assert TaskFields.of(task, [9, 7]) == FULL


def test_formatted_text_is_read_as_plain_text() -> None:
    parts = [fragment("Позвонить "), fragment("Ивану")]
    parts[1]["annotations"]["bold"] = True
    mention = {"type": "mention", "plain_text": " сегодня", "annotations": ANNOTATIONS}

    page = page_with("Название", title=[*parts, mention])

    assert parse_task_page(page, REFS).fields.title == "Позвонить Ивану сегодня"


def test_a_page_filled_only_with_a_title() -> None:
    # A page the owner added in Notion: what is empty stays empty, defaults are not invented.
    bare = as_page(task_properties(EMPTY, REFS))
    for name in ("Статус", "Приоритет", "Тип", "Категория", "Источник"):
        bare["properties"][name]["select"] = None

    fields = parse_task_page(bare, REFS).fields

    assert fields == replace(
        EMPTY, status=None, priority=None, kind=None, category_id=None, source=None
    )


@pytest.mark.parametrize(
    ("start", "at", "has_time"),
    [
        ("2026-03-06", datetime(2026, 3, 6, 18, 59, 59, tzinfo=UTC), False),
        ("2026-03-06T15:00:00.000+05:00", datetime(2026, 3, 6, 10, 0, tzinfo=UTC), True),
        ("2026-03-06T10:00:00.000Z", datetime(2026, 3, 6, 10, 0, tzinfo=UTC), True),
        ("2026-03-06T13:00:00.000+03:00", datetime(2026, 3, 6, 10, 0, tzinfo=UTC), True),
        ("2026-03-06T15:00:00", datetime(2026, 3, 6, 10, 0, tzinfo=UTC), True),
    ],
)
def test_reading_a_due_date(start: str, at: datetime, has_time: bool) -> None:
    fields = parse_task_page(page_with("Дедлайн", date=date_value(start)), REFS).fields

    assert (fields.due_at, fields.due_has_time) == (at, has_time)


def test_a_time_without_offset_uses_the_time_zone_of_the_value() -> None:
    value = date_value("2026-03-06T13:00:00", time_zone="Europe/Moscow")

    fields = parse_task_page(page_with("Дедлайн", date=value), REFS).fields

    assert fields.due_at == datetime(2026, 3, 6, 10, 0, tzinfo=UTC)


def test_a_date_range_is_read_by_its_start() -> None:
    value = date_value("2026-03-06", end="2026-03-09")

    fields = parse_task_page(page_with("Дедлайн", date=value), REFS).fields

    assert fields.due_at == datetime(2026, 3, 6, 18, 59, 59, tzinfo=UTC)


def test_unchanged_values_keep_what_the_database_has() -> None:
    # Notion may keep fewer digits than the database; that is not an edit.
    known = replace(
        FULL,
        due_at=datetime(2026, 3, 6, 10, 0, 42, tzinfo=UTC),
        completed_at=datetime(2026, 3, 6, 11, 30, 15, 123456, tzinfo=UTC),
    )
    page = page_with("Дедлайн", date=date_value("2026-03-06T15:00:00.000+05:00"))
    page["properties"]["Выполнена"]["date"] = date_value("2026-03-06T11:30:00.000Z")

    assert parse_task_page(page, REFS, known=known).fields == known


def test_an_unchanged_day_keeps_the_stored_moment() -> None:
    # Stored as the end of the day in the zone the owner had then.
    known = replace(EMPTY, due_at=datetime(2026, 3, 6, 9, 0, tzinfo=UTC))
    page = as_page(task_properties(known, REFS))

    assert parse_task_page(page, REFS, known=known).fields == known


@pytest.mark.parametrize(
    ("start", "at", "has_time"),
    [
        ("2026-03-06T15:01:00.000+05:00", datetime(2026, 3, 6, 10, 1, tzinfo=UTC), True),
        ("2026-03-06", datetime(2026, 3, 6, 18, 59, 59, tzinfo=UTC), False),
    ],
)
def test_an_edit_in_notion_wins_over_the_known_value(
    start: str, at: datetime, has_time: bool
) -> None:
    page = page_with("Дедлайн", date=date_value(start))

    fields = parse_task_page(page, REFS, known=FULL).fields

    assert (fields.due_at, fields.due_has_time) == (at, has_time)


def test_dates_cleared_in_notion_are_cleared() -> None:
    page = page_with("Дедлайн", date=None)
    page["properties"]["Выполнена"]["date"] = None

    fields = parse_task_page(page, REFS, known=FULL).fields

    assert (fields.due_at, fields.due_has_time, fields.completed_at) == (None, False, None)


def test_project_pages_are_recognised_without_dashes() -> None:
    refs = replace(REFS, project_pages={7: SOFTCLUB.replace("-", "").upper()})
    page = page_with("Проекты", relation=[{"id": SOFTCLUB}])

    assert parse_task_page(page, refs).fields.project_ids == (7,)


def test_projects_come_back_in_id_order() -> None:
    page = page_with("Проекты", relation=[{"id": COURSE}, {"id": SOFTCLUB}])

    assert parse_task_page(page, REFS).fields.project_ids == (7, 9)


def test_a_link_to_an_unknown_project_page_is_reported() -> None:
    stranger = str(uuid.uuid4())
    page = page_with("Проекты", relation=[{"id": SOFTCLUB}, {"id": stranger}])

    result = parse_task_page(page, REFS)

    assert result.fields.project_ids == (7,)
    assert result.unknown_project_pages == (stranger,)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("Статус", {"select": {"name": "Отложено"}}),
        ("Приоритет", {"select": {"name": "high"}}),
        ("Категория", {"select": {"name": "Хобби"}}),
        ("Дедлайн", {"date": {"start": "скоро", "end": None, "time_zone": None}}),
        (
            "Дедлайн",
            {"date": {"start": "2026-03-06T10:00:00", "end": None, "time_zone": "Mars/Base"}},
        ),
        # A cut list of links: the rest would be lost.
        ("Проекты", {"has_more": True}),
        # The owner changed the property type.
        ("Статус", {"type": "status", "status": {"name": "В работе"}}),
    ],
)
def test_a_value_the_bot_cannot_read_is_an_error(name: str, value: dict[str, Any]) -> None:
    with pytest.raises(MappingError, match=name):
        parse_task_page(page_with(name, **value), REFS)


@pytest.mark.parametrize(
    "name",
    ["Название", "Описание", "Статус", "Проекты", "Дедлайн", "Создана", "Выполнена"],
)
def test_a_missing_property_is_an_error_not_an_empty_value(name: str) -> None:
    page = as_page(task_properties(FULL, REFS))
    del page["properties"][name]

    with pytest.raises(MappingError, match=name):
        parse_task_page(page, REFS)


# --- Projects ---


def test_project_properties_in_api_format() -> None:
    # «Задачи» is the other side of the relation: Notion fills it from the tasks.
    assert project_properties(PROJECT, REFS) == {
        "Название": {"title": rich("SoftClub Online")},
        "Псевдонимы": {"rich_text": rich("Софтклаб, SoftClub")},
        "Категория": select("Development"),
        "Статус": select("Активен"),
        "Описание": {"rich_text": rich("Онлайн-школа")},
    }


@pytest.mark.parametrize(
    "project",
    [
        PROJECT,
        replace(PROJECT, aliases=(), default_category_id=None, description=None),
        replace(PROJECT, status=ProjectStatus.ARCHIVED),
        replace(PROJECT, aliases=("Курс, часть 2", "C#")),
        replace(PROJECT, aliases=('"Ромашка"', 'ООО "Луч"', 'а", "б', ",", '"')),
        replace(PROJECT, aliases=tuple(f"{number}" + "а" * 99 for number in range(30))),
    ],
)
def test_project_round_trip(project: ProjectFields) -> None:
    page = as_page(project_properties(project, REFS), task=False)

    assert parse_project_page(page, REFS) == project


def test_archived_project_label() -> None:
    project = replace(PROJECT, status=ProjectStatus.ARCHIVED)

    assert project_properties(project, REFS)["Статус"] == select("В архиве")


@pytest.mark.parametrize(
    ("typed", "aliases"),
    [
        ("Софтклаб,SoftClub ,  СК", ("Софтклаб", "SoftClub", "СК")),
        ("Софтклаб\nSoftClub", ("Софтклаб", "SoftClub")),
        ("Софтклаб, , \n", ("Софтклаб",)),
        ("   ", ()),
    ],
)
def test_aliases_typed_by_hand(typed: str, aliases: tuple[str, ...]) -> None:
    page = as_page(project_properties(PROJECT, REFS), task=False)
    page["properties"]["Псевдонимы"]["rich_text"] = [fragment(typed)]

    assert parse_project_page(page, REFS).aliases == aliases


def test_fields_of_a_stored_project() -> None:
    project = Project(
        name=PROJECT.name,
        aliases=list(PROJECT.aliases),
        default_category_id=PROJECT.default_category_id,
        status=PROJECT.status,
        description=PROJECT.description,
    )

    assert ProjectFields.of(project) == PROJECT


def test_a_missing_project_property_is_an_error() -> None:
    page = as_page(project_properties(PROJECT, REFS), task=False)
    del page["properties"]["Псевдонимы"]

    with pytest.raises(MappingError, match="Псевдонимы"):
        parse_project_page(page, REFS)
