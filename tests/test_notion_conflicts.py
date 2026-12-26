"""F-52: the later change wins; a task deleted on one side is deleted on the other.

Notion is `tests/fake_notion_trash.py`; time is a clock that only the worker's sleep and
the test move, so nothing here really waits.
"""

from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.db.models import Project, Reminder, Task, TaskPriority, TaskStatus
from app.services.notion.sync import NotionSync
from app.services.results import NotionRefusal
from app.services.undo.service import undo
from app.services.users import get_or_create_user
from tests.fake_notion_trash import TrashingEdits
from tests.test_notion_poll import (  # noqa: F401 - pytest fixtures
    Polled,
    choice,
    day,
    factory,
    make,
    migrated,
    rich,
    title,
)
from tests.test_notion_queue import DUE, Factory

HOUR = 3600
DAY = 24 * HOUR


@pytest.fixture
async def world(factory: Factory) -> AsyncIterator[Polled]:  # noqa: F811
    made = await make(factory)
    made.edits.__class__ = TrashingEdits
    yield made
    await made.http.aclose()


def fake(world: Polled) -> TrashingEdits:
    assert isinstance(world.edits, TrashingEdits)
    return world.edits


def shown(properties: dict[str, Any], name: str) -> str:
    value = properties[name]
    if "select" in value:
        return str(value["select"]["name"])
    [part] = value["title" if "title" in value else "rich_text"]
    return str(part["text"]["content"])


async def delete_in_notion(world: Polled, task_id: int) -> str:
    page_id = await world.page_id(task_id)
    fake(world).trash(page_id)
    return page_id


async def undo_last(world: Polled, task_id: int) -> None:
    log = [log for log in await world.logs("telegram") if log.entity_id == task_id][-1]
    async with world.uow() as uow:
        await undo(uow, log.id)
        await uow.commit()


# --- the later change wins -----------------------------------------------------------------------


async def test_a_later_edit_in_notion_wins_over_a_change_not_sent_yet(world: Polled) -> None:
    [task_id] = await world.sent("Купить хлеб")
    await world.change(task_id, priority=TaskPriority.HIGH)
    world.clock.at += timedelta(seconds=120)
    await world.edit(task_id, Приоритет=choice("Низкий"))

    await world.poll()

    assert (await world.task(task_id)).priority == TaskPriority.LOW
    await world.later()
    assert shown(await world.page(task_id), "Приоритет") == "Низкий"
    assert (await world.task(task_id)).priority == TaskPriority.LOW
    assert await world.rows() == []


async def test_the_queue_does_not_overwrite_a_later_edit(world: Polled) -> None:
    """The bot sends before it has polled: Notion was out of reach, or a value refused."""
    [task_id] = await world.sent("Купить хлеб")
    await world.change(task_id, priority=TaskPriority.HIGH, title="Купить батон")
    world.clock.at += timedelta(seconds=120)
    await world.edit(task_id, Приоритет=choice("Низкий"))

    await world.later()

    task = await world.task(task_id)
    assert (task.priority, task.title) == (TaskPriority.LOW, "Купить батон")
    properties = await world.page(task_id)
    assert shown(properties, "Приоритет") == "Низкий"
    assert shown(properties, "Название") == "Купить батон"
    assert await world.rows() == []


async def test_a_later_change_in_the_bot_wins(world: Polled) -> None:
    [task_id] = await world.sent("Купить хлеб")
    await world.edit(task_id, Приоритет=choice("Низкий"))
    world.clock.at += timedelta(seconds=120)
    await world.change(task_id, priority=TaskPriority.HIGH)

    await world.later()
    await world.poll()

    assert (await world.task(task_id)).priority == TaskPriority.HIGH
    assert shown(await world.page(task_id), "Приоритет") == "Высокий"


async def test_in_the_same_minute_the_bot_wins(world: Polled) -> None:
    [task_id] = await world.sent("Купить хлеб")
    world.clock.at = world.clock.at.replace(second=5)
    await world.change(task_id, priority=TaskPriority.HIGH)
    world.clock.at += timedelta(seconds=20)
    await world.edit(task_id, Приоритет=choice("Низкий"))

    await world.poll(1)
    await world.later()

    assert (await world.task(task_id)).priority == TaskPriority.HIGH
    assert shown(await world.page(task_id), "Приоритет") == "Высокий"


