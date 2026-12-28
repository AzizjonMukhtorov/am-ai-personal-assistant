"""An empty argument of the model for a new task or project is one that was not given.

Models fill the arguments they have nothing for with "" or null. A call must not be refused
for that. An empty name, a wrong value and an empty value in a change of a task still are.
"""

from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.errors import InvalidInput
from app.services.tools import CreateTaskArgs, parse_call
from tests.test_create_project import all_projects, confirm, propose
from tests.test_text_message import (
    FakeAI,
    Harness,
    all_tasks,
    calls_reply,
    create,
    migrated,  # noqa: F401
    session_factory,  # noqa: F401
)

Factory = async_sessionmaker[AsyncSession]

TASK_FIELDS = ("description", "due", "kind", "priority", "category", "recurrence")
TASK_LISTS = ("projects", "reminders")
PROJECT_FIELDS = ("default_category", "description")


def empties(fields: tuple[str, ...], lists: tuple[str, ...]) -> list[dict[str, Any]]:
    single = [{name: value} for name in fields for value in ("", "  ", None)]
    several = [{name: value} for name in lists for value in ("", None, [""], [None, " "])]
    return [*single, *several, dict.fromkeys((*fields, *lists), "")]


@pytest.mark.parametrize("empty", empties(TASK_FIELDS, TASK_LISTS))
def test_empty_argument_of_a_task_is_one_not_given(empty: dict[str, Any]) -> None:
    given = parse_call("create_task", {"title": "Купить хлеб", **empty})

    assert given.args.model_dump() == CreateTaskArgs(title="Купить хлеб").model_dump()


@pytest.mark.parametrize("empty", empties(PROJECT_FIELDS, ("aliases",)))
def test_empty_argument_of_a_project_is_one_not_given(empty: dict[str, Any]) -> None:
    bare = parse_call("create_project", {"name": "Юпитер"})
    given = parse_call("create_project", {"name": "Юпитер", **empty})

    assert given.args.model_dump() == bare.args.model_dump()


async def test_task_is_made_in_spite_of_empty_arguments(
    session_factory: Factory,  # noqa: F811
) -> None:
    empty = dict.fromkeys((*TASK_FIELDS, *TASK_LISTS), "")
    harness = Harness(session_factory, FakeAI(calls_reply(create("Купить хлеб", **empty))))

    await harness.say("купить хлеб")

    [task] = await all_tasks(session_factory)
    assert (task.title, task.due_at, task.description) == ("Купить хлеб", None, None)


async def test_project_is_made_in_spite_of_empty_arguments(
    session_factory: Factory,  # noqa: F811
) -> None:
    empty = dict.fromkeys((*PROJECT_FIELDS, "aliases"), "")

    await confirm(session_factory, await propose(session_factory, name="Юпитер", **empty))

    [project] = await all_projects(session_factory)
    assert (project.name, project.aliases, project.description) == ("Юпитер", [], None)


def test_given_values_of_a_list_are_kept() -> None:
    args = parse_call("create_task", {"title": "Отчёт", "projects": ["", "Юпитер", None]}).args

    assert isinstance(args, CreateTaskArgs)
    assert args.projects == ["Юпитер"]


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("create_task", {"title": ""}),
        ("create_task", {"title": None}),
        ("create_task", {"due": ""}),
        ("create_task", {"title": "Отчёт", "due": "завтра"}),
        ("create_task", {"title": "Отчёт", "priority": "huge"}),
        ("create_task", {"title": "Отчёт", "projects": [1]}),
        ("create_task", {"title": "Отчёт", "unknown": ""}),
        ("create_project", {"name": " "}),
        ("create_project", {"name": "Юпитер", "unknown": None}),
        # In a change an empty value could wipe what is stored.
        ("update_task", {"task_ref": {"id": 1}, "changes": {"due": ""}}),
        ("update_task", {"task_ref": {"id": 1}, "changes": {"category": ""}}),
        ("update_task", {"task_ref": {"id": 1}, "changes": {"projects": None}}),
    ],
)
def test_wrong_arguments_are_still_refused(tool: str, arguments: dict[str, Any]) -> None:
    with pytest.raises(InvalidInput):
        parse_call(tool, arguments)
