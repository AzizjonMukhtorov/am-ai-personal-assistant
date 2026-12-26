"""Review of F-53: a field made anew is empty on every page, and that erases nothing.

Whatever comes in between — a deletion and a return, a change made in the bot, a restart, a
queue that is faster than the poll, new databases — the bot's value stays until the bot has
written it to the new field or the owner has filled the field himself.
"""

from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import httpx
import pytest

from app.db.models import TaskPriority
from app.notion.connect import NotionSetup
from app.services.notion.service import offer_recreation, recreate_notion
from app.services.projects.service import update_project
from app.services.undo.service import undo
from tests.fake_notion import PAGE_ID
from tests.test_notion_poll import choice, day, links, rich
from tests.test_notion_queue import DUE, factory, migrated
from tests.test_notion_schema import PROJECTS, TASKS, SchemaNotion, Watched
from tests.test_notion_schema import world as schema_world

__all__ = ["factory", "migrated", "schema_world"]  # fixtures of other tests

LATER = DUE + timedelta(days=2)
NEW = {
    "Дедлайн": "date",
    "Описание": "rich_text",
    "Проекты": "relation",
    "Псевдонимы": "rich_text",
    "Категория": "select",
}


@pytest.fixture
async def world(schema_world: Watched) -> AsyncIterator[Watched]:
    yield schema_world


def drop(world: Watched, *names: str, base: str = TASKS) -> None:
    for name in names:
        world.notion.drop(base, name)


def make(world: Watched, *names: str, base: str = TASKS) -> None:
    for name in names:
        config = {}
        if name == "Проекты":
            config = {"data_source_id": world.notion.source(PROJECTS)["id"]}
        world.notion.create(base, name, NEW[name], **config)


async def full_task(world: Watched, **fields: Any) -> int:
    """A task with a date and a description, in Notion long ago."""
    task_id = await world.add(due_at=DUE, due_has_time=True, description="важное", **fields)
    await world.turn()
    await world.turn(600)
    world.clock.at += timedelta(seconds=600)
    return task_id


async def turns(world: Watched, count: int = 4) -> None:
    for _ in range(count):
        await world.turn()


async def bring_back(world: Watched, task_id: int, how: str) -> None:
    if how == "notion":
        world.notion.restore(await world.page_id(task_id))
        return
    [*_, log] = [log for log in await world.logs("telegram") if log.entity_id == task_id]
    async with world.uow() as uow:
        await undo(uow, log.id)
        await uow.commit()


async def assert_whole(world: Watched, task_id: int, due: Any = DUE) -> None:
    """Nothing is lost in the bot, and Notion shows it again."""
    task = await world.task(task_id)
    assert task.archived_at is None
    assert (task.due_at, task.due_has_time, task.description) == (due, True, "важное")
    page = await world.page(task_id)
    assert page["Дедлайн"]["date"]["start"].startswith(f"{due:%Y-%m-%d}")
    assert page["Описание"]["rich_text"][0]["text"]["content"] == "важное"
    assert await world.rows() == []


# --- a deleted task ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("deleted", "back"), [("bot", "bot"), ("bot", "notion"), ("notion", "notion")]
)
@pytest.mark.parametrize("restarted", [False, True])
async def test_a_deleted_task_returns_whole(
    world: Watched, deleted: str, back: str, restarted: bool
) -> None:
    task_id = await full_task(world)
    if deleted == "bot":
        await world.remove(task_id)
    else:
        world.notion.trash(await world.page_id(task_id))
    await turns(world, 2)
    assert (await world.task(task_id)).archived_at is not None
    drop(world, "Дедлайн", "Описание")
    await world.turn()
    make(world, "Дедлайн", "Описание")
    await turns(world, 2)
    world.clock.at += timedelta(seconds=600)
    if restarted:
        world.sync = world.worker()

    await bring_back(world, task_id, back)
    await turns(world)

    await assert_whole(world, task_id)