async def test_a_later_edit_of_another_field_reverts_nothing(world: Polled) -> None:
    [task_id] = await world.sent("Купить хлеб")
    await world.change(task_id, priority=TaskPriority.HIGH)
    world.clock.at += timedelta(seconds=120)
    await world.edit(task_id, Название=title("Купить молоко"))

    await world.later()

    task = await world.task(task_id)
    assert (task.priority, task.title) == (TaskPriority.HIGH, "Купить молоко")
    assert shown(await world.page(task_id), "Приоритет") == "Высокий"


async def test_a_value_the_bot_had_before_is_no_edit(world: Polled) -> None:
    """A change was carried out and its answer lost: the page shows what the bot had."""
    [task_id] = await world.sent("Купить хлеб")
    await world.change(task_id, title="Купить батон")
    fake(world).fail("PATCH", "/v1/pages", status=500, after=True)
    await world.later(1)
    await world.change(task_id, title="Купить булку")
    world.clock.at += timedelta(seconds=120)
    await world.edit(task_id, Приоритет=choice("Низкий"))

    await world.later()

    assert (await world.task(task_id)).title == "Купить булку"
    assert shown(await world.page(task_id), "Название") == "Купить булку"


async def test_a_later_due_date_from_notion_wins(world: Polled) -> None:
    [task_id] = await world.sent("Купить хлеб")
    await world.change(task_id, due_at=DUE, due_has_time=True)
    world.clock.at += timedelta(seconds=120)
    await world.edit(task_id, Дедлайн=day("2026-03-09"))

    await world.later()

    task = await world.task(task_id)
    assert task.due_at is not None and not task.due_has_time
    assert (task.due_at + timedelta(hours=5)).date().isoformat() == "2026-03-09"
    assert (await world.page(task_id))["Дедлайн"]["date"]["start"] == "2026-03-09"


async def test_a_later_edit_of_a_project_wins(world: Polled) -> None:
    project_id = await world.add_project("Юпитер")
    await world.later(1)
    page_id = (await world.project(project_id)).notion_page_id
    assert page_id is not None
    async with world.uow() as uow:
        project = await uow.projects.get(project_id)
        assert project is not None
        before = await uow.snapshot(project)
        project.description = "из бота"
        await uow.record("update_project", project, before=before)
        await uow.commit()
    world.clock.at += timedelta(seconds=120)
    fake(world).edit(page_id, Описание=rich("из Notion"))

    await world.later()

    assert (await world.project(project_id)).description == "из Notion"
    assert shown(fake(world).made_pages[page_id]["properties"], "Описание") == "из Notion"


# --- deleted in Notion ---------------------------------------------------------------------------


async def test_a_page_moved_to_the_trash_archives_the_task(world: Polled) -> None:
    first, second = await world.sent("Купить хлеб", "Позвонить в банк")
    await world.done(second)
    await world.later(1)
    fake(world).requests.clear()
    await delete_in_notion(world, first)
    await delete_in_notion(world, second)

    assert await world.poll() == 2
    await world.later()
    await world.poll()

    assert (await world.task(first)).archived_at is not None
    assert (await world.task(second)).archived_at is not None
    logs = [log for log in await world.logs("notion") if log.action == "delete_task"]
    assert sorted(log.entity_id or 0 for log in logs) == [first, second]
    assert await world.rows() == []
    assert [r for r in fake(world).requests if r.method == "PATCH"] == []


async def test_a_restored_page_makes_no_second_task(world: Polled) -> None:
    [task_id] = await world.sent("Купить хлеб")
    page_id = await delete_in_notion(world, task_id)
    await world.poll()

    world.clock.at += timedelta(seconds=120)
    fake(world).restore(page_id)
    fake(world).edit(page_id, Название=title("Купить молоко"))
    await world.poll()

    async with world.factory() as session:
        assert len(list(await session.scalars(select(Task)))) == 1


async def test_a_page_of_a_task_not_sent_yet_is_deleted_anyway(world: Polled) -> None:
    [task_id] = await world.sent("Купить хлеб")
    await world.change(task_id, priority=TaskPriority.HIGH)
    world.clock.at += timedelta(seconds=120)
    await delete_in_notion(world, task_id)

    await world.later()
    await world.poll()

    assert (await world.task(task_id)).archived_at is not None
    assert await world.rows() == []


async def test_a_change_made_after_the_deletion_does_not_keep_the_task(world: Polled) -> None:
    [task_id] = await world.sent("Купить хлеб")
    await delete_in_notion(world, task_id)
    await world.change(task_id, priority=TaskPriority.HIGH)

    await world.later(1)
    await world.poll()
    await world.later()

    task = await world.task(task_id)
    assert task.archived_at is not None and task.priority == TaskPriority.HIGH
    assert await world.rows() == []


