"""Review of F-48: links in descriptions, extreme dates, quotes in aliases, «Создана»."""

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from app.db.models import Task
from app.notion.mapping import (
    MappingError,
    TaskFields,
    parse_project_page,
    parse_task_page,
    project_properties,
    task_properties,
)
from tests.test_notion_mapping import (
    EMPTY,
    FULL,
    PROJECT,
    REFS,
    as_page,
    date_value,
    fragment,
    page_with,
)

URL = "https://example.com/x"
NEW_YORK = replace(REFS, zone=ZoneInfo("America/New_York"))


def link(content: str, url: str = URL) -> dict[str, Any]:
    part = fragment(content)
    part["text"]["link"] = {"url": url}
    part["href"] = url
    return part


def description_of(*parts: dict[str, Any]) -> str | None:
    return parse_task_page(page_with("Описание", rich_text=list(parts)), REFS).fields.description


# --- Links ---


@pytest.mark.parametrize(
    ("parts", "text"),
    [
        (
            [fragment("Прочитать "), link("договор"), fragment(", подписать")],
            f"Прочитать договор ({URL}), подписать",
        ),
        # The space belongs to the link: the address does not stick to the next word.
        ([link("договор "), fragment("подписать")], f"договор ({URL}) подписать"),
        # One link cut by formatting has one address.
        ([link("новый "), link("договор")], f"новый договор ({URL})"),
        (
            [link("раз"), link("два", "https://example.com/y")],
            f"раз ({URL})два (https://example.com/y)",
        ),
        # The address is already visible.
        ([fragment("см. "), link(URL)], f"см. {URL}"),
        ([link(f"см. {URL}")], f"см. {URL}"),
        ([link("example.com", "https://example.com/")], "example.com"),
        ([link("ivan@example.com", "mailto:ivan@example.com")], "ivan@example.com"),
        ([link("договор"), fragment(f" ({URL})")], f"договор ({URL})"),
        # Another address that only starts the same way is not the same address.
        ([link(f"{URL}2")], f"{URL}2 ({URL})"),
    ],
)
def test_a_link_in_a_description_keeps_its_address(parts: list[dict[str, Any]], text: str) -> None:
    assert description_of(*parts) == text


def test_a_mention_of_a_page_keeps_its_address() -> None:
    url = "https://www.notion.so/1f0c2a546b7e4f0e9d0a2f4f6b8c9d10"
    mention = {"type": "mention", "plain_text": "План", "href": url}

    assert description_of(mention) == f"План ({url})"


def test_a_kept_address_is_not_added_again() -> None:
    fields = parse_task_page(page_with("Описание", rich_text=[link("договор")]), REFS).fields

    for _ in range(3):
        fields = parse_task_page(as_page(task_properties(fields, REFS)), REFS).fields

    assert fields.description == f"договор ({URL})"


def test_a_link_in_a_project_description_keeps_its_address() -> None:
    page = as_page(project_properties(PROJECT, REFS), task=False)
    page["properties"]["Описание"]["rich_text"] = [link("Онлайн-школа")]

    assert parse_project_page(page, REFS).description == f"Онлайн-школа ({URL})"


def test_names_and_aliases_are_read_without_addresses() -> None:
    # A project is found by these words, an address among them would break that.
    page = as_page(project_properties(PROJECT, REFS), task=False)
    page["properties"]["Название"]["title"] = [link("SoftClub")]
    page["properties"]["Псевдонимы"]["rich_text"] = [link("Школа")]

    project = parse_project_page(page, REFS)

    assert (project.name, project.aliases) == ("SoftClub", ("Школа",))


# --- Dates at the edge of the calendar ---


@pytest.mark.parametrize("name", ["Дедлайн", "Выполнена"])
@pytest.mark.parametrize(
    ("start", "refs"),
    [
        ("0001-01-01T00:00:00+05:00", REFS),
        ("0001-01-01T00:00:00", REFS),
        ("9999-12-31", NEW_YORK),
        ("9999-12-31T23:00:00-05:00", REFS),
    ],
)
def test_a_date_out_of_range_is_a_mapping_error(name: str, start: str, refs: Any) -> None:
    with pytest.raises(MappingError, match=name):
        parse_task_page(page_with(name, date=date_value(start)), refs)