@pytest.mark.parametrize("back", ["bot", "notion"])
async def test_a_task_returned_before_the_new_field_is_noticed(world: Watched, back: str) -> None:
    task_id = await full_task(world)
    await world.remove(task_id)
    await turns(world, 2)
    world.clock.at += timedelta(seconds=600)

    drop(world, "Дедлайн", "Описание")
    make(world, "Дедлайн", "Описание")
    await bring_back(world, task_id, back)
    await turns(world)

    await assert_whole(world, task_id)


@pytest.mark.parametrize("deleted", ["bot", "notion"])
async def test_deleted_before_the_new_field_was_written(world: Watched, deleted: str) -> None:
    task_id = await full_task(world)
    drop(world, "Дедлайн", "Описание")
    make(world, "Дедлайн", "Описание")
    await world.sync.poll()  # noticed, and nothing is written yet
    if deleted == "bot":
        await world.remove(task_id)
    else:
        world.notion.trash(await world.page_id(task_id))
        await world.sync.poll()
    await turns(world)
    assert (await world.task(task_id)).archived_at is not None
    world.clock.at += timedelta(seconds=600)

    await bring_back(world, task_id, "notion")
    await turns(world)

    await assert_whole(world, task_id)


async def test_a_deleted_task_waits_without_requests(world: Watched) -> None:
    task_id = await full_task(world)
    await world.remove(task_id)
    await turns(world, 2)
    drop(world, "Дедлайн")
    make(world, "Дедлайн")
    await world.turn()
    world.notion.requests.clear()

    for _ in range(30):
        await world.turn(3600)

    page = await world.page_id(task_id)
    assert not [r for r in world.notion.requests if r.url.path.endswith(page)]
    assert world.texts == []


async def test_what_the_owner_wrote_on_the_returned_page_counts(world: Watched) -> None:
    task_id = await full_task(world)
    await world.remove(task_id)
    await turns(world, 2)
    drop(world, "Дедлайн", "Описание")
    make(world, "Дедлайн", "Описание")
    await world.turn()
    world.clock.at += timedelta(seconds=600)

    await bring_back(world, task_id, "notion")
    await world.edit(task_id, Описание=rich("вписано в Notion"))
    await turns(world)

    task = await world.task(task_id)
    assert (task.due_at, task.description) == (DUE, "вписано в Notion")
    assert (await world.page(task_id))["Дедлайн"]["date"] is not None


# --- a change made in the bot --------------------------------------------------------------------


@pytest.mark.parametrize("when", ["paused", "before", "noticed"])
@pytest.mark.parametrize("restarted", [False, True])
async def test_a_change_of_the_bot_is_not_erased(
    world: Watched, when: str, restarted: bool
) -> None:
    task_id = await full_task(world)
    if when == "before":
        world.notion.fail("PATCH", "/v1/pages", status=500, times=20)
        await world.change(task_id, due_at=LATER)
        await world.later(1)
    drop(world, "Дедлайн")
    await world.turn()
    if when == "paused":
        await world.change(task_id, due_at=LATER)
    make(world, "Дедлайн")
    if when == "noticed":
        await world.sync.poll()
        await world.change(task_id, due_at=LATER)
    world.notion.failures.clear()
    if restarted:
        world.sync = world.worker()
    world.clock.at += timedelta(seconds=300)
    await world.edit(task_id, Приоритет=choice("Высокий"))

    for _ in range(4):
        await world.turn(600)

    await assert_whole(world, task_id, LATER)
    assert (await world.task(task_id)).priority == TaskPriority.HIGH