async def test_a_page_that_is_not_found_archives_nothing(world: Polled) -> None:
    """Not found is also what a page without access looks like."""
    [task_id] = await world.sent("Купить хлеб")
    fake(world).destroy(await world.page_id(task_id))

    await world.poll()

    assert (await world.task(task_id)).archived_at is None


async def test_a_page_missing_from_the_query_alone_archives_nothing(world: Polled) -> None:
    """Moved out of the database, or the search of Notion is behind."""
    [task_id] = await world.sent("Купить хлеб")
    page_id = await world.page_id(task_id)
    fake(world).made_pages[page_id]["source"] = "elsewhere"

    await world.poll()

    assert (await world.task(task_id)).archived_at is None


async def test_a_database_in_the_trash_archives_nothing(world: Polled) -> None:
    ids = await world.sent("Купить хлеб", "Позвонить в банк")
    for task_id in ids:
        await delete_in_notion(world, task_id)
    fake(world).database("Задачи")["in_trash"] = True

    await world.poll()

    for task_id in ids:
        assert (await world.task(task_id)).archived_at is None


async def test_a_task_of_another_user_is_not_archived(world: Polled) -> None:
    [task_id] = await world.sent("Купить хлеб")
    page_id = await world.page_id(task_id)
    async with world.factory() as session:
        other = (await get_or_create_user(session, telegram_id=2)).id
        task = await session.get(Task, task_id)
        assert task is not None
        task.notion_page_id = None
        await session.flush()
        stranger = Task(
            user_id=other, title="Чужая", category_id=task.category_id, notion_page_id=page_id
        )
        session.add(stranger)
        await session.commit()
    fake(world).trash(page_id)

    await world.poll()

    assert (await world.task(stranger.id)).archived_at is None


async def test_no_reminder_is_made_for_a_task_deleted_in_notion(world: Polled) -> None:
    [task_id] = await world.sent("Купить хлеб")
    await delete_in_notion(world, task_id)
    await world.poll()

    async with world.factory() as session:
        assert list(await session.scalars(select(Reminder).where(Reminder.sent_at.is_(None)))) == []


# --- deleted in the bot --------------------------------------------------------------------------


async def test_a_task_deleted_in_the_bot_goes_to_the_trash(world: Polled) -> None:
    [task_id] = await world.sent("Купить хлеб")
    page_id = await world.page_id(task_id)
    await world.remove(task_id)

    await world.later(1)

    assert fake(world).trashed(page_id)
    assert await world.rows() == []
    logged = len(await world.logs())
    assert await world.poll() == 0
    assert len(await world.logs()) == logged


async def test_undo_returns_the_same_page(world: Polled) -> None:
    [task_id] = await world.sent("Купить хлеб")
    page_id = await world.page_id(task_id)
    await world.remove(task_id)
    await world.later(1)
    fake(world).requests.clear()

    await undo_last(world, task_id)
    await world.later(1)
    await world.poll()

    assert not fake(world).trashed(page_id)
    assert fake(world).trash_requests() == [False]
    assert fake(world).made("POST", "/v1/pages") == []
    assert await world.page_id(task_id) == page_id
    assert (await world.task(task_id)).archived_at is None
    assert await world.rows() == []


async def test_a_poll_before_the_page_is_back_deletes_nothing(world: Polled) -> None:
    [task_id] = await world.sent("Купить хлеб")
    await world.remove(task_id)
    await world.later(1)
    await undo_last(world, task_id)

    await world.poll(1)

    assert (await world.task(task_id)).archived_at is None
    await world.later(1)
    assert not fake(world).trashed(await world.page_id(task_id))


async def test_a_deletion_undone_before_it_is_sent_keeps_the_page(world: Polled) -> None:
    [task_id] = await world.sent("Купить хлеб")
    await world.remove(task_id)
    await undo_last(world, task_id)

    await world.later(1)

    assert not fake(world).trashed(await world.page_id(task_id))
    assert True not in fake(world).trash_requests()
    assert await world.rows() == []


async def test_a_change_not_sent_at_the_deletion_is_kept(world: Polled) -> None:
    [task_id] = await world.sent("Купить хлеб")
    await world.change(task_id, priority=TaskPriority.HIGH)
    await world.remove(task_id)
    await world.later(1)
    page_id = await world.page_id(task_id)
    assert fake(world).trashed(page_id)
    assert shown(await world.page(task_id), "Приоритет") == "Высокий"

    await undo_last(world, task_id)
    await world.later(1)
    await world.poll()

    assert (await world.task(task_id)).priority == TaskPriority.HIGH


