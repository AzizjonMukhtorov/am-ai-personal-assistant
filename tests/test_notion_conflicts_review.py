"""Review of F-52: links a page cannot show are no edit, a value the owner puts back is one,
a database that is not found does not stop the other, and a page removed for good is made anew.

Also the requirements that had no test: an incomplete or long list of the pages, databases in
the trash or replaced at the moment of archiving, and the reminder of a task deleted in Notion.
"""

from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.db.models import Reminder, Task
from tests.test_notion_conflicts import (  # noqa: F401 - pytest fixtures
    delete_in_notion,
    factory,
    fake,
    migrated,
    shown,
    undo_last,
    world,
)
from tests.test_notion_poll import Polled, rich, title
from tests.test_notion_queue import DUE, linked


async def in_project(world: Polled, *names: str) -> tuple[int, list[int]]:  # noqa: F811
    """A task in the first of the projects; all of them have been in Notion for a while."""
    projects = [await world.add_project(name) for name in names]
    await world.later(1)
    task_id = await world.add(project_ids=[projects[0]])
    await world.later(1)
    await world.poll()
    world.clock.at += timedelta(seconds=600)
    return task_id, projects


async def page_of(world: Polled, project_id: int) -> str:  # noqa: F811
    page_id = (await world.project(project_id)).notion_page_id
    assert page_id is not None
    return page_id


# --- a link the page cannot show -----------------------------------------------------------------


@pytest.mark.parametrize("by", ["queue", "poll"])
async def test_a_project_left_whose_page_is_in_the_trash_is_no_edit(
    world: Polled,  # noqa: F811
    by: str,
) -> None:
    task_id, [old, new] = await in_project(world, "Альфа", "Бета")
    fake(world).trash(await page_of(world, old))
    await world.poll()
    await world.change(task_id, project_ids=[new])
    world.clock.at += timedelta(seconds=120)
    await world.edit(task_id, Описание=rich("заметка"))

    if by == "poll":
        await world.poll()
    await world.later()
    await world.poll()

    assert await world.projects_of(task_id) == [new]
    assert linked(await world.page(task_id)) == [await page_of(world, new)]
    assert (await world.task(task_id)).description == "заметка"


async def test_a_new_project_without_a_page_is_no_edit(world: Polled) -> None:  # noqa: F811
    task_id, _ = await in_project(world, "Альфа")
    new = await world.add_project("Бета")
    await world.change(task_id, project_ids=[new])
    fake(world).fail("POST", "/v1/pages", status=500, after=True)
    await world.later(1)
    world.clock.at += timedelta(seconds=55)
    await world.edit(task_id, Описание=rich("заметка"))

    await world.sync.poll()
    for _ in range(30):
        await world.later(5)
    await world.later()
    await world.poll()

    assert await world.projects_of(task_id) == [new]
    assert linked(await world.page(task_id)) == [await page_of(world, new)]


async def test_a_later_choice_of_a_project_still_wins(world: Polled) -> None:  # noqa: F811
    task_id, [old, new, chosen] = await in_project(world, "Альфа", "Бета", "Гамма")
    fake(world).trash(await page_of(world, old))
    await world.poll()
    await world.change(task_id, project_ids=[new])
    world.clock.at += timedelta(seconds=120)
    page = await page_of(world, chosen)
    await world.edit(task_id, Проекты={"relation": [{"id": page}]})

    await world.later()

    assert await world.projects_of(task_id) == [chosen]


# --- a value put back ----------------------------------------------------------------------------


async def test_a_value_put_back_after_an_accepted_edit_wins(world: Polled) -> None:  # noqa: F811
    [task_id] = await world.sent("Хлеб")
    await world.change(task_id, title="Батон")
    world.clock.at += timedelta(seconds=120)
    await world.edit(task_id, Название=title("Молоко"))
    await world.poll()
    assert (await world.task(task_id)).title == "Молоко"
    world.clock.at += timedelta(seconds=120)
    await world.edit(task_id, Название=title("Хлеб"))

    await world.poll()
    await world.later()

    assert (await world.task(task_id)).title == "Хлеб"
    assert shown(await world.page(task_id), "Название") == "Хлеб"