@pytest.mark.parametrize("owner_later", [True, False])
async def test_a_filled_new_field_follows_the_later_change(
    world: Watched, owner_later: bool
) -> None:
    task_id = await full_task(world)
    drop(world, "Дедлайн")
    await world.turn()
    picked = day("2026-04-01T10:00:00+05:00")
    if owner_later:
        await world.change(task_id, due_at=LATER)
        world.clock.at += timedelta(seconds=300)
    make(world, "Дедлайн")
    await world.edit(task_id, Дедлайн=picked)
    if not owner_later:
        world.clock.at += timedelta(seconds=300)
        await world.change(task_id, due_at=LATER)

    await turns(world)

    due = (await world.task(task_id)).due_at
    assert due is not None and (due == LATER) is not owner_later
    shown = (await world.page(task_id))["Дедлайн"]["date"]["start"]
    assert shown.startswith("2026-04-01" if owner_later else "2026-03-08")


async def test_blanks_typed_in_a_new_field_erase_nothing(world: Watched) -> None:
    task_id = await full_task(world)
    drop(world, "Описание")
    await world.turn()
    make(world, "Описание")
    await world.edit(task_id, Описание=rich("  "))

    await turns(world)

    await assert_whole(world, task_id)


# --- noticed by nobody yet -----------------------------------------------------------------------


async def test_the_queue_that_reads_a_page_before_the_poll(world: Watched) -> None:
    """A change that waited makes the queue read the page, and its field is new by now."""
    task_id = await full_task(world)
    await world.change(task_id, title="Купить молоко")
    drop(world, "Дедлайн", "Описание")
    make(world, "Дедлайн", "Описание")
    world.clock.at += timedelta(seconds=100)
    await world.edit(task_id, Приоритет=choice("Высокий"))

    await world.later(20)

    task = await world.task(task_id)
    assert (task.due_at, task.description) == (DUE, "важное")
    await turns(world)
    await assert_whole(world, task_id)
    assert (await world.task(task_id)).priority == TaskPriority.HIGH


@pytest.mark.parametrize("moment", ["query", "page"])
async def test_a_field_made_anew_in_the_middle_of_a_poll(world: Watched, moment: str) -> None:
    """The fields were looked at, and then they were changed."""
    task_id = await full_task(world)
    page = await world.page_id(task_id)
    await world.edit(task_id, Приоритет=choice("Высокий"))
    done: list[bool] = []

    def watch(request: httpx.Request) -> None:
        path = request.url.path
        here = path.endswith("/query") if moment == "query" else path.endswith(f"/pages/{page}")
        if here and not done:
            done.append(True)
            drop(world, "Дедлайн", "Описание")
            make(world, "Дедлайн", "Описание")

    world.notion.watch = watch

    await world.turn()

    assert done
    task = await world.task(task_id)
    assert (task.due_at, task.description) == (DUE, "важное")
    await turns(world)
    await assert_whole(world, task_id)
    assert (await world.task(task_id)).priority == TaskPriority.HIGH


async def test_a_field_never_seen_right_and_a_base_away_for_a_moment(world: Watched) -> None:
    """The first check of this version already finds the field missing."""
    task_id = await full_task(world)
    async with world.uow() as uow:
        for row in await uow.pending.of_tool("notion_schema"):
            await uow.pending.delete(row)
        await uow.commit()
    drop(world, "Дедлайн")
    await world.turn()
    source = world.notion.source(TASKS)["id"]
    world.notion.fail("GET", f"/v1/data_sources/{source}", status=404)
    await world.sync.poll()
    make(world, "Дедлайн")
    await world.edit(task_id, Приоритет=choice("Высокий"))

    await turns(world)

    await assert_whole(world, task_id)


# --- other values and other records --------------------------------------------------------------


async def test_a_new_relation_keeps_the_projects(world: Watched) -> None:
    project_id = await world.add_project()
    task_id = await full_task(world, project_ids=[project_id])
    drop(world, "Проекты")
    await world.turn()
    make(world, "Проекты")
    # A page the bot does not know as a project says nothing of the ones it does.
    stray = world.notion.add_page(TASKS, dict(await world.page(task_id)))
    world.notion.trash(stray)
    await world.edit(task_id, Проекты=links(stray))

    await turns(world)

    assert await world.projects_of(task_id) == [project_id]
    shown = {link["id"] for link in (await world.page(task_id))["Проекты"]["relation"]}
    assert (await world.project(project_id)).notion_page_id in shown