async def test_a_refused_value_does_not_hold_the_page_back(world: Polled) -> None:
    [task_id] = await world.sent("Купить хлеб")
    await world.change(task_id, description="подробности")
    refused = [True]

    def watch(request: httpx.Request) -> None:
        if refused[0] and b'"in_trash"' not in request.content and request.method == "PATCH":
            fake(world).fail("PATCH", request.url.path, status=400)

    fake(world).watch = watch
    await world.remove(task_id)
    await world.later(1)
    page_id = await world.page_id(task_id)
    assert fake(world).trashed(page_id)

    refused[0] = False
    await undo_last(world, task_id)
    await world.later(2 * DAY)
    await world.later(2 * DAY)

    assert not fake(world).trashed(page_id)
    assert shown(await world.page(task_id), "Описание") == "подробности"
    assert await world.rows() == []


async def test_a_lost_answer_to_the_move_to_the_trash_is_repeated(world: Polled) -> None:
    [task_id] = await world.sent("Купить хлеб")
    await world.remove(task_id)
    fake(world).fail("PATCH", "/v1/pages", error=httpx.ReadTimeout, after=True)

    await world.later(1)
    assert await world.rows()
    await world.later()

    assert fake(world).trashed(await world.page_id(task_id))
    assert await world.rows() == []


async def test_a_page_that_is_gone_already_needs_no_trash(world: Polled) -> None:
    [task_id] = await world.sent("Купить хлеб")
    fake(world).destroy(await world.page_id(task_id))
    await world.remove(task_id)

    await world.later(1)

    assert await world.rows() == []


async def test_undo_of_a_creation_moves_the_page_to_the_trash(world: Polled) -> None:
    [task_id] = await world.sent("Купить хлеб")
    await undo_last(world, task_id)

    await world.later(1)

    assert fake(world).trashed(await world.page_id(task_id))


async def test_a_return_refused_for_a_day_is_told(world: Polled) -> None:
    told: list[NotionRefusal] = []

    async def tell(user_id: int, refusals: list[NotionRefusal]) -> None:
        told.extend(refusals)

    world.sync = NotionSync(
        world.factory, world.client, clock=world.clock, sleep=world.sleep, tell=tell
    )
    [task_id] = await world.sent("Купить хлеб")
    await world.remove(task_id)
    await world.later(1)
    fake(world).fail("PATCH", "/v1/pages", status=400, times=100)
    await undo_last(world, task_id)

    for _ in range(30):
        await world.later(HOUR)
        await world.sync.tell_refusals()

    [refusal] = told
    assert refusal.what == ["возврат из корзины"]


# --- projects in the trash -----------------------------------------------------------------------


async def linked_task(world: Polled) -> tuple[int, int]:
    project_id = await world.add_project("Юпитер")
    task_id = await world.add("Купить хлеб", project_ids=[project_id])
    await world.later(1)
    await world.later(600)
    await world.sync.poll()
    return task_id, project_id


async def test_a_project_page_in_the_trash_keeps_the_links(world: Polled) -> None:
    task_id, project_id = await linked_task(world)
    async with world.factory() as session:
        project = await session.get(Project, project_id)
        assert project is not None and project.notion_page_id is not None
    fake(world).trash(project.notion_page_id)
    world.clock.at += timedelta(seconds=120)
    await world.edit(task_id, Название=title("Купить молоко"))

    await world.poll()

    assert (await world.task(task_id)).title == "Купить молоко"
    assert await world.projects_of(task_id) == [project_id]


async def test_the_projects_database_in_the_trash_keeps_the_links(world: Polled) -> None:
    task_id, project_id = await linked_task(world)
    fake(world).database("Проекты")["in_trash"] = True
    world.clock.at += timedelta(seconds=120)
    await world.edit(task_id, Проекты={"relation": []}, Статус=choice("Выполнено"))

    await world.poll()

    assert (await world.task(task_id)).status == TaskStatus.DONE
    assert await world.projects_of(task_id) == [project_id]


async def test_a_link_removed_by_the_owner_is_removed(world: Polled) -> None:
    task_id, _ = await linked_task(world)
    world.clock.at += timedelta(seconds=120)
    await world.edit(task_id, Проекты={"relation": []})

    await world.poll()

    assert await world.projects_of(task_id) == []
