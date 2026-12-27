"""F-51, the owner's decision of 2026-12-26: a page the owner makes in «Проекты» in Notion
becomes a project (ADR-031), and links of tasks to it begin to work.

One page is one project, and a page the bot made is never a second one.
"""

# ruff: noqa: RUF001 - Russian property names and select values.

import logging
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import PROJECT_NAME_MAX
from app.db.models import PendingAction, Project, ProjectStatus
from app.services.projects.service import match_projects, update_project
from tests.test_notion_new_pages import (  # noqa: F401 - pytest fixtures
    authored,
    new_page,
    notion,
    tasks,
)
from tests.test_notion_poll import (  # noqa: F401 - pytest fixtures
    Polled,
    choice,
    factory,
    links,
    migrated,
    rich,
    title,
    world,
)


def new_project(world: Polled, name: str = "Сатурн", **values: Any) -> str:  # noqa: F811
    properties = {
        "Название": title(name),
        "Псевдонимы": rich(""),
        "Категория": choice(None),
        "Статус": choice(None),
        "Описание": rich(""),
        "Задачи": links(),
        **values,
    }
    return world.edits.add_page("Проекты", properties)


async def projects(world: Polled) -> list[Project]:  # noqa: F811
    async with world.factory() as session:
        return list(await session.scalars(select(Project).order_by(Project.id)))


async def change_project(world: Polled, project_id: int, **values: Any) -> None:  # noqa: F811
    async with world.uow() as uow:
        await update_project(uow, project_id, values)
        await uow.commit()


# --- a page becomes a project --------------------------------------------------------------------


async def test_a_page_with_a_name_alone_is_a_project(notion: Polled) -> None:  # noqa: F811
    page = new_project(notion, "  Сатурн   пять ")
    made_at = notion.clock.now().replace(second=0, microsecond=0)

    assert await notion.poll() == 1

    [project] = await projects(notion)
    assert (project.name, project.notion_page_id) == ("Сатурн пять", page)
    assert (project.status, project.aliases) == (ProjectStatus.ACTIVE, [])
    assert (project.default_category_id, project.description) == (None, None)
    assert (project.user_id, project.created_at) == (notion.user_id, made_at)
    [log] = await notion.logs()
    assert (log.action, log.origin, log.before) == ("create_project", "notion", None)
    # What is empty in Notion stays so: the owner may be filling it in right now.
    assert await notion.rows() == []
    await notion.later()
    assert notion.fake.writes() == []
    # The bot knows it by name now.
    async with notion.uow() as uow:
        found, _ = await match_projects(uow, ["сатурн пять"])
        assert [each.id for each in found] == [project.id]


async def test_every_field_of_the_page_is_taken(notion: Polled) -> None:  # noqa: F811
    new_project(
        notion,
        Псевдонимы=rich("сат, кольца"),
        Категория=choice("Family"),
        Статус=choice("В архиве"),
        Описание=rich("про планету"),
    )

    await notion.poll()

    [project] = await projects(notion)
    assert (project.aliases, project.status) == (["сат", "кольца"], ProjectStatus.ARCHIVED)
    assert project.default_category_id == await notion.category("Family")
    assert project.description == "про планету"
    assert await notion.rows() == []


async def test_later_changes_go_both_ways(notion: Polled) -> None:  # noqa: F811
    page = new_project(notion)
    await notion.poll()
    [project] = await projects(notion)

    notion.edits.edit(page, Описание=rich("из Notion"))
    await notion.poll()
    await change_project(notion, project.id, name="Титан")
    await notion.later(5)

    [project] = await projects(notion)
    assert (project.name, project.description) == ("Титан", "из Notion")
    assert [(method, set(sent)) for method, sent in notion.fake.writes()] == [
        ("PATCH", {"Название"})
    ]


async def test_a_page_without_a_name_waits_for_it(notion: Polled) -> None:  # noqa: F811
    page = new_project(notion, "  ")
    for _ in range(3):
        assert await notion.poll() == 0
    assert await projects(notion) == []

    notion.edits.edit(page, Название=title("Сатурн"))
    assert await notion.poll() == 1
    assert [project.name for project in await projects(notion)] == ["Сатурн"]


# --- links of tasks ------------------------------------------------------------------------------


