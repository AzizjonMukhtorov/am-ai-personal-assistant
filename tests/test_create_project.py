"""F-37: `create_project` from the model, and projects found by their aliases.

The call only proposes: `execute_calls` returns a pending action whose summary shows
everything that will be saved, and the project appears after «Подтвердить». A name or
an alias another project already uses is refused at once and checked again on the press,
so one name never makes two projects.
"""

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.prompts import SYSTEM_PROMPT
from app.config import PENDING_TTL_MINUTES, PROJECT_ALIASES_MAX, PROJECT_NAME_MAX
from app.db.models import ActionLog, NotionOutbox, Project, ProjectStatus
from app.services.assistant import CallOutcome, execute_calls
from app.services.clock import FixedClock
from app.services.errors import InvalidInput, PendingExpired, ProjectArchived, ProjectExists
from app.services.pending.service import confirm_pending
from app.services.results import PendingAction, Result, TaskList
from app.services.uow import UnitOfWork
from tests.test_search import stranger_id
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    NOW,
    FakeAI,
    all_tasks,
    call,
    callback_data,
    calls_reply,
    category_id,
    create,
    make_project,
    migrated,
    owner_id,
    project_links,
    session_factory,
)
from tests.test_unknown_project import ProjectHarness, all_projects, pending_count

Factory = async_sessionmaker[AsyncSession]


async def run(factory: Factory, tool: str, **arguments: Any) -> CallOutcome:
    user_id = await owner_id(factory)
    async with UnitOfWork(factory, user_id, clock=FixedClock(NOW)) as uow:
        [outcome] = await execute_calls(uow, [call(tool, **arguments)])
        await uow.commit()
    return outcome


async def propose(factory: Factory, **arguments: Any) -> PendingAction:
    outcome = await run(factory, "create_project", **arguments)
    assert outcome.error is None
    assert isinstance(outcome.result, PendingAction)
    return outcome.result


async def confirm(factory: Factory, pending: PendingAction, *, minutes: int = 0) -> Result:
    clock = FixedClock(NOW + timedelta(minutes=minutes))
    async with UnitOfWork(factory, await owner_id(factory), clock=clock) as uow:
        result = await confirm_pending(uow, pending.id)
        await uow.commit()
    return result


# --- only after the confirmation --------------------------------------------------------------


async def test_project_is_created_only_after_the_confirmation(
    session_factory: Factory,  # noqa: F811
) -> None:
    pending = await propose(
        session_factory,
        name="  SoftClub   Online ",
        aliases=["Софтклаб", " SoftClub "],
        default_category="teaching",
        description="Курсы",
    )

    assert await all_projects(session_factory) == []
    for part in ("SoftClub Online", "Софтклаб, SoftClub", "Teaching", "Курсы"):
        assert part in pending.summary

    result = await confirm(session_factory, pending)

    assert result.ok and "SoftClub Online" in result.message
    [project] = await all_projects(session_factory)
    assert project.name == "SoftClub Online"
    assert project.aliases == ["Софтклаб", "SoftClub"]
    assert project.default_category_id == await category_id(session_factory, "Teaching")
    assert project.description == "Курсы"
    assert project.status == ProjectStatus.ACTIVE
    assert project.user_id == await owner_id(session_factory)
    async with session_factory() as session:
        assert list(await session.scalars(select(ActionLog.action))) == ["create_project"]
        assert list(await session.scalars(select(NotionOutbox.entity_type))) == ["project"]


async def test_name_alone_is_enough(session_factory: Factory) -> None:  # noqa: F811
    await confirm(session_factory, await propose(session_factory, name="Юпитер"))

    [project] = await all_projects(session_factory)
    assert (project.name, project.aliases) == ("Юпитер", [])
    assert project.default_category_id is None
    assert project.description is None


