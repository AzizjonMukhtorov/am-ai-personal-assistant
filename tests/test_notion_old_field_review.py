"""Review of F-54: fields of Notion that hold values the owner did not write there now.

A field put back in place of the one made instead of it shows what the bot had long ago, and
a change sent while two fields go by each other's names lands in the wrong one. The bot's
values stay in both cases, and Notion is brought up to date.
"""

from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest

from app.db.models import TaskPriority, TaskStatus
from app.services.projects.service import update_project
from tests.test_notion_new_field_review import bring_back
from tests.test_notion_poll import choice, day, rich
from tests.test_notion_queue import DUE, factory, migrated, title_of
from tests.test_notion_schema import PROJECTS, TASKS, Watched
from tests.test_notion_schema import world as schema_world
from tests.test_notion_schema_review import swap, turns

__all__ = ["factory", "migrated", "schema_world"]  # fixtures of other tests

LATER = DUE + timedelta(days=2)
OLD = "Старое"
# What is changed in the bot -> the field, its type and the change.
CHANGES: dict[str, tuple[str, str, dict[str, Any]]] = {
    "due": ("Дедлайн", "date", {"due_at": LATER}),
    "cleared": ("Дедлайн", "date", {"due_at": None}),
    "status": ("Статус", "select", {"status": TaskStatus.DONE}),
    "description": ("Описание", "rich_text", {"description": "новое"}),
    "priority": ("Приоритет", "select", {"priority": TaskPriority.LOW}),
}


@pytest.fixture
async def world(schema_world: Watched) -> AsyncIterator[Watched]:
    yield schema_world


async def known_task(world: Watched, title: str = "Купить хлеб") -> int:
    """A task whose page the bot has long known."""
    task_id = await world.add(title, due_at=DUE, due_has_time=True, description="важное")
    await world.turn()
    await world.turn(600)
    world.clock.at += timedelta(seconds=600)
    return task_id


async def replace(world: Watched, name: str, kind: str, base: str = TASKS) -> None:
    """The field is renamed and a new one is made under its name, which the bot fills."""
    world.notion.rename(base, name, OLD)
    await world.turn()
    world.notion.create(base, name, kind)
    await turns(world)
    assert await world.rows() == []


def put_back(world: Watched, name: str, base: str = TASKS) -> None:
    world.notion.drop(base, name)
    world.notion.rename(base, OLD, name)


async def state(world: Watched, task_id: int) -> tuple[Any, ...]:
    task = await world.task(task_id)
    return (
        task.due_at,
        task.due_has_time,
        task.status,
        task.completed_at,
        task.description,
        task.priority,
        task.archived_at,
    )


# --- the field that was there before is back ----------------------------------------------------


@pytest.mark.parametrize("what", CHANGES)
@pytest.mark.parametrize("restarted", [False, True])
async def test_old_values_of_a_field_put_back_change_nothing(
    world: Watched, what: str, restarted: bool
) -> None:
    name, kind, change = CHANGES[what]
    task_id = await known_task(world)
    await replace(world, name, kind)
    await world.change(task_id, **change)
    await turns(world)
    before, shown = await state(world, task_id), (await world.page(task_id))[name]
    world.clock.at += timedelta(days=7)

    put_back(world, name)
    if restarted:
        world.sync = world.worker()
    await world.sync.poll()  # noticed, and nothing is written yet
    if restarted:
        world.sync = world.worker()
    # The page is edited, though not this field.
    await world.edit(task_id, Категория=choice("Family"))
    await turns(world)

    assert await state(world, task_id) == before
    assert (await world.page(task_id))[name] == shown
    assert (await world.task(task_id)).category_id == await world.category("Family")
    assert await world.rows() == []