async def test_a_task_linked_before_the_project_was_known(notion: Polled) -> None:  # noqa: F811
    """The page of the task is not edited any more when the project appears."""
    page = new_project(notion, "")
    new_page(notion, "Из Notion", Проекты=links(page))
    [own] = [await notion.add("Из бота")]
    await notion.later(1)
    await notion.poll()
    await notion.edit(own, Проекты=links(page))
    await notion.poll()
    assert [await notion.projects_of(task.id) for task in await tasks(notion)] == [[], []]
    await notion.poll(3600)

    notion.edits.edit(page, Название=title("Сатурн"))
    await notion.poll()
    await notion.poll()

    [project] = await projects(notion)
    assert [await notion.projects_of(task.id) for task in await tasks(notion)] == [
        [project.id],
        [project.id],
    ]


async def test_the_links_survive_a_failure_after_the_project(notion: Polled) -> None:  # noqa: F811
    page = new_project(notion, "")
    task_id = await notion.add("Из бота")
    await notion.later(1)
    await notion.edit(task_id, Проекты=links(page))
    await notion.poll()
    await notion.poll(3600)
    notion.edits.edit(page, Название=title("Сатурн"))
    source = notion.fake.source("Задачи")["id"]
    notion.fake.fail("POST", f"/v1/data_sources/{source}/query", status=500, times=9)
    await notion.poll()
    [project] = await projects(notion)
    assert await notion.projects_of(task_id) == []

    notion.fake.failures.clear()
    notion.sync = notion.worker()
    await notion.poll(3600)

    assert await notion.projects_of(task_id) == [project.id]
    notion.edits.asked_since.clear()
    await notion.poll()
    assert None not in notion.edits.asked_since  # everything is read again once


# --- the usual checks ----------------------------------------------------------------------------


@pytest.mark.parametrize("status", [ProjectStatus.ACTIVE, ProjectStatus.ARCHIVED])
async def test_a_name_that_is_taken_makes_no_project(
    notion: Polled,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
    status: ProjectStatus,
) -> None:
    project_id = await notion.add_project("Сатурн")
    await change_project(notion, project_id, status=status)
    await notion.later(1)
    new_project(notion, "сАтурн")
    mark = await notion.watermark()

    with caplog.at_level(logging.DEBUG):
        for _ in range(3):
            await notion.poll()

    assert [project.id for project in await projects(notion)] == [project_id]
    assert "Название" in caplog.text and "сАтурн" not in caplog.text
    assert await notion.watermark() != mark


async def test_an_alias_of_another_project_is_no_name(notion: Polled) -> None:  # noqa: F811
    project_id = await notion.add_project("Юпитер")
    await change_project(notion, project_id, aliases=["Сатурн"])
    await notion.later(1)
    new_project(notion)

    await notion.poll()

    assert [project.id for project in await projects(notion)] == [project_id]


async def test_a_name_too_long_makes_no_project(notion: Polled) -> None:  # noqa: F811
    page = new_project(notion, "ы" * (PROJECT_NAME_MAX + 1))
    await notion.poll()
    assert await projects(notion) == []

    notion.edits.edit(page, Название=title("ы" * PROJECT_NAME_MAX))
    await notion.poll()
    assert len(await projects(notion)) == 1


async def test_two_pages_with_one_name_are_one_project(notion: Polled) -> None:  # noqa: F811
    pages = [new_project(notion), new_project(notion)]

    for _ in range(3):
        await notion.poll()

    assert [project.notion_page_id for project in await projects(notion)] == pages[:1]


async def test_a_name_given_up_in_the_same_poll_is_free(notion: Polled) -> None:  # noqa: F811
    first = new_project(notion, "Марс")
    new = new_project(notion, "")
    old = new_project(notion, "Сатурн")
    await notion.poll()
    assert len(await projects(notion)) == 2
    notion.edits.edit(new, Название=title("Сатурн"))
    notion.edits.edit(old, Название=title("Титан"))

    await notion.poll()

    found = {project.notion_page_id: project.name for project in await projects(notion)}
    assert found == {first: "Марс", old: "Титан", new: "Сатурн"}