async def test_expired_proposal_creates_nothing(session_factory: Factory) -> None:  # noqa: F811
    pending = await propose(session_factory, name="Юпитер")

    with pytest.raises(PendingExpired):
        await confirm(session_factory, pending, minutes=PENDING_TTL_MINUTES + 1)

    assert await all_projects(session_factory) == []


async def test_repeated_aliases_and_the_name_itself_are_dropped(
    session_factory: Factory,  # noqa: F811
) -> None:
    pending = await propose(session_factory, name="Юпитер", aliases=["юп", "ЮП", "юпитер", "Ю"])
    await confirm(session_factory, pending)

    [project] = await all_projects(session_factory)
    assert project.aliases == ["юп", "Ю"]


# --- one name, one project --------------------------------------------------------------------


@pytest.mark.parametrize(
    "arguments",
    [
        {"name": "softclub online"},
        {"name": "СОФТКЛАБ"},
        {"name": "Новый", "aliases": ["софтклаб"]},
        {"name": "Новый", "aliases": ["SoftClub Online"]},
    ],
)
async def test_taken_name_or_alias_is_refused(
    session_factory: Factory,  # noqa: F811
    arguments: dict[str, Any],
) -> None:
    await make_project(session_factory, "SoftClub Online", aliases=["Софтклаб"])

    outcome = await run(session_factory, "create_project", **arguments)

    assert isinstance(outcome.error, ProjectExists)
    assert await pending_count(session_factory) == 0


async def test_archived_namesake_is_refused(session_factory: Factory) -> None:  # noqa: F811
    project_id = await make_project(session_factory, "Юпитер")
    async with session_factory() as session:
        await session.execute(
            update(Project).where(Project.id == project_id).values(status=ProjectStatus.ARCHIVED)
        )
        await session.commit()

    outcome = await run(session_factory, "create_project", name="юпитер")

    assert isinstance(outcome.error, ProjectArchived)


async def test_projects_of_other_users_do_not_take_the_name(
    session_factory: Factory,  # noqa: F811
) -> None:
    async with session_factory() as session:
        session.add(Project(user_id=await stranger_id(session_factory), name="Юпитер"))
        await session.commit()

    await confirm(session_factory, await propose(session_factory, name="Юпитер"))

    assert len(await all_projects(session_factory)) == 2


async def test_two_proposals_of_one_name_make_one_project(
    session_factory: Factory,  # noqa: F811
) -> None:
    first = await propose(session_factory, name="Юпитер", description="первый")
    second = await propose(session_factory, name="ЮПИТЕР", description="второй")

    await confirm(session_factory, first)
    result = await confirm(session_factory, second)
    await confirm(session_factory, first)

    [project] = await all_projects(session_factory)
    assert (project.name, project.description) == ("Юпитер", "первый")
    assert "уже есть" in result.message


async def test_alias_taken_before_the_press_creates_nothing(
    session_factory: Factory,  # noqa: F811
) -> None:
    pending = await propose(session_factory, name="Юпитер", aliases=["Ю"])
    await make_project(session_factory, "Юнона", aliases=["ю"])

    with pytest.raises(ProjectExists):
        await confirm(session_factory, pending)

    assert [project.name for project in await all_projects(session_factory)] == ["Юнона"]


@pytest.mark.parametrize(
    "arguments",
    [
        {"name": "я" * (PROJECT_NAME_MAX + 1)},
        {"name": "Юп\x00"},
        {"name": "Юпитер", "aliases": ["я" * (PROJECT_NAME_MAX + 1)]},
        {"name": "Юпитер", "aliases": ["ю\x00"]},
        {"name": "Юпитер", "aliases": [f"ю{n}" for n in range(PROJECT_ALIASES_MAX + 1)]},
        {"name": "Юпитер", "description": "ю\x00"},
        {"name": "Юпитер", "description": "я" * 5000},
        {"name": "Юпитер", "default_category": "Космос"},
    ],
)
async def test_bad_arguments_are_invalid_input(
    session_factory: Factory,  # noqa: F811
    arguments: dict[str, Any],
) -> None:
    outcome = await run(session_factory, "create_project", **arguments)

    assert isinstance(outcome.error, InvalidInput)
    assert await pending_count(session_factory) == 0