# --- one database is not found -------------------------------------------------------------------


async def test_a_missing_projects_database_does_not_stop_the_tasks(
    world: Polled,  # noqa: F811
) -> None:
    edited, deleted = await world.sent("Один", "Два")
    mark = await world.watermark()
    source = fake(world).database("Проекты")["data_sources"][0]["id"]
    missing = [True]

    def watch(request: httpx.Request) -> None:
        if missing[0] and source in request.url.path:
            fake(world).fail(request.method, request.url.path, status=404)

    fake(world).watch = watch
    await world.edit(edited, Название=title("Новое"))
    await delete_in_notion(world, deleted)

    await world.poll()

    assert (await world.task(edited)).title == "Новое"
    assert (await world.task(deleted)).archived_at is not None
    assert await world.watermark() == mark  # the projects are still to be read

    missing[0] = False
    await world.poll()
    assert await world.watermark() != mark


# --- a page removed for good ---------------------------------------------------------------------


async def purged(world: Polled) -> tuple[int, str]:  # noqa: F811
    """A task deleted in the bot whose page has been removed from the trash."""
    [task_id] = await world.sent("Купить хлеб")
    page_id = await world.page_id(task_id)
    await world.remove(task_id)
    await world.later(1)
    fake(world).destroy(page_id)
    return task_id, page_id


async def test_undo_makes_a_new_page_if_the_old_one_was_removed_for_good(
    world: Polled,  # noqa: F811
) -> None:
    task_id, old_page = await purged(world)
    world.sync = world.worker()

    await undo_last(world, task_id)
    await world.later(1)
    await world.later()
    await world.poll()

    [page] = fake(world).of("Задачи")
    assert page["id"] == await world.page_id(task_id) != old_page
    assert shown(page["properties"], "Название") == "Купить хлеб"
    assert (await world.task(task_id)).archived_at is None
    assert await world.rows() == []


async def test_a_lost_answer_makes_no_second_new_page(world: Polled) -> None:  # noqa: F811
    task_id, _ = await purged(world)
    await undo_last(world, task_id)
    fake(world).fail("POST", "/v1/pages", error=httpx.ReadTimeout, after=True)

    await world.later(1)
    await world.later(5)
    world.sync = world.worker()
    await world.later()
    await world.later()

    [page] = fake(world).of("Задачи")
    assert page["id"] == await world.page_id(task_id)
    assert await world.rows() == []


async def test_no_new_page_while_the_database_is_not_found(world: Polled) -> None:  # noqa: F811
    task_id, old_page = await purged(world)
    base = fake(world).databases.pop(fake(world).database("Задачи")["id"])
    await undo_last(world, task_id)

    await world.later(1)
    await world.later()
    assert await world.page_id(task_id) == old_page
    assert fake(world).made("POST", "/v1/pages") == []

    fake(world).databases[base["id"]] = base
    await world.later(2 * 24 * 3600)
    await world.later()
    assert len(fake(world).of("Задачи")) == 1


async def test_a_page_never_seen_in_the_trash_is_not_replaced(world: Polled) -> None:  # noqa: F811
    """Out of the bot's reach before the deletion: it may still be there for the owner."""
    [task_id] = await world.sent("Купить хлеб")
    page_id = await world.page_id(task_id)
    hidden = fake(world).made_pages.pop(page_id)
    await world.remove(task_id)
    await world.later(1)
    await undo_last(world, task_id)

    for _ in range(5):
        await world.later()
    assert fake(world).made("POST", "/v1/pages") == []

    fake(world).made_pages[page_id] = hidden
    await world.later(2 * 24 * 3600)
    assert await world.page_id(task_id) == page_id
    assert await world.rows() == []


# --- requirements that had no test ---------------------------------------------------------------