async def test_the_fields_of_a_project(world: Watched) -> None:
    project_id = await world.add_project()
    family = await world.category("Family")
    async with world.uow() as uow:
        values = {"aliases": ["юп"], "description": "Большой", "default_category_id": family}
        await update_project(uow, project_id, values)
        await uow.commit()
    await world.turn()
    await world.turn(600)
    names = ("Псевдонимы", "Описание", "Категория")
    drop(world, *names, base=PROJECTS)
    await world.turn()
    async with world.uow() as uow:
        await update_project(uow, project_id, {"aliases": ["юп", "юпик"]})
        await uow.commit()
    make(world, *names, base=PROJECTS)
    page = (await world.project(project_id)).notion_page_id
    assert page is not None
    world.clock.at += timedelta(seconds=300)
    world.notion.edit(page, Статус=choice("Активен"))

    await turns(world)

    project = await world.project(project_id)
    assert project.aliases == ["юп", "юпик"]
    assert (project.description, project.default_category_id) == ("Большой", family)
    shown = world.notion.made_pages[page]["properties"]
    assert shown["Описание"]["rich_text"] and shown["Категория"]["select"]


async def test_new_databases_while_a_field_is_wrong(world: Watched) -> None:
    kept, deleted = await full_task(world), await full_task(world)
    await world.remove(deleted)
    await turns(world, 2)
    drop(world, "Дедлайн", "Описание")
    make(world, "Дедлайн", "Описание")
    await world.sync.poll()
    drop(world, "Дедлайн")
    await world.sync.poll()
    for base in (TASKS, PROJECTS):
        database = world.notion.database(base)
        del world.notion.databases[database["id"]]
        world.notion.pages[PAGE_ID].remove(database["id"])
    async with world.uow() as uow:
        pending = await offer_recreation(uow)
        await uow.commit()
    async with world.uow() as uow:
        outcome = await recreate_notion(uow, NotionSetup(world.client, PAGE_ID), pending)
        assert outcome.problem is None
        await uow.commit()
    await turns(world)

    await bring_back(world, deleted, "bot")
    await turns(world)

    for task_id in (kept, deleted):
        await assert_whole(world, task_id)


# --- a page that cannot be written ---------------------------------------------------------------


@pytest.mark.parametrize("away", ["trash", "gone"])
async def test_a_page_that_is_away_is_no_refusal(world: Watched, away: str) -> None:
    """The bot has nothing to write there, and the owner changed nothing in the bot."""
    project_id = await world.add_project()
    await world.turn()
    await world.turn(600)
    page = (await world.project(project_id)).notion_page_id
    assert page is not None
    notion: SchemaNotion = world.notion
    kept = dict(notion.made_pages[page])
    notion.trash(page) if away == "trash" else notion.destroy(page)
    drop(world, "Описание", base=PROJECTS)
    make(world, "Описание", base=PROJECTS)

    for _ in range(30):
        await world.turn(3600)

    assert world.texts == []

    notion.made_pages[page] = {**kept, "trashed": False}
    async with world.uow() as uow:
        await update_project(uow, project_id, {"description": "Большой"})
        await uow.commit()
    await world.turn(3700)
    await world.turn()
    assert notion.made_pages[page]["properties"]["Описание"]["rich_text"]
    assert await world.rows() == []


async def test_pages_the_owner_kept_in_the_trash_are_no_refusal(world: Watched) -> None:
    ids = [await full_task(world) for _ in range(6)]
    for task_id in ids:
        world.notion.trash(await world.page_id(task_id))
    drop(world, "Дедлайн")
    make(world, "Дедлайн")

    for _ in range(30):
        await world.turn(3600)
    assert world.texts == []
    for task_id in ids:
        world.notion.restore(await world.page_id(task_id))
    await world.turn(3700)
    await turns(world)

    for task_id in ids:
        await assert_whole(world, task_id)
