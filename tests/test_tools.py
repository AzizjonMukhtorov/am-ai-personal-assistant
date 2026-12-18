"""F-21: registry of AI tools; arguments are checked before anything runs."""

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import Task
from app.services.clock import FixedClock
from app.services.errors import InvalidInput, NotFound
from app.services.tools import (
    TOOLS,
    ParsedCall,
    UnknownTool,
    check_call,
    parse_call,
    tool_definitions,
)
from app.services.uow import UnitOfWork
from tests.test_complete_task import (  # noqa: F401 - pytest fixtures
    NOW,
    make_task,
    make_user,
    migrated,
    session_factory,
)

ROOT = Path(__file__).resolve().parent.parent


def api_tool_names() -> set[str]:
    """Tool names from the «Функции для ИИ» section of docs/API.md."""
    text = (ROOT / "docs" / "API.md").read_text(encoding="utf-8")
    section = text.split("## Функции для ИИ", 1)[1].split("\n## ", 1)[0]
    return set(re.findall(r"^### `(\w+)`", section, flags=re.MULTILINE))


# --- registry ---------------------------------------------------------------------------------


def test_registry_matches_api_md() -> None:
    names = api_tool_names()
    assert "create_task" in names  # the parser found the section
    assert set(TOOLS) == names


def test_tool_definitions_are_openai_functions_for_every_tool() -> None:
    definitions = tool_definitions()

    assert {d["function"]["name"] for d in definitions} == set(TOOLS)
    for definition in definitions:
        assert definition["type"] == "function"
        parameters = definition["function"]["parameters"]
        assert parameters["type"] == "object"
        assert "user_id" not in parameters.get("properties", {})
        assert definition["function"]["description"]


# --- shape checks, before execution -----------------------------------------------------------


def test_valid_create_task_is_parsed() -> None:
    call = parse_call(
        "create_task",
        {
            "title": "Купить хлеб",
            "due": "2026-12-19",
            "kind": "task",
            "priority": "high",
            "category": "Family",
            "projects": ["Дом"],
        },
    )

    assert isinstance(call, ParsedCall)
    assert call.name == "create_task"
    assert call.args.title == "Купить хлеб"  # type: ignore[attr-defined]


def test_unknown_tool_is_rejected() -> None:
    with pytest.raises(UnknownTool):
        parse_call("drop_database", {})


def test_unknown_tool_is_an_invalid_input() -> None:
    assert issubclass(UnknownTool, InvalidInput)


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("create_task", {"title": "Хлеб", "colour": "red"}),
        ("create_task", {"title": "Хлеб", "archived_at": "2026-12-19"}),
        ("complete_task", {"task_ref": {"id": 1}, "force": True}),
        ("update_task", {"task_ref": {"id": 1}, "changes": {"completed_at": "2026-12-19"}}),
    ],
)
def test_extra_field_is_rejected(name: str, arguments: dict[str, Any]) -> None:
    with pytest.raises(InvalidInput):
        parse_call(name, arguments)


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("create_task", {"title": "Хлеб", "priority": "urgent"}),
        ("create_task", {"title": "Хлеб", "kind": "call"}),
        ("update_task", {"task_ref": {"id": 1}, "changes": {"status": "finished"}}),
        ("search_tasks", {"kind": "event"}),
        ("search_tasks", {"status": ["todo", "lost"]}),
    ],
)
def test_wrong_enum_is_rejected(name: str, arguments: dict[str, Any]) -> None:
    with pytest.raises(InvalidInput):
        parse_call(name, arguments)


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"title": ""},
        {"title": "   "},
        {"title": "Хлеб", "due": "завтра"},
        {"title": "Хлеб", "due": "2026-13-45"},
        {"title": "Хлеб", "reminders": ["вечером"]},
    ],
)
def test_bad_create_task_arguments_are_rejected(arguments: dict[str, Any]) -> None:
    with pytest.raises(InvalidInput):
        parse_call("create_task", arguments)


@pytest.mark.parametrize(
    "task_ref",
    [{}, {"id": 1, "query": "хлеб"}, {"id": 0}, {"id": -5}, {"id": 2**63}, {"query": " "}],
)
def test_task_ref_needs_exactly_one_valid_id_or_query(task_ref: dict[str, Any]) -> None:
    with pytest.raises(InvalidInput):
        parse_call("complete_task", {"task_ref": task_ref})


def test_task_ref_by_query_is_accepted() -> None:
    call = parse_call("delete_task", {"task_ref": {"query": "логотип"}})

    assert call.args.task_ref.query == "логотип"  # type: ignore[attr-defined]


def test_update_task_needs_at_least_one_change() -> None:
    with pytest.raises(InvalidInput):
        parse_call("update_task", {"task_ref": {"id": 1}, "changes": {}})


