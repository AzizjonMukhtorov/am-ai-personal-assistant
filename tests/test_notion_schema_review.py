"""Review of F-53: what stops the sync, what is told and what goes on after it."""

import json
from collections.abc import AsyncIterator
from datetime import timedelta

import httpx
import pytest

from app.db.models import TaskPriority
from app.services.projects.service import update_project
from tests.test_notion_poll import choice, day, rich, title
from tests.test_notion_queue import DUE, factory, migrated
from tests.test_notion_schema import PROJECTS, TASKS, Watched
from tests.test_notion_schema import world as schema_world

__all__ = ["factory", "migrated", "schema_world"]  # fixtures of other tests


@pytest.fixture
async def world(schema_world: Watched) -> AsyncIterator[Watched]:
    yield schema_world


async def turns(world: Watched, count: int = 4) -> None:
    for _ in range(count):
        await world.turn()


def swap(world: Watched, base: str, one: str, other: str) -> None:
    world.notion.rename(base, one, "между")
    world.notion.rename(base, other, one)
    world.notion.rename(base, "между", other)


# --- a task deleted in the bot stays deleted ----------------------------------------------------


@pytest.mark.parametrize("restarted", [False, True])
async def test_a_stop_before_the_trash_is_no_lost_answer(world: Watched, restarted: bool) -> None:
    [task_id] = await world.sent("Купить хлеб")
    page = await world.page_id(task_id)
    world.notion.rename(TASKS, "Приоритет", "Важность")
    await world.change(task_id, priority=TaskPriority.HIGH)
    await world.remove(task_id)
    await world.later(1)
    assert [row.attempts for row in await world.rows()] == [0, 0]
    await world.turn()
    world.clock.at += timedelta(seconds=300)
    await world.edit(task_id, Описание=rich("заметка"))
    if restarted:
        world.sync = world.worker()

    world.notion.rename(TASKS, "Важность", "Приоритет")
    await turns(world)

    assert (await world.task(task_id)).archived_at is not None
    assert world.notion.trashed(page)
    assert await world.rows() == []


async def test_a_lost_answer_is_not_forgotten_by_a_stop(world: Watched) -> None:
    """The page did go to the trash, then the fields were changed, then the owner returned it."""
    [task_id] = await world.sent("Купить хлеб")
    page = await world.page_id(task_id)
    await world.change(task_id, priority=TaskPriority.HIGH)
    await world.remove(task_id)
    lost: list[bool] = []

    def watch(request: httpx.Request) -> None:
        if request.method == "PATCH" and "in_trash" in json.loads(request.content) and not lost:
            lost.append(True)
            world.notion.fail("PATCH", "/v1/pages", error=httpx.ReadTimeout, after=True)

    world.notion.watch = watch
    await world.later(1)
    assert lost and world.notion.trashed(page)
    world.notion.rename(TASKS, "Приоритет", "Важность")
    await world.later(30)
    await world.turn()
    assert len(world.texts) == 1

    world.clock.at += timedelta(seconds=600)
    world.notion.restore(page)
    world.notion.rename(TASKS, "Важность", "Приоритет")
    await turns(world)

    assert (await world.task(task_id)).archived_at is None
    assert not world.notion.trashed(page)


# --- a value the bot does not know in a new field -----------------------------------------------


async def test_an_unknown_choice_in_a_new_field_stays(world: Watched) -> None:
    own, other, changed = await world.sent("Купить хлеб", "Позвонить в банк", "Оплатить счёт")
    world.notion.drop(TASKS, "Категория")
    await world.turn()
    await world.change(changed, category_id=await world.category("Family"))
    world.notion.create(TASKS, "Категория", "select")
    for task_id in (own, changed):
        await world.edit(task_id, Категория=choice("Дом"), Приоритет=choice("Высокий"))

    await turns(world)

    shown = {i: (await world.page(i))["Категория"] for i in (own, other, changed)}
    # A category changed in the bot goes to Notion, as it always does.
    assert shown == {own: choice("Дом"), other: choice("Personal"), changed: choice("Family")}
    task = await world.task(own)
    assert (task.category_id, task.priority) == (
        await world.category("Personal"),
        TaskPriority.HIGH,
    )
    assert await world.rows() == []


async def test_an_unknown_choice_in_a_new_field_of_a_project_stays(world: Watched) -> None:
    project_id = await world.add_project()
    async with world.uow() as uow:
        family = await world.category("Family")
        await update_project(uow, project_id, {"default_category_id": family})
        await uow.commit()
    await world.turn()
    await world.turn(600)
    page = (await world.project(project_id)).notion_page_id
    assert page is not None
    world.notion.drop(PROJECTS, "Категория")
    world.notion.create(PROJECTS, "Категория", "select")
    world.notion.edit(page, Категория=choice("Дом"))

    await turns(world)

    assert world.notion.made_pages[page]["properties"]["Категория"] == choice("Дом")
    assert (await world.project(project_id)).default_category_id == family


# --- fields that changed places -----------------------------------------------------------------


async def test_swapped_dates_stop_the_sync(world: Watched) -> None:
    open_id = await world.add("Купить хлеб", due_at=DUE, due_has_time=True)
    done_id = await world.add("Готово", due_at=DUE, due_has_time=True)
    await world.done(done_id)
    await world.turn()
    await world.turn(600)
    before = await world.task(done_id)

    swap(world, TASKS, "Дедлайн", "Выполнена")
    await world.edit(done_id, Приоритет=choice("Высокий"))
    world.notion.requests.clear()
    await turns(world)

    async def assert_same() -> None:
        assert (await world.task(open_id)).due_at == DUE
        done = await world.task(done_id)
        assert (done.due_at, done.completed_at) == (DUE, before.completed_at)

    await assert_same()
    assert world.queries() == [] and world.notion.writes() == []
    [message] = world.texts
    [due] = [line for line in message.splitlines() if "поле «Дедлайн»" in line]
    [completed] = [line for line in message.splitlines() if "поле «Выполнена»" in line]
    assert "«Выполнена»" in due and "«Дедлайн»" in completed

    swap(world, TASKS, "Дедлайн", "Выполнена")
    await turns(world)

    await assert_same()
    assert (await world.task(done_id)).priority == TaskPriority.HIGH
    assert len(world.texts) == 1 and await world.rows() == []