async def test_a_value_that_cannot_be_taken_does_not_stop_the_project(
    notion: Polled,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    other = await notion.add_project("Юпитер")
    await notion.later(1)
    new_project(
        notion,
        Псевдонимы=rich("Юпитер"),
        Категория=choice("Дом"),
        Описание=rich("про планету"),
    )

    with caplog.at_level(logging.DEBUG):
        await notion.poll()

    [_, project] = await projects(notion)
    assert project.id != other
    assert (project.aliases, project.default_category_id) == ([], None)
    assert project.description == "про планету"
    assert "Псевдонимы" in caplog.text and "Категория" in caplog.text
    assert "планет" not in caplog.text


# --- one page, one project -----------------------------------------------------------------------


async def test_repeated_polls_and_restarts_make_no_second_project(
    notion: Polled,  # noqa: F811
) -> None:
    new_project(notion)
    for _ in range(4):
        await notion.poll(20)
        notion.sync = notion.worker()
    await notion.poll(3600)

    assert len(await projects(notion)) == 1
    assert len(await notion.logs()) == 1


async def test_a_failure_in_the_middle_makes_no_second_project(
    notion: Polled,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    new_project(notion)
    usual = AsyncSession.commit
    broken = []

    async def commit(self: AsyncSession) -> None:
        if not broken and await self.scalar(select(Project.id)):
            broken.append(True)
            raise OSError("the database is gone")
        await usual(self)

    monkeypatch.setattr(AsyncSession, "commit", commit)
    await notion.poll()
    assert broken and await projects(notion) == []

    notion.sync = notion.worker()
    await notion.poll(3600)
    await notion.poll()
    assert len(await projects(notion)) == 1


async def test_a_page_whose_answer_was_lost_is_no_second_project(
    notion: Polled,  # noqa: F811
) -> None:
    project_id = await notion.add_project("Юпитер")
    notion.fake.fail("POST", "/v1/pages", error=httpx.ReadTimeout, after=True)
    await notion.sync.run_once()
    assert len(notion.fake.of("Проекты")) == 1
    assert (await notion.project(project_id)).notion_page_id is None

    for _ in range(3):
        await notion.poll(5)
    assert [project.id for project in await projects(notion)] == [project_id]
    await notion.later()
    for _ in range(3):
        await notion.poll()

    [project] = await projects(notion)
    assert project.notion_page_id == notion.fake.of("Проекты")[0]["id"]


async def test_a_lost_page_renamed_in_notion_is_no_second_project(
    authored: Polled,  # noqa: F811
) -> None:
    project_id = await authored.add_project("Юпитер")
    authored.fake.fail("POST", "/v1/pages", error=httpx.ReadTimeout, after=True)
    await authored.sync.run_once()
    [page] = authored.fake.of("Проекты")
    authored.edits.edit(page["id"], Название=title("Переименовано в Notion"))

    for _ in range(3):
        await authored.poll()
        await authored.later()

    assert [project.id for project in await projects(authored)] == [project_id]


async def test_a_page_in_the_trash_is_no_project(authored: Polled) -> None:  # noqa: F811
    page = new_project(authored)
    authored.edits.made_pages[page]["trashed"] = True

    assert await authored.poll() == 0

    assert await projects(authored) == []


async def test_databases_replaced_while_the_page_is_read(authored: Polled) -> None:  # noqa: F811
    page = new_project(authored)
    replaced = []

    async def handle(request: httpx.Request) -> httpx.Response:
        answer = authored.edits._handle(request)
        if not replaced and request.url.path.endswith(page):
            replaced.append(True)
            async with authored.uow() as uow:
                (await uow.settings.row()).notion_projects_db_id = "another"
                await uow.commit()
        return answer

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        authored.client._http = http
        authored.sync = authored.worker()
        await authored.poll()

    assert replaced
    assert await projects(authored) == []


# --- pages passed over before --------------------------------------------------------------------


async def test_pages_passed_over_before_are_read_again_once(notion: Polled) -> None:  # noqa: F811
    page = new_project(notion)
    task_id = await notion.add("Из бота")
    await notion.later(1)
    await notion.edit(task_id, Проекты=links(page))
    notion.clock.at += timedelta(days=5)
    async with notion.factory() as session:
        # The version before has read all pages and noted that.
        session.add(
            PendingAction(
                user_id=notion.user_id,
                tool_name="notion_read_all",
                arguments={},
                expires_at=notion.clock.now(),
                resolved_at=notion.clock.now(),
            )
        )
        await session.execute(
            text("UPDATE user_settings SET notion_last_sync_at = :at"), {"at": notion.clock.now()}
        )
        await session.commit()

    await notion.poll()

    [project] = await projects(notion)
    assert await notion.projects_of(task_id) == [project.id]
    notion.edits.asked_since.clear()
    for _ in range(2):
        notion.sync = notion.worker()
        assert await notion.poll() == 0
    assert None not in notion.edits.asked_since