@pytest.mark.parametrize("has_time", [True, False])
def test_a_stored_date_out_of_range_is_a_mapping_error(has_time: bool) -> None:
    # Still a date in UTC, but not in Dushanbe.
    edge = datetime(9999, 12, 31, 23, 0, tzinfo=UTC)

    with pytest.raises(MappingError, match="Дедлайн"):
        task_properties(replace(EMPTY, due_at=edge, due_has_time=has_time), REFS)
    with pytest.raises(MappingError, match="Выполнена"):
        task_properties(replace(FULL, completed_at=edge), REFS)


# --- Aliases typed by hand ---


@pytest.mark.parametrize(
    ("typed", "aliases"),
    [
        ('"Ромашка, Лилия', ('"Ромашка', "Лилия")),
        ('"Ромашка\nЛилия\nШкола', ('"Ромашка', "Лилия", "Школа")),  # noqa: RUF001
        ('"Ромашка" Завод, Школа', ('"Ромашка" Завод', "Школа")),
        ('"Ромашка, "Лилия" Завод', ('"Ромашка', '"Лилия" Завод')),
        ('Завод "Лилия", Школа', ('Завод "Лилия"', "Школа")),
        # Closed quotes work as before.
        ('"Школа, часть 2" , Школа', ("Школа, часть 2", "Школа")),
        ('Школа, "Школа, часть 2"\r\nЛилия', ("Школа", "Школа, часть 2", "Лилия")),
        ('"", Школа', ("Школа",)),
    ],
)
def test_quotes_typed_by_hand(typed: str, aliases: tuple[str, ...]) -> None:
    page = as_page(project_properties(PROJECT, REFS), task=False)
    page["properties"]["Псевдонимы"]["rich_text"] = [fragment(typed)]

    assert parse_project_page(page, REFS).aliases == aliases


def test_a_very_long_alias_is_read() -> None:
    project = replace(PROJECT, aliases=("а" * 140_000, "Школа"))  # noqa: RUF001
    page = as_page(project_properties(project, REFS), task=False)

    assert parse_project_page(page, REFS) == project


# --- «Создана»: the database is the source, Notion only shows it ---

CREATED_AT = datetime(2025, 11, 3, 4, 30, 15, tzinfo=UTC)


def test_the_created_date_comes_from_the_stored_task() -> None:
    task = Task(title="Урок", due_has_time=False, created_at=CREATED_AT)

    assert TaskFields.of(task, []).created_at == CREATED_AT


@pytest.mark.parametrize(
    "edited", [None, date_value("2020-01-01"), date_value("2020-01-01T10:00:00+05:00")]
)
def test_an_edit_of_the_created_date_in_notion_changes_nothing(edited: Any) -> None:
    known = replace(FULL, created_at=CREATED_AT)
    page = as_page(task_properties(known, REFS))
    page["properties"]["Создана"]["date"] = edited

    assert parse_task_page(page, REFS, known=known).fields == known


def test_the_created_date_of_an_unknown_page_is_not_taken_from_the_property() -> None:
    page = page_with("Создана", date=date_value("2020-01-01"))

    result = parse_task_page(page, REFS)

    assert result.fields.created_at is None
    assert result.created_at == datetime(2026, 3, 1, 9, 0, tzinfo=UTC)


def test_an_unknown_created_date_is_left_alone_in_notion() -> None:
    assert "Создана" not in task_properties(FULL, REFS)


def test_the_created_property_of_another_type_is_an_error() -> None:
    page = page_with("Создана", type="created_time", created_time="2026-03-01T09:00:00.000Z")

    with pytest.raises(MappingError, match="Создана"):
        parse_task_page(page, REFS)