@pytest.mark.parametrize(
    "arguments",
    [
        {"timezone": "Mars/Olympus"},
        {"morning_briefing_time": "25:00"},
        {"storage_language": "en"},
        {},
    ],
)
def test_bad_settings_are_rejected(arguments: dict[str, Any]) -> None:
    with pytest.raises(InvalidInput):
        parse_call("update_settings", arguments)


def test_search_limit_has_bounds() -> None:
    assert parse_call("search_tasks", {}).args.limit == 20  # type: ignore[attr-defined]
    with pytest.raises(InvalidInput):
        parse_call("search_tasks", {"limit": 0})
    with pytest.raises(InvalidInput):
        parse_call("search_tasks", {"limit": 10_000})


def test_rejection_message_does_not_echo_long_model_input() -> None:
    junk = "x" * 5000
    with pytest.raises(InvalidInput) as exc:
        parse_call("create_task", {"title": "Хлеб", "priority": junk})
    assert junk not in str(exc.value)


# --- user_id from the model is ignored -------------------------------------------------------


def test_user_id_from_model_is_dropped() -> None:
    call = parse_call("create_task", {"title": "Хлеб", "user_id": 999})

    assert "user_id" not in call.args.model_dump()


def test_user_id_inside_changes_is_dropped() -> None:
    call = parse_call(
        "update_task", {"task_ref": {"id": 1}, "changes": {"title": "Хлеб", "user_id": 999}}
    )

    assert "user_id" not in call.args.changes.model_dump()  # type: ignore[attr-defined]


# --- context checks against the database, before execution ----------------------------------


async def check(
    factory: async_sessionmaker[AsyncSession], user_id: int, name: str, arguments: dict[str, Any]
) -> None:
    async with UnitOfWork(factory, user_id, clock=FixedClock(NOW)) as uow:
        await check_call(uow, parse_call(name, arguments))


async def test_existing_task_id_passes(session_factory: async_sessionmaker[AsyncSession]) -> None:  # noqa: F811
    owner = await make_user(session_factory, 1001)
    task_id = await make_task(session_factory, owner, title="Логотип")

    await check(session_factory, owner, "complete_task", {"task_ref": {"id": task_id}})


async def test_missing_task_id_is_rejected(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    owner = await make_user(session_factory, 1001)

    with pytest.raises(NotFound):
        await check(session_factory, owner, "delete_task", {"task_ref": {"id": 424242}})


async def test_archived_task_id_is_rejected(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    owner = await make_user(session_factory, 1001)
    task_id = await make_task(session_factory, owner, title="Старое")
    async with session_factory() as session:
        await session.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(archived_at=datetime(2026, 1, 1, tzinfo=UTC))
        )
        await session.commit()

    with pytest.raises(NotFound):
        await check(
            session_factory,
            owner,
            "update_task",
            {"task_ref": {"id": task_id}, "changes": {"title": "Новое"}},
        )


async def test_foreign_task_is_rejected_even_with_its_user_id_from_model(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    owner = await make_user(session_factory, 1001)
    stranger = await make_user(session_factory, 2002)
    foreign_task = await make_task(session_factory, stranger, title="Чужая")

    with pytest.raises(NotFound):
        await check(
            session_factory,
            owner,
            "complete_task",
            {"task_ref": {"id": foreign_task}, "user_id": stranger},
        )


async def test_own_task_passes_even_with_foreign_user_id_from_model(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    owner = await make_user(session_factory, 1001)
    stranger = await make_user(session_factory, 2002)
    task_id = await make_task(session_factory, owner, title="Своя")

    await check(
        session_factory, owner, "complete_task", {"task_ref": {"id": task_id}, "user_id": stranger}
    )


async def test_task_ref_by_query_is_not_looked_up_here(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    owner = await make_user(session_factory, 1001)

    await check(session_factory, owner, "complete_task", {"task_ref": {"query": "что угодно"}})


async def test_known_category_name_passes_case_insensitive(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    owner = await make_user(session_factory, 1001)

    await check(session_factory, owner, "create_task", {"title": "Хлеб", "category": "family"})


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("create_task", {"title": "Хлеб", "category": "Космос"}),
        ("update_task", {"task_ref": {"query": "хлеб"}, "changes": {"category": "Космос"}}),
        ("search_tasks", {"categories": ["Family", "Космос"]}),
        ("create_project", {"name": "Школа", "default_category": "Космос"}),
    ],
)
async def test_unknown_category_name_is_rejected(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
    name: str,
    arguments: dict[str, Any],
) -> None:
    owner = await make_user(session_factory, 1001)

    with pytest.raises(InvalidInput):
        await check(session_factory, owner, name, arguments)
