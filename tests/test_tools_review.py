"""F-21 review: error text stays short, explicit null only where it clears a field, flat schemas."""

import json
from typing import Any

import pytest

from app.services.errors import InvalidInput
from app.services.tools import TOOLS, parse_call, tool_definitions

MAX_ERROR_LENGTH = 400


# --- 1. the error text never repeats what the model sent --------------------------------------


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("create_task", {"title": "Хлеб", "k" * 3000: 1}),
        ("update_task", {"task_ref": {"id": 1}, "changes": {"z" * 3000: 1}}),
        ("complete_task", {"task_ref": {"q" * 3000: "x"}}),
    ],
)
def test_long_extra_key_is_not_repeated_in_error(name: str, arguments: dict[str, Any]) -> None:
    with pytest.raises(InvalidInput) as exc:
        parse_call(name, arguments)

    message = str(exc.value)
    assert len(message) <= MAX_ERROR_LENGTH
    assert "k" * 100 not in message
    assert "z" * 100 not in message
    assert "q" * 100 not in message


def test_many_errors_still_give_a_short_message() -> None:
    arguments = {f"extra_{i}_" + "w" * 200: i for i in range(50)}
    with pytest.raises(InvalidInput) as exc:
        parse_call("create_task", {"title": "Хлеб", **arguments})

    assert len(str(exc.value)) <= MAX_ERROR_LENGTH


# --- 2. explicit null only where it clears a field --------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"title": None},
        {"status": None, "priority": None},
        {"kind": None},
        {"priority": None},
        {"category": None},
        {"projects": None},
        {"status": None},
    ],
)
def test_null_is_rejected_for_fields_that_cannot_be_cleared(changes: dict[str, Any]) -> None:
    with pytest.raises(InvalidInput):
        parse_call("update_task", {"task_ref": {"id": 1}, "changes": changes})


@pytest.mark.parametrize("field", ["description", "due", "recurrence"])
def test_null_clears_description_due_and_recurrence(field: str) -> None:
    call = parse_call("update_task", {"task_ref": {"id": 1}, "changes": {field: None}})

    changes = call.args.changes  # type: ignore[attr-defined]
    assert field in changes.model_fields_set
    assert getattr(changes, field) is None


@pytest.mark.parametrize(
    "field",
    [
        "morning_briefing_time",
        "morning_briefing_enabled",
        "evening_briefing_time",
        "evening_briefing_enabled",
        "weekly_report_time",
        "weekly_report_enabled",
        "monthly_report_time",
        "monthly_report_enabled",
        "timezone",
        "storage_language",
    ],
)
def test_null_is_rejected_for_every_setting(field: str) -> None:
    with pytest.raises(InvalidInput):
        parse_call("update_settings", {field: None})


def test_null_setting_next_to_valid_one_is_still_rejected() -> None:
    with pytest.raises(InvalidInput):
        parse_call("update_settings", {"timezone": "Asia/Dushanbe", "weekly_report_enabled": None})


# --- 3. schemas for the model: inline, no service keys, every field described -----------------


def walk(node: Any) -> list[dict[str, Any]]:
    """Every schema object inside a JSON schema (dict values of `properties` included)."""
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        found.append(node)
        for key, value in node.items():
            if key == "properties" and isinstance(value, dict):
                for child in value.values():
                    found.extend(walk(child))
            elif key != "properties":
                found.extend(walk(value))
    elif isinstance(node, list):
        for item in node:
            found.extend(walk(item))
    return found


def parameters(name: str) -> dict[str, Any]:
    return next(
        d["function"]["parameters"] for d in tool_definitions() if d["function"]["name"] == name
    )


def test_schemas_have_no_refs_or_defs() -> None:
    dumped = json.dumps(tool_definitions())

    assert "$ref" not in dumped
    assert "$defs" not in dumped
    assert "definitions" not in dumped


def test_schema_nodes_have_no_title_key() -> None:
    for definition in tool_definitions():
        for node in walk(definition["function"]["parameters"]):
            assert "title" not in node, definition["function"]["name"]


def test_every_property_has_a_description() -> None:
    for definition in tool_definitions():
        name = definition["function"]["name"]
        for node in walk(definition["function"]["parameters"]):
            for field, schema in node.get("properties", {}).items():
                assert schema.get("description"), f"{name}.{field}"


def test_task_ref_is_inlined_as_an_object() -> None:
    task_ref = parameters("complete_task")["properties"]["task_ref"]

    assert task_ref["type"] == "object"
    assert set(task_ref["properties"]) == {"id", "query"}


def test_enums_are_listed_inline() -> None:
    create = parameters("create_task")["properties"]

    assert create["priority"]["enum"] == ["high", "medium", "low"]
    assert create["kind"]["enum"] == ["task", "meeting"]
    status = parameters("update_task")["properties"]["changes"]["properties"]["status"]
    assert set(status["enum"]) == {"todo", "in_progress", "done", "cancelled"}


def test_due_description_states_the_format() -> None:
    due = parameters("create_task")["properties"]["due"]

    assert "YYYY-MM-DD" in due["description"]


def test_required_fields_are_listed() -> None:
    assert parameters("create_task")["required"] == ["title"]
    assert set(parameters("update_task")["required"]) == {"task_ref", "changes"}


def test_every_tool_still_has_a_definition() -> None:
    assert {d["function"]["name"] for d in tool_definitions()} == set(TOOLS)