async def test_tasks_done_meanwhile_stay_done(world: Watched) -> None:
    ids = [await world.add(f"Дело {number}") for number in range(10)]
    await turns(world)
    await replace(world, "Статус", "select")
    for task_id in ids:
        await world.done(task_id)
    await turns(world)

    put_back(world, "Статус")
    await turns(world)

    assert {(await world.task(task_id)).status for task_id in ids} == {TaskStatus.DONE}
    for task_id in ids:
        assert (await world.page(task_id))["Статус"] == choice("Выполнено")


async def test_fields_that_take_turns(world: Watched) -> None:
    """Each time the field in place holds the values of the time it was there last."""
    task_id = await known_task(world)
    await replace(world, "Дедлайн", "date")
    for number in range(1, 5):
        due = DUE + timedelta(days=number)
        await world.change(task_id, due_at=due)
        await turns(world)
        world.notion.rename(TASKS, "Дедлайн", "между")
        world.notion.rename(TASKS, OLD, "Дедлайн")
        world.notion.rename(TASKS, "между", OLD)
        await turns(world)

        assert (await world.task(task_id)).due_at == due
        shown = (await world.page(task_id))["Дедлайн"]["date"]["start"]
        assert shown.startswith(f"{due:%Y-%m-%d}")


async def test_put_back_before_the_new_field_was_filled(world: Watched) -> None:
    task_id = await known_task(world)
    await world.change(task_id, due_at=LATER)
    await turns(world)
    # Its old value: as if the change had only reached another field.
    world.notion.rename(TASKS, "Дедлайн", OLD)
    await world.turn()
    world.notion.create(TASKS, "Дедлайн", "date")
    await world.sync.poll()
    await world.change(task_id, due_at=None)
    put_back(world, "Дедлайн")
    await turns(world)

    assert (await world.task(task_id)).due_at is None
    assert (await world.page(task_id))["Дедлайн"] == day(None)


@pytest.mark.parametrize("bot_changed", [False, True])
@pytest.mark.parametrize("restarted", [False, True])
async def test_what_the_owner_writes_after_putting_it_back_counts(
    world: Watched, bot_changed: bool, restarted: bool
) -> None:
    task_id = await known_task(world)
    await replace(world, "Дедлайн", "date")
    if bot_changed:
        await world.change(task_id, due_at=LATER)
        await turns(world)
    world.clock.at += timedelta(days=1)
    await world.turn()

    world.clock.at += timedelta(seconds=100)
    put_back(world, "Дедлайн")
    await world.edit(task_id, Дедлайн=day("2026-04-01T10:00:00+05:00"))
    if restarted:
        world.sync = world.worker()
    await turns(world)

    due = (await world.task(task_id)).due_at
    assert due is not None and f"{due:%Y-%m-%d %H:%M}" == "2026-04-01 05:00"
    assert (await world.page(task_id))["Дедлайн"] == day("2026-04-01T10:00:00+05:00")
    assert await world.rows() == []


async def test_a_later_change_of_the_bot_beats_the_one_after_putting_back(world: Watched) -> None:
    task_id = await known_task(world)
    await replace(world, "Дедлайн", "date")
    await world.turn()
    world.clock.at += timedelta(seconds=70)
    put_back(world, "Дедлайн")
    await world.edit(task_id, Дедлайн=day("2026-04-01T10:00:00+05:00"))
    world.clock.at += timedelta(seconds=70)
    await world.change(task_id, due_at=LATER)

    await world.sync.poll()
    await turns(world)

    assert (await world.task(task_id)).due_at == LATER


async def test_the_queue_that_reads_the_page_before_the_poll(world: Watched) -> None:
    task_id = await known_task(world)
    await replace(world, "Дедлайн", "date")
    await world.change(task_id, due_at=LATER)
    await turns(world)
    await world.change(task_id, title="Купить молоко")
    put_back(world, "Дедлайн")
    world.clock.at += timedelta(seconds=100)
    await world.edit(task_id, Приоритет=choice("Высокий"))

    await world.later(20)

    assert (await world.task(task_id)).due_at == LATER
    await turns(world)
    task = await world.task(task_id)
    assert (task.due_at, task.priority) == (LATER, TaskPriority.HIGH)
    page = await world.page(task_id)
    assert page["Дедлайн"]["date"]["start"].startswith(f"{LATER:%Y-%m-%d}")
    assert title_of(page) == "Купить молоко"


