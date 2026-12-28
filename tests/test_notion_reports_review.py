"""Review of F-54: what the pages of the reports keep, hurry and hold back."""

from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest

from app.db.models import PendingAction
from app.notion.connect import NotionSetup
from app.services.notion.service import connect_notion
from tests.fake_notion import PAGE_ID
from tests.fake_notion_reports import lines
from tests.test_notion_reports import CONCLUSION, WEEK_TITLE, World, some_week
from tests.test_notion_reports import world as reports_world
from tests.test_search_tasks import add
from tests.test_text_message import migrated, session_factory
from tests.test_weekly_report import answer, done

__all__ = ["migrated", "reports_world", "session_factory"]  # fixtures of other tests


@pytest.fixture
async def world(reports_world: World) -> AsyncIterator[World]:
    yield reports_world


async def kept(world: World) -> PendingAction:
    """The one report the bot remembers."""
    async with world.sync._uow(world.user_id) as uow:
        [row] = await uow.pending.of_tool("notion_report")
        uow.session.expunge(row)
    return row


async def test_no_text_of_a_task_is_kept_after_the_page_is_made(world: World) -> None:
    await some_week(world.factory)
    await world.weekly(answer(CONCLUSION))
    before = str((await kept(world)).arguments)
    assert "Старый долг" in before and CONCLUSION in before

    await world.later(0)

    [page] = world.fake.reports()
    row = await kept(world)
    assert row.resolved_at is not None
    assert row.arguments == {
        "kind": "weekly",
        "first_day": "2026-03-01",
        "last_day": "2026-03-08",
        "attempts": 1,
        "page_id": page["id"],
    }


async def test_checking_notion_hurries_a_report_put_off(world: World) -> None:
    world.fake.fail("POST", "/v1/pages", status=400, times=10**6)
    await world.weekly()
    for _ in range(20):
        await world.later(6 * 3600)
    assert (await kept(world)).expires_at - world.clock.now() > timedelta(hours=2)
    world.fake.failures.clear()
    assert await world.later(120) == 0

    async with world.sync._uow(world.user_id) as uow:
        outcome = await connect_notion(uow, NotionSetup(world.client, PAGE_ID))
        assert outcome.problem is None
        await uow.commit()

    assert await world.later(61) == 1
    assert [page["title"] for page in world.fake.reports()] == [WEEK_TITLE]


async def test_the_wait_notion_asks_for_holds_the_queue_too(world: World) -> None:
    await world.weekly()
    await add(world.factory, "Купить хлеб")
    limited: dict[str, Any] = {"status": 429, "retry_after": "1800"}
    world.fake.fail("POST", "/v1/pages", times=10, **limited)
    await world.later(0)
    world.fake.failures.clear()
    world.fake.requests.clear()

    world.clock.at += timedelta(seconds=1500)
    await world.sync.run_once()
    await world.sync.poll()
    assert await world.sync.send_reports() == 0
    assert world.fake.requests == []

    world.clock.at += timedelta(seconds=400)
    await world.sync.run_once()
    assert await world.sync.send_reports() == 1
    assert len(world.fake.of("Задачи")) == 1


@pytest.mark.parametrize("tried", [False, True])
async def test_a_repeated_run_renews_the_figures_until_the_first_attempt(
    world: World, tried: bool
) -> None:
    await done(world.factory, "Урок")
    await world.weekly()
    if tried:  # a page may exist already, so it stays the same report
        world.fake.fail("POST", "/v1/pages", status=400)
        await world.later(0)
    await done(world.factory, "Тетради")

    assert "Сделано: 2" in await world.weekly()
    await world.later()

    [page] = world.fake.reports()
    assert lines(page)[0] == ("Сделано: 1" if tried else "Сделано: 2")
