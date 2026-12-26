"""F-52: the bot stopped in the middle of a move to the trash, so that nothing is noted of it.

The page shows an edit later than the deletion; whose it is tells whether the owner has
returned the page (ADR-032).
"""

import asyncio
from datetime import timedelta

import httpx
import pytest

from app.db.models import TaskPriority
from tests.test_notion_conflicts import factory, fake, migrated, world  # noqa: F401 - fixtures
from tests.test_notion_poll import Polled
from tests.test_notion_restored import SignedNotion


async def stopped_in_the_move(world: Polled, *, carried_out: bool) -> tuple[int, str]:  # noqa: F811
    """A task changed and deleted in the bot; the bot was stopped before Notion answered."""
    world.edits.__class__ = SignedNotion
    [task_id] = await world.sent("Купить хлеб")
    await world.change(task_id, priority=TaskPriority.HIGH)
    await world.remove(task_id)
    page_id = await world.page_id(task_id)

    def watch(request: httpx.Request) -> None:
        if b'"in_trash"' in request.content:
            if carried_out:
                fake(world).trash(page_id)
            raise asyncio.CancelledError

    fake(world).watch = watch
    with pytest.raises(asyncio.CancelledError):
        await world.later(120)
    fake(world).watch = None
    world.sync = world.worker()
    return task_id, page_id


async def test_the_edit_of_the_bot_is_no_return(world: Polled) -> None:  # noqa: F811
    task_id, page_id = await stopped_in_the_move(world, carried_out=False)
    assert not fake(world).trashed(page_id)

    await world.later()

    assert fake(world).trashed(page_id)
    assert (await world.task(task_id)).archived_at is not None
    assert await world.rows() == []


async def test_the_owner_has_returned_the_page(world: Polled) -> None:  # noqa: F811
    task_id, page_id = await stopped_in_the_move(world, carried_out=True)
    world.clock.at += timedelta(seconds=120)
    fake(world).restore(page_id)

    await world.later()
    await world.later()
    await world.poll()

    assert not fake(world).trashed(page_id)
    assert (await world.task(task_id)).archived_at is None
    assert await world.rows() == []