async def test_swapped_texts_of_projects_stop_the_sync(world: Watched) -> None:
    project_id = await world.add_project()
    async with world.uow() as uow:
        await update_project(uow, project_id, {"aliases": ["юп"], "description": "Большой, важный"})
        await uow.commit()
    await world.turn()
    await world.turn(600)

    swap(world, PROJECTS, "Псевдонимы", "Описание")
    await turns(world)

    project = await world.project(project_id)
    assert (project.aliases, project.description) == (["юп"], "Большой, важный")
    assert len(world.texts) == 1


async def test_fields_swapped_before_the_queue_reads_a_page(world: Watched) -> None:
    task_id = await world.add("Готово", due_at=DUE, due_has_time=True)
    await world.done(task_id)
    await world.turn()
    await world.turn(600)
    completed_at = (await world.task(task_id)).completed_at
    await world.change(task_id, title="Сделано")
    swap(world, TASKS, "Дедлайн", "Выполнена")

    await world.later(100)
    await turns(world)

    task = await world.task(task_id)
    assert (task.due_at, task.completed_at) == (DUE, completed_at)
    assert len(world.texts) == 1


async def test_a_field_under_the_name_of_a_removed_one(world: Watched) -> None:
    """«Выполнена» is renamed to «Дедлайн», and a new «Выполнена» does not make that right."""
    task_id = await world.add("Готово", due_at=DUE, due_has_time=True)
    await world.done(task_id)
    await world.turn()
    await world.turn(600)
    completed_at = (await world.task(task_id)).completed_at
    world.notion.drop(TASKS, "Дедлайн")
    world.notion.rename(TASKS, "Выполнена", "Дедлайн")
    await world.turn()
    world.notion.create(TASKS, "Выполнена", "date")
    await world.edit(task_id, Приоритет=choice("Высокий"))
    await turns(world)
    task = await world.task(task_id)
    assert task.due_at == DUE and task.priority != TaskPriority.HIGH  # still nothing is read

    world.notion.drop(TASKS, "Дедлайн")
    world.notion.create(TASKS, "Дедлайн", "date")
    await turns(world)

    task = await world.task(task_id)
    assert (task.due_at, task.completed_at) == (DUE, completed_at)
    assert task.priority == TaskPriority.HIGH
    page = await world.page(task_id)
    assert page["Дедлайн"]["date"] is not None and page["Выполнена"]["date"] is not None


# --- what is told -------------------------------------------------------------------------------


async def test_a_field_broken_again_within_one_pause_is_told_again(world: Watched) -> None:
    await world.sent("Купить хлеб")
    world.notion.rename(TASKS, "Приоритет", "Важность")
    await world.turn()
    world.notion.rename(TASKS, "Статус", "Состояние")
    await world.turn()
    world.notion.rename(TASKS, "Важность", "Приоритет")
    await world.turn()
    assert len(world.texts) == 2

    world.notion.rename(TASKS, "Приоритет", "Важность")
    await turns(world)

    assert len(world.texts) == 3
    assert "«Приоритет»" in world.texts[2] and "«Статус»" in world.texts[2]


# --- what goes on after the pause ---------------------------------------------------------------


@pytest.mark.parametrize("bot_changes", [False, True])
async def test_a_field_with_its_type_back_is_filled_again(
    world: Watched, bot_changes: bool
) -> None:
    """Notion empties a value it cannot convert, and the ID of the field stays."""
    task_id = await world.add(due_at=DUE, due_has_time=True)
    await world.turn()
    await world.turn(600)
    mark = world.notion.properties(TASKS)["Дедлайн"]["id"]
    world.notion.retype(TASKS, "Дедлайн", "rich_text")
    (await world.page(task_id))["Дедлайн"] = rich("")
    await world.turn()
    due = DUE + timedelta(days=2) if bot_changes else DUE
    if bot_changes:
        await world.change(task_id, due_at=due)
    world.clock.at += timedelta(seconds=300)
    world.notion.retype(TASKS, "Дедлайн", "date")
    assert world.notion.properties(TASKS)["Дедлайн"]["id"] == mark
    await world.edit(task_id, Дедлайн=day(None))

    await turns(world)

    assert (await world.task(task_id)).due_at == due
    shown = (await world.page(task_id))["Дедлайн"]["date"]
    assert shown is not None and shown["start"].startswith(f"{due:%Y-%m-%d}")


async def test_what_was_put_off_goes_right_after_the_pause(world: Watched) -> None:
    [task_id] = await world.sent("Купить хлеб")
    world.notion.fail("PATCH", "/v1/pages", status=400, times=99)
    await world.change(task_id, title="Купить молоко")
    for _ in range(14):
        await world.later(6 * 3600)
    [row] = await world.rows()
    assert row.next_attempt_at - world.clock.now() > timedelta(hours=2)
    world.notion.rename(TASKS, "Приоритет", "Важность")
    await world.turn()
    world.notion.failures.clear()

    world.notion.rename(TASKS, "Важность", "Приоритет")
    await turns(world, 3)

    assert (await world.page(task_id))["Название"] == title("Купить молоко")
    assert await world.rows() == []