# --- the project in use -----------------------------------------------------------------------


async def test_alias_and_default_category_work_for_new_tasks(
    session_factory: Factory,  # noqa: F811
) -> None:
    pending = await propose(
        session_factory, name="SoftClub Online", aliases=["Софтклаб"], default_category="Teaching"
    )
    await confirm(session_factory, pending)
    [project] = await all_projects(session_factory)

    created = await run(session_factory, "create_task", title="Урок", projects=["СОФТКЛАБ"])
    found = await run(session_factory, "search_tasks", projects=["софтклаб"])

    assert created.unknown_projects == ()
    [task] = await all_tasks(session_factory)
    assert await project_links(session_factory, task.id) == [project.id]
    assert task.category_id == await category_id(session_factory, "Teaching")
    assert isinstance(found.result, TaskList)
    assert [item.id for item in found.result.tasks] == [task.id]


async def test_named_category_wins_over_the_project_one(
    session_factory: Factory,  # noqa: F811
) -> None:
    await make_project(session_factory, "SoftClub Online", category="Teaching")

    await run(
        session_factory,
        "create_task",
        title="Ужин",
        projects=["SoftClub Online"],
        category="Family",
    )

    [task] = await all_tasks(session_factory)
    assert task.category_id == await category_id(session_factory, "Family")


# --- the bot ----------------------------------------------------------------------------------


async def test_bot_asks_and_creates_on_the_press(session_factory: Factory) -> None:  # noqa: F811
    reply = calls_reply(call("create_project", name="R&D", aliases=["<рнд>"]))
    harness = ProjectHarness(session_factory, FakeAI(reply))

    await harness.say("создай проект R&D")

    [message] = harness.sent()
    assert "«R&amp;D»" in message.text and "&lt;рнд&gt;" in message.text
    [yes, no] = callback_data(message)
    assert yes.startswith("confirm:") and no.startswith("reject:")
    assert await all_projects(session_factory) == []

    await harness.press(yes)

    assert [project.name for project in await all_projects(session_factory)] == ["R&D"]
    assert "R&D" in harness.answers()[-1]


async def test_bot_rejected_proposal_creates_nothing(
    session_factory: Factory,  # noqa: F811
) -> None:
    harness = ProjectHarness(
        session_factory, FakeAI(calls_reply(call("create_project", name="Юпитер")))
    )
    await harness.say("создай проект Юпитер")

    await harness.press(callback_data(harness.sent()[0])[1])

    assert await all_projects(session_factory) == []
    assert await pending_count(session_factory) == 0


async def test_bot_says_the_project_exists(session_factory: Factory) -> None:  # noqa: F811
    await make_project(session_factory, "Юпитер")
    harness = ProjectHarness(
        session_factory, FakeAI(calls_reply(call("create_project", name="Юпитер")))
    )

    await harness.say("создай проект Юпитер")

    [message] = harness.sent()
    assert "создать проект: " in message.text
    assert "уже есть" in message.text


async def test_project_and_its_task_in_one_message_make_one_project(
    session_factory: Factory,  # noqa: F811
) -> None:
    reply = calls_reply(call("create_project", name="Юпитер"), create("Лого", projects=["Юпитер"]))
    harness = ProjectHarness(session_factory, FakeAI(reply))
    await harness.say("создай проект Юпитер и задачу сделать лого для него")
    [yes] = [d for m in harness.sent() for d in callback_data(m) if d.startswith("confirm:")]

    await harness.press(yes)
    await harness.press(harness.button("proj:new:"))

    [project] = await all_projects(session_factory)
    [task] = await all_tasks(session_factory)
    assert await project_links(session_factory, task.id) == [project.id]


def test_prompt_tells_when_to_create_a_project() -> None:
    assert "create_project" in SYSTEM_PROMPT