def listing(world: Polled, change: Any) -> None:  # noqa: F811
    """Pass the answers to the query of all pages through `change(body, answer)`."""
    usual = fake(world)._query

    def query(source: str, body: dict[str, Any]) -> httpx.Response:
        answer = usual(source, body).json()
        if (body.get("filter") or {}).get("timestamp") == "created_time":
            answer = change(body, answer)
        return httpx.Response(200, json=answer)

    fake(world)._query = query  # type: ignore[method-assign]


async def test_an_incomplete_list_of_pages_archives_nothing(world: Polled) -> None:  # noqa: F811
    [task_id] = await world.sent("Купить хлеб")
    await delete_in_notion(world, task_id)
    listing(world, lambda _, answer: {**answer, "request_status": {"type": "incomplete"}})
    fake(world).requests.clear()

    await world.poll()

    assert (await world.task(task_id)).archived_at is None
    assert fake(world).made("GET", "/v1/pages/") == []


async def test_all_portions_of_the_list_are_read(world: Polled) -> None:  # noqa: F811
    ids = await world.sent("Один", "Два", "Три")
    await delete_in_notion(world, ids[2])

    def portion(body: dict[str, Any], answer: dict[str, Any]) -> dict[str, Any]:
        start = int(body.get("start_cursor", "0"))
        found = answer["results"]
        more = start + 1 < len(found)
        return {
            **answer,
            "results": found[start : start + 1],
            "has_more": more,
            "next_cursor": str(start + 1) if more else None,
        }

    listing(world, portion)
    fake(world).requests.clear()

    await world.poll()

    archived = [(await world.task(task_id)).archived_at is not None for task_id in ids]
    assert archived == [False, False, True]
    # A page on a later portion is not taken for a missing one.
    [asked] = fake(world).made("GET", "/v1/pages/")
    assert asked.url.path.endswith(await world.page_id(ids[2]))


async def test_the_queue_archives_nothing_when_the_database_is_in_the_trash(
    world: Polled,  # noqa: F811
) -> None:
    [task_id] = await world.sent("Купить хлеб")
    await world.change(task_id, description="подробности")
    world.clock.at += timedelta(seconds=120)
    await delete_in_notion(world, task_id)
    fake(world).database("Задачи")["in_trash"] = True

    await world.later()

    assert (await world.task(task_id)).archived_at is None
    assert await world.rows() != []


async def test_databases_replaced_before_the_archiving(world: Polled) -> None:  # noqa: F811
    [task_id] = await world.sent("Купить хлеб")
    await delete_in_notion(world, task_id)
    base = fake(world).database("Задачи")["id"]
    replaced = []

    async def handle(request: httpx.Request) -> httpx.Response:
        answer = fake(world)._handle(request)
        # The last question before the task is archived.
        if request.method == "GET" and request.url.path.endswith(base) and not replaced:
            replaced.append(True)
            async with world.uow() as uow:
                (await uow.settings.row()).notion_tasks_db_id = "another"
                await uow.commit()
        return answer

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        world.client._http = http
        world.sync = world.worker()
        await world.poll()

    assert replaced
    assert (await world.task(task_id)).archived_at is None


async def test_the_reminder_of_a_task_deleted_in_notion_is_not_due(
    world: Polled,  # noqa: F811
) -> None:
    task_id = await world.add(due_at=DUE, due_has_time=True, recurrence_rule="FREQ=DAILY")
    await world.later(1)
    await world.poll()
    async with world.factory() as session:
        [reminder] = await session.scalars(select(Reminder))
    async with world.uow() as uow:
        assert await uow.reminders.due_ids(reminder.remind_at) == [reminder.id]

    await delete_in_notion(world, task_id)
    await world.poll()

    async with world.uow() as uow:
        assert await uow.reminders.due_ids(reminder.remind_at) == []
    async with world.factory() as session:  # nor is the next task of the series made
        assert len(list(await session.scalars(select(Task)))) == 1