async def test_an_unknown_choice_in_the_old_field_is_written_over(world: Watched) -> None:
    old, fresh = await known_task(world), await known_task(world)
    await world.edit(old, Категория=choice("Дом"))
    await world.turn()
    await replace(world, "Категория", "select")
    family = await world.category("Family")
    for task_id in (old, fresh):
        await world.change(task_id, category_id=family)
    await turns(world)
    world.clock.at += timedelta(seconds=600)
    await world.turn()

    world.clock.at += timedelta(seconds=100)
    put_back(world, "Категория")
    await world.edit(fresh, Категория=choice("Дача"))
    await turns(world)

    assert (await world.task(old)).category_id == family
    assert (await world.page(old))["Категория"] == choice("Family")
    # Picked now, so it stays, as in a field made anew.
    assert (await world.page(fresh))["Категория"] == choice("Дача")
    assert await world.rows() == []


@pytest.mark.parametrize("back", ["bot", "notion"])
async def test_a_deleted_task_returns_with_the_values_of_the_bot(world: Watched, back: str) -> None:
    task_id = await known_task(world)
    await replace(world, "Дедлайн", "date")
    await world.change(task_id, due_at=LATER)
    await turns(world)
    await world.remove(task_id)
    await turns(world, 2)
    put_back(world, "Дедлайн")
    await turns(world)
    world.clock.at += timedelta(days=1)

    await bring_back(world, task_id, back)
    await turns(world)

    task = await world.task(task_id)
    assert (task.archived_at, task.due_at) == (None, LATER)
    shown = (await world.page(task_id))["Дедлайн"]["date"]["start"]
    assert shown.startswith(f"{LATER:%Y-%m-%d}")


async def test_an_old_field_of_the_projects(world: Watched) -> None:
    project_id = await world.add_project()
    await turns(world)
    await replace(world, "Псевдонимы", "rich_text", PROJECTS)
    async with world.uow() as uow:
        await update_project(uow, project_id, {"aliases": ["юп"]})
        await uow.commit()
    await turns(world)
    page = (await world.project(project_id)).notion_page_id
    assert page is not None
    # First the old field is empty, then it holds an old value.
    for aliases in (["юп"], ["юп", "юпик"]):
        async with world.uow() as uow:
            await update_project(uow, project_id, {"aliases": aliases})
            await uow.commit()
        await turns(world)
        world.notion.rename(PROJECTS, "Псевдонимы", "между")
        world.notion.rename(PROJECTS, OLD, "Псевдонимы")
        world.notion.rename(PROJECTS, "между", OLD)
        await turns(world)

        assert (await world.project(project_id)).aliases == aliases
        shown = world.notion.made_pages[page]["properties"]["Псевдонимы"]["rich_text"]
        assert "".join(part["text"]["content"] for part in shown) == ", ".join(aliases)


# --- sent while two fields went by each other's names -------------------------------------------


