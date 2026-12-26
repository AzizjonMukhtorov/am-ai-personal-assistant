"""F-52, the owner's decision of 2026-12-26: a page of a deleted task that the owner takes out
of the trash in Notion brings the task back, as «Отменить» does (ADR-032).

Only a page known to have been in the trash does it, no change made in the bot is lost, and
the bot does not move the page to the trash again.
"""

from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.db.models import Task, TaskPriority
from tests.fake_notion_trash import TrashingEdits
from tests.test_notion_conflicts import (  # noqa: F401 - pytest fixtures
    delete_in_notion,
    factory,
    fake,
    migrated,
    shown,
    undo_last,
    world,
)
from tests.test_notion_poll import Polled, choice, rich, title
from tests.test_notion_queue import DUE

BOT = "b0b0b0b0-0000-0000-0000-000000000001"
OWNER = "a0a0a0a0-0000-0000-0000-000000000002"


class SignedNotion(TrashingEdits):
    """Says who edited a page last, as the real API does."""

    def edit(self, page_id: str, **values: Any) -> None:
        super().edit(page_id, **values)
        self.made_pages[page_id]["editor"] = OWNER

    def restore(self, page_id: str) -> None:
        super().restore(page_id)
        self.made_pages[page_id]["editor"] = OWNER

    def _answer(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/users/me":
            return httpx.Response(200, json={"object": "user", "id": BOT, "type": "bot"})
        response = super()._answer(request)
        if request.method in ("PATCH", "POST") and response.status_code == 200:
            page = self.made_pages.get(response.json().get("id", ""))
            if page is not None:
                page["editor"] = BOT
        return response

    def _page(self, page_id: str) -> dict[str, Any]:
        page = super()._page(page_id)
        editor = self.made_pages[page_id].get("editor", BOT)
        page["last_edited_by"] = {"object": "user", "id": editor}
        return page


@pytest.fixture(params=["editors", "no editors"])
def notion(world: Polled, request: pytest.FixtureRequest) -> Polled:  # noqa: F811
    """The rules hold with and without the name of the last editor."""
    if request.param == "editors":
        world.edits.__class__ = SignedNotion
    return world


async def count(world: Polled) -> int:  # noqa: F811
    async with world.factory() as session:
        return len(list(await session.scalars(select(Task))))


async def restore(world: Polled, page_id: str) -> None:  # noqa: F811
    world.clock.at += timedelta(seconds=120)
    fake(world).restore(page_id)


async def settle_down(world: Polled) -> None:  # noqa: F811
    """What comes after: nothing is archived again, moved or left in the queue."""
    for _ in range(2):
        await world.later()
        await world.poll()
    assert await world.rows() == []


# --- the task comes back -------------------------------------------------------------------------


@pytest.mark.parametrize("restarted", [False, True])
async def test_a_task_deleted_in_notion_comes_back(notion: Polled, restarted: bool) -> None:
    [task_id] = await notion.sent("Купить хлеб")
    page_id = await delete_in_notion(notion, task_id)
    await notion.poll()
    assert (await notion.task(task_id)).archived_at is not None
    if restarted:
        notion.sync = notion.worker()
    fake(notion).requests.clear()

    await restore(notion, page_id)
    assert await notion.poll() == 1

    task = await notion.task(task_id)
    assert (task.archived_at, task.notion_page_id) == (None, page_id)
    log = (await notion.logs())[-1]
    assert (log.action, log.origin, log.entity_id) == ("undo", "notion", task_id)
    await settle_down(notion)
    assert (await notion.task(task_id)).archived_at is None
    assert await count(notion) == 1
    assert fake(notion).made("PATCH") == []


@pytest.mark.parametrize("restarted", [False, True])
async def test_a_task_deleted_in_the_bot_comes_back(notion: Polled, restarted: bool) -> None:
    [task_id] = await notion.sent("Купить хлеб")
    page_id = await notion.page_id(task_id)
    await notion.remove(task_id)
    await notion.later(1)
    assert fake(notion).trashed(page_id)
    if restarted:
        notion.sync = notion.worker()

    await restore(notion, page_id)
    await notion.poll()

    assert (await notion.task(task_id)).archived_at is None
    await settle_down(notion)
    assert not fake(notion).trashed(page_id)
    assert fake(notion).trash_requests() == [True]
    assert await count(notion) == 1


async def test_a_task_whose_creation_was_undone_comes_back(world: Polled) -> None:  # noqa: F811
    [task_id] = await world.sent("Купить хлеб")
    page_id = await world.page_id(task_id)
    await undo_last(world, task_id)
    await world.later(1)

    await restore(world, page_id)
    await world.poll()

    assert (await world.task(task_id)).archived_at is None
    await settle_down(world)
    assert not fake(world).trashed(page_id)


async def test_what_was_edited_after_the_return_is_applied(world: Polled) -> None:  # noqa: F811
    [task_id] = await world.sent("Купить хлеб")
    page_id = await delete_in_notion(world, task_id)
    await world.poll()

    await restore(world, page_id)
    await world.edit(task_id, Название=title("Купить молоко"))
    await world.poll()

    task = await world.task(task_id)
    assert (task.title, task.archived_at) == ("Купить молоко", None)


async def test_an_edit_made_just_before_the_deletion_is_applied(
    world: Polled,  # noqa: F811
) -> None:
    [task_id] = await world.sent("Купить хлеб")
    await world.edit(task_id, Название=title("Купить молоко"))
    page_id = await delete_in_notion(world, task_id)
    await world.poll()
    assert (await world.task(task_id)).title == "Купить хлеб"

    await restore(world, page_id)
    await world.poll()

    assert (await world.task(task_id)).title == "Купить молоко"


async def test_the_reminder_comes_back_too(world: Polled) -> None:  # noqa: F811
    task_id = await world.add(due_at=DUE, due_has_time=True)
    await world.later(1)
    await world.poll()
    page_id = await delete_in_notion(world, task_id)
    await world.poll()
    async with world.uow() as uow:
        assert await uow.reminders.due_ids(DUE) == []

    await restore(world, page_id)
    await world.poll()

    async with world.uow() as uow:
        assert len(await uow.reminders.due_ids(DUE)) == 1


async def test_deleting_and_returning_go_on_and_on(notion: Polled) -> None:
    [task_id] = await notion.sent("Купить хлеб")
    page_id = await notion.page_id(task_id)
    for by_bot in (True, False, True, False):
        if by_bot:
            await notion.remove(task_id)
            await notion.later(1)
        else:
            fake(notion).trash(page_id)
        await notion.poll()
        assert (await notion.task(task_id)).archived_at is not None
        assert fake(notion).trashed(page_id)

        await restore(notion, page_id)
        await notion.poll()
        assert (await notion.task(task_id)).archived_at is None
        assert not fake(notion).trashed(page_id)

    await settle_down(notion)
    assert await count(notion) == 1


# --- what does not bring it back -----------------------------------------------------------------


async def test_a_task_deleted_long_ago_whose_page_was_in_no_trash_stays(
    world: Polled,  # noqa: F811
) -> None:
    """Before F-52 the pages of deleted tasks stayed where they were."""
    [task_id] = await world.sent("Купить хлеб")
    async with world.uow() as uow:
        task = await uow.tasks.get_active(task_id)
        assert task is not None
        before = await uow.snapshot(task)
        task.archived_at = world.clock.now()
        await uow.record("delete_task", task, before=before)
        await uow.outbox.delete([row.id for row in await uow.outbox.rows("task", task_id)])
        await uow.commit()

    await world.poll()
    world.clock.at += timedelta(seconds=120)
    await world.edit(task_id, Название=title("Купить молоко"))
    await world.poll()
    await world.poll()

    assert (await world.task(task_id)).archived_at is not None


async def test_a_page_shown_by_a_late_query_brings_nothing_back(world: Polled) -> None:  # noqa: F811
    [task_id] = await world.sent("Купить хлеб")
    page_id = await world.page_id(task_id)
    await world.remove(task_id)
    await world.later(1)

    def lagging(request: httpx.Request) -> None:
        # The search is behind: it still shows the page.
        in_query = request.url.path.endswith("/query")
        fake(world).made_pages[page_id]["trashed"] = not in_query

    fake(world).watch = lagging
    await world.poll()

    assert (await world.task(task_id)).archived_at is not None


async def test_a_page_in_the_trash_brings_nothing_back(world: Polled) -> None:  # noqa: F811
    [task_id] = await world.sent("Купить хлеб")
    await delete_in_notion(world, task_id)

    for _ in range(4):
        await world.poll()

    assert (await world.task(task_id)).archived_at is not None


# --- changes not sent before the deletion --------------------------------------------------------


@pytest.mark.parametrize("restarted", [False, True])
async def test_a_change_not_sent_before_the_deletion_is_sent_after_the_return(
    notion: Polled, restarted: bool
) -> None:
    [task_id] = await notion.sent("Хлеб")
    await notion.change(task_id, title="Батон", priority=TaskPriority.HIGH)
    notion.clock.at += timedelta(seconds=120)
    page_id = await delete_in_notion(notion, task_id)
    await notion.poll()
    assert await notion.rows() == []
    if restarted:
        notion.sync = notion.worker()

    await restore(notion, page_id)
    await notion.poll()

    task = await notion.task(task_id)
    assert (task.title, task.priority, task.archived_at) == ("Батон", TaskPriority.HIGH, None)
    fake(notion).requests.clear()
    await settle_down(notion)
    page = await notion.page(task_id)
    assert (shown(page, "Название"), shown(page, "Приоритет")) == ("Батон", "Высокий")
    assert [set(sent) for _, sent in fake(notion).writes()] == [{"Название", "Приоритет"}]


async def test_a_later_edit_wins_over_a_change_not_sent_before_the_deletion(
    world: Polled,  # noqa: F811
) -> None:
    [task_id] = await world.sent("Хлеб")
    await world.change(task_id, title="Батон", priority=TaskPriority.HIGH)
    world.clock.at += timedelta(seconds=120)
    page_id = await delete_in_notion(world, task_id)
    await world.poll()

    await restore(world, page_id)
    await world.edit(task_id, Название=title("Молоко"))
    await world.poll()
    await settle_down(world)

    task = await world.task(task_id)
    assert (task.title, task.priority) == ("Молоко", TaskPriority.HIGH)
    page = await world.page(task_id)
    assert (shown(page, "Название"), shown(page, "Приоритет")) == ("Молоко", "Высокий")


async def test_a_change_waits_through_two_deletions(world: Polled) -> None:  # noqa: F811
    [task_id] = await world.sent("Хлеб")
    await world.change(task_id, title="Батон")
    world.clock.at += timedelta(seconds=120)
    page_id = await world.page_id(task_id)
    for _ in range(2):
        fake(world).trash(page_id)
        await world.poll()
        assert (await world.task(task_id)).archived_at is not None
        await restore(world, page_id)
        await world.poll()
        assert (await world.task(task_id)).archived_at is None

    await settle_down(world)

    assert (await world.task(task_id)).title == "Батон"
    assert shown(await world.page(task_id), "Название") == "Батон"


async def test_a_refused_value_does_not_move_a_returned_page_to_the_trash(
    world: Polled,  # noqa: F811
) -> None:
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
    assert fake(world).trashed(page_id) and await world.rows()

    refused[0] = False
    world.sync = world.worker()  # it no longer remembers which properties were refused
    await restore(world, page_id)
    await world.later()
    assert not fake(world).trashed(page_id)
    await world.poll()
    await world.later(2 * 24 * 3600)

    assert (await world.task(task_id)).archived_at is None
    assert not fake(world).trashed(page_id)
    assert shown(await world.page(task_id), "Описание") == "подробности"
    assert await world.rows() == []


# --- the answer to the move was lost -------------------------------------------------------------


@pytest.mark.parametrize("restarted", [False, True])
async def test_a_page_returned_after_a_lost_answer_is_not_moved_again(
    notion: Polled, restarted: bool
) -> None:
    [task_id] = await notion.sent("Купить хлеб")
    page_id = await notion.page_id(task_id)
    await notion.change(task_id, priority=TaskPriority.HIGH)
    await notion.later(1)
    await notion.remove(task_id)
    fake(notion).fail("PATCH", "/v1/pages", error=httpx.ReadTimeout, after=True)
    await notion.later(1)
    assert fake(notion).trashed(page_id)
    if restarted:
        notion.sync = notion.worker()

    await restore(notion, page_id)
    await notion.later()

    assert not fake(notion).trashed(page_id)
    assert (await notion.task(task_id)).archived_at is None
    await settle_down(notion)
    assert not fake(notion).trashed(page_id)
    assert (await notion.task(task_id)).archived_at is None
    assert fake(notion).trash_requests().count(True) == 1


async def test_a_move_that_was_not_carried_out_is_repeated(notion: Polled) -> None:
    [task_id] = await notion.sent("Купить хлеб")
    page_id = await notion.page_id(task_id)
    await notion.remove(task_id)
    fake(notion).fail("PATCH", "/v1/pages", error=httpx.ReadTimeout)
    await notion.later(1)
    assert not fake(notion).trashed(page_id)

    await notion.later()

    assert fake(notion).trashed(page_id)
    assert (await notion.task(task_id)).archived_at is not None
    assert await notion.rows() == []


async def test_an_edit_of_the_bot_itself_is_no_return(world: Polled) -> None:  # noqa: F811
    world.edits.__class__ = SignedNotion
    [task_id] = await world.sent("Купить хлеб")
    page_id = await world.page_id(task_id)
    await world.change(task_id, priority=TaskPriority.HIGH)
    await world.remove(task_id)
    for _ in range(2):
        # The change is taken, the move is not, and its answer is lost.
        def watch(request: httpx.Request) -> None:
            if b'"in_trash"' in request.content:
                fake(world).fail("PATCH", request.url.path, error=httpx.ReadTimeout)

        fake(world).watch = watch
        await world.later(120)
        fake(world).watch = None
        world.sync = world.worker()

    await world.later()

    assert fake(world).trashed(page_id)
    assert (await world.task(task_id)).archived_at is not None


async def test_an_edit_during_an_outage_does_not_cancel_the_deletion(notion: Polled) -> None:
    """Notion has said that it did not take the move: the page was in no trash."""
    [task_id] = await notion.sent("Купить хлеб")
    page_id = await notion.page_id(task_id)
    await notion.remove(task_id)
    fake(notion).fail("PATCH", "/v1/pages", status=429, times=3)
    await notion.later(1)
    notion.clock.at += timedelta(seconds=120)
    await notion.edit(task_id, Описание=rich("заметка"), Приоритет=choice("Низкий"))

    await notion.later()

    assert fake(notion).trashed(page_id)
    assert (await notion.task(task_id)).archived_at is not None