@pytest.mark.parametrize("done", [False, True])
@pytest.mark.parametrize("restarted", [False, True])
async def test_a_change_sent_to_the_wrong_field_is_not_lost(
    world: Watched, done: bool, restarted: bool
) -> None:
    task_id = await known_task(world)
    other = await known_task(world, "Позвонить в банк")
    if done:
        await world.done(task_id)
        await turns(world)
        world.clock.at += timedelta(seconds=600)
    completed_at = (await world.task(task_id)).completed_at
    swap(world, TASKS, "Дедлайн", "Выполнена")
    await world.change(task_id, due_at=LATER)
    await world.later(5)
    assert await world.rows() == []  # Notion took it
    if restarted:
        world.sync = world.worker()
    await turns(world, 2)
    assert len(world.texts) == 1
    if restarted:
        world.sync = world.worker()
    world.clock.at += timedelta(seconds=300)
    await world.edit(task_id, Приоритет=choice("Высокий"))

    swap(world, TASKS, "Дедлайн", "Выполнена")
    world.notion.requests.clear()
    await turns(world)

    task = await world.task(task_id)
    assert (task.due_at, task.completed_at) == (LATER, completed_at)
    assert task.priority == TaskPriority.HIGH
    page = await world.page(task_id)
    assert page["Дедлайн"]["date"]["start"].startswith(f"{LATER:%Y-%m-%d}")
    assert (page["Выполнена"]["date"] is not None) is done
    assert await world.rows() == [] and len(world.texts) == 1
    # Only the page that was changed meanwhile is written again.
    page_id = await world.page_id(other)
    assert not [r for r in world.notion.made("PATCH") if r.url.path.endswith(page_id)]


async def test_a_page_made_while_the_fields_are_swapped(world: Watched) -> None:
    await known_task(world)
    swap(world, TASKS, "Дедлайн", "Выполнена")
    task_id = await world.add("Новая", due_at=LATER, due_has_time=True)
    await world.later(5)
    assert (await world.task(task_id)).notion_page_id is not None
    await world.turn()

    swap(world, TASKS, "Дедлайн", "Выполнена")
    await turns(world)

    task = await world.task(task_id)
    assert (task.due_at, task.completed_at) == (LATER, None)
    page = await world.page(task_id)
    assert page["Дедлайн"]["date"]["start"].startswith(f"{LATER:%Y-%m-%d}")
    assert page["Выполнена"]["date"] is None


async def test_swapped_fields_of_a_project_sent_before_the_poll(world: Watched) -> None:
    project_id = await world.add_project()
    async with world.uow() as uow:
        await update_project(uow, project_id, {"aliases": ["юп"], "description": "Большой"})
        await uow.commit()
    await turns(world)
    swap(world, PROJECTS, "Псевдонимы", "Описание")
    async with world.uow() as uow:
        await update_project(uow, project_id, {"description": "Огромный, важный"})
        await uow.commit()
    await world.later(5)
    # The look at the fields fails, and the bot is started again.
    world.notion.fail("GET", "/v1/data_sources", status=500, times=9)
    await world.turn()
    world.notion.failures.clear()
    world.sync = world.worker()
    await turns(world)
    assert len(world.texts) == 1

    swap(world, PROJECTS, "Псевдонимы", "Описание")
    await turns(world)

    project = await world.project(project_id)
    assert (project.aliases, project.description) == (["юп"], "Огромный, важный")
    assert project.notion_page_id is not None
    shown = world.notion.made_pages[project.notion_page_id]["properties"]
    assert shown["Псевдонимы"]["rich_text"][0]["text"]["content"] == "юп"
    assert shown["Описание"]["rich_text"][0]["text"]["content"] == "Огромный, важный"


async def test_what_was_sent_to_the_right_field_is_not_written_again(world: Watched) -> None:
    """A look that finds the fields right settles what was sent before it."""
    task_id = await known_task(world)
    await world.change(task_id, due_at=LATER)
    await turns(world)
    swap(world, TASKS, "Дедлайн", "Выполнена")
    await world.turn()
    world.clock.at += timedelta(seconds=300)
    swap(world, TASKS, "Дедлайн", "Выполнена")
    await world.edit(task_id, Дедлайн=day("2026-04-01T10:00:00+05:00"), Описание=rich("из Notion"))

    await turns(world)

    task = await world.task(task_id)
    assert task.due_at is not None and f"{task.due_at:%Y-%m-%d}" == "2026-04-01"
    assert task.description == "из Notion"
