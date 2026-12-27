"""F-54: the weekly and monthly reports are also pages in the owner's Notion.

The report is sent to Telegram as before; the job only notes it, and the worker of the
synchronisation makes the page: under a page «Отчёты» on the parent page of the databases.
Notion is `tests/fake_notion_reports.py`; time is a clock that only the worker's sleep and
the test move.
"""

# ruff: noqa: RUF001 - Russian titles and texts.

import asyncio
import itertools
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from app.config import NOTION_QUEUE_IDLE_S
from app.db.models import Project, ProjectStatus, Task, UserSettings
from app.main import build, close
from app.notion.client import NotionClient
from app.notion.connect import NotionSetup
from app.scheduler.jobs import send_monthly_report, send_weekly_report
from app.services.clock import FixedClock
from app.services.notion.service import connect_notion
from app.services.notion.sync import NotionSync
from app.services.uow import UnitOfWork
from tests.fake_notion import PAGE_ID, TOKEN, secret_token
from tests.fake_notion_reports import ReportingNotion, lines
from tests.test_evening_briefing import change_settings
from tests.test_main import settings
from tests.test_reminders import local
from tests.test_search_tasks import add
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    FakeAI,
    Harness,
    migrated,
    owner_id,
    session_factory,
)
from tests.test_weekly_report import Factory, answer, created, done, project, silent

WEEK_END = "2026-03-08T19:00"  # a Sunday
MONTH_REPORT = "2026-03-01T09:00"
WEEK_TITLE = "Итоги недели · 1 марта — 8 марта 2026"
MONTH_TITLE = "Итоги месяца · февраль 2026"
CONCLUSION = "Неделя прошла <ровно> & спокойно."


class World:
    """The owner, a fake Notion and a worker on the same clock."""

    def __init__(self, factory: Factory) -> None:
        self.factory = factory
        self.clock = FixedClock(datetime(2026, 2, 20, 9, 0, tzinfo=UTC))
        self.fake = ReportingNotion(self.clock.now)
        self.http = self.fake.http()
        self.client = NotionClient(secret_token(), self.http, sleep=self.sleep)
        self.sync = self.worker()
        self.user_id = 0

    async def sleep(self, seconds: float) -> None:
        self.clock.at += timedelta(seconds=seconds)

    def worker(self) -> NotionSync:
        """A new worker, as after a restart of the bot."""
        return NotionSync(
            self.factory, self.client, clock=self.clock, sleep=self.sleep, parent_page=PAGE_ID
        )

    async def connect(self) -> None:
        async with UnitOfWork(self.factory, self.user_id, clock=self.clock) as uow:
            outcome = await connect_notion(uow, NotionSetup(self.client, PAGE_ID))
            assert outcome.problem is None
            await uow.commit()
        self.fake.requests.clear()
        self.fake.times.clear()

    async def weekly(self, ai: FakeAI | None = None, moment: str = WEEK_END) -> str:
        """Run the job of the weekly report; the text Telegram got."""
        return await self._report(send_weekly_report, ai, moment)

    async def monthly(self, ai: FakeAI | None = None, moment: str = MONTH_REPORT) -> str:
        return await self._report(send_monthly_report, ai, moment)

    async def _report(self, job: Any, ai: FakeAI | None, moment: str) -> str:
        ai = ai or silent()
        harness = Harness(self.factory, ai)
        self.clock.at = local(moment)
        await job(harness.bot, self.factory, self.user_id, ai=ai, clock=self.clock)
        [message] = harness.sent()
        return str(message.text)

    async def later(self, seconds: float = 3600) -> int:
        """Let the time pass and send the reports once."""
        self.clock.at += timedelta(seconds=seconds)
        return await self.sync.send_reports()


async def make_world(factory: Factory, *, connected: bool = True) -> World:
    world = World(factory)
    world.user_id = await owner_id(factory)
    if connected:
        await world.connect()
    return world


@pytest.fixture
async def world(session_factory: Factory) -> AsyncIterator[World]:  # noqa: F811
    made = await make_world(session_factory)
    yield made
    await made.http.aclose()


async def some_week(factory: Factory) -> None:
    school = await project(factory, "Школа <№1>")
    await done(factory, "Урок", category="Teaching", projects=[school])
    await done(factory, "Тетради", category="Teaching")
    await done(factory, "Хлеб", category="Personal")
    old = await add(factory, "Старый долг", due="2026-03-05")
    await created(factory, old, "2026-01-07T12:00")


# --- the pages --------------------------------------------------------------------------------


async def test_weekly_report_becomes_a_page(world: World) -> None:
    await some_week(world.factory)

    text = await world.weekly(answer(CONCLUSION))
    made = await world.sync.send_reports()

    assert "Сделано: 3" in text and made == 1
    [root] = world.fake.reports_pages()
    [page] = world.fake.under(root["id"])
    assert page["title"] == WEEK_TITLE
    assert lines(page) == [
        "Сделано: 3",
        "По категориям",
        "Teaching — 2",
        "Personal — 1",
        "По проектам",
        "Школа <№1> — 1",
        "Просрочено: 1",
        "Висят дольше всего",
        "Старый долг — 60 дн.",
        "Вывод",
        CONCLUSION,
    ]
    kinds = [block["type"] for block in page["children"]]
    assert kinds[2] == kinds[5] == kinds[8] == "bulleted_list_item"
    assert kinds[-1] == "paragraph"


async def test_monthly_report_becomes_a_page_next_to_the_weekly_one(world: World) -> None:
    await done(world.factory, "Урок", "2026-02-10T12:00", category="Teaching")

    await world.monthly()
    await world.later(0)
    await world.weekly()
    await world.later(0)

    [first, second] = world.fake.reports()
    assert [first["title"], second["title"]] == [MONTH_TITLE, WEEK_TITLE]
    assert lines(first)[:3] == ["Сделано: 1", "По категориям", "Teaching — 1"]
    assert len(world.fake.reports_pages()) == 1
    async with world.factory() as session:
        row = await session.get(UserSettings, world.user_id)
        assert row is not None
        assert row.notion_reports_page_id == world.fake.reports_pages()[0]["id"]


async def test_week_over_the_new_year_names_both_years(world: World) -> None:
    await world.weekly(moment="2027-01-03T19:00")
    await world.later(0)

    [page] = world.fake.reports()
    assert page["title"] == "Итоги недели · 27 декабря 2026 — 3 января 2027"


async def test_empty_period_is_a_page_too(world: World) -> None:
    await world.weekly()
    await world.later(0)

    [page] = world.fake.reports()
    assert lines(page) == ["За неделю ничего не сделано, и открытых задач нет."]


async def test_page_comes_without_the_conclusion_if_the_model_is_down(world: World) -> None:
    await done(world.factory, "Урок")

    await world.monthly(moment="2026-04-01T09:00")
    await world.later(0)

    [page] = world.fake.reports()
    assert "Вывод" not in lines(page) and lines(page)[0] == "Сделано: 1"


async def test_running_worker_makes_the_page(world: World) -> None:
    async def sleep(seconds: float) -> None:
        if seconds == NOTION_QUEUE_IDLE_S:
            raise asyncio.CancelledError
        await world.sleep(seconds)

    await world.weekly()
    sync = NotionSync(
        world.factory, world.client, clock=world.clock, sleep=sleep, parent_page=PAGE_ID
    )

    with pytest.raises(asyncio.CancelledError):
        await sync.run()

    assert [page["title"] for page in world.fake.reports()] == [WEEK_TITLE]


async def test_application_makes_the_pages_on_the_parent_page(
    world: World, monkeypatch: pytest.MonkeyPatch, database_url: str
) -> None:
    await world.weekly()
    http = world.fake.http()
    monkeypatch.setattr("app.main.httpx.AsyncClient", lambda *args, **kwargs: http)
    components = build(
        settings(notion_token=TOKEN, notion_parent_page_id=PAGE_ID, database_url=database_url)
    )
    try:
        assert components.sync is not None
        await components.sync.send_reports()
    finally:
        await close(components)

    assert [page["title"] for page in world.fake.reports()] == [WEEK_TITLE]


async def test_poll_takes_no_report_for_a_task(world: World) -> None:
    await done(world.factory, "Урок")
    await world.weekly()
    await world.sync.run_once()
    await world.later(0)
    async with world.factory() as session:
        before = (await session.scalars(select(Task.id))).all()

    world.clock.at += timedelta(seconds=200)
    await world.sync.poll()

    assert len(world.fake.reports()) == 1
    async with world.factory() as session:
        assert (await session.scalars(select(Task.id))).all() == before
        assert (await session.scalars(select(Project))).all() == []


async def test_long_report_stays_within_the_limits_of_notion(world: World) -> None:
    async with world.factory() as session:
        projects = [
            Project(user_id=world.user_id, name=f"П{n} " + "😀" * 1500, status=ProjectStatus.ACTIVE)
            for n in range(150)
        ]
        session.add_all(projects)
        await session.commit()
        ids = [each.id for each in projects]
    await done(world.factory, "Дело", projects=ids)
    for number in range(3):
        await add(world.factory, f"Ждёт {number} " + "я" * 5000)

    await world.weekly(answer("вывод 😀 " * 3000))
    await world.later(0)

    [page] = world.fake.reports()
    assert len(page["children"]) <= 100
    assert len(world.fake.creations()) == 2  # «Отчёты» and the report, each in one request
    content = lines(page)
    projects_shown = [line for line in content if line.startswith("П")]
    more = [line for line in content if line.startswith("… и ещё ")]
    assert 0 < len(projects_shown) < 150 and more
    assert content[-2] == "Вывод" and content[-1].startswith("вывод 😀 вывод")


# --- Telegram comes first ---------------------------------------------------------------------


async def test_report_job_asks_nothing_of_notion(world: World) -> None:
    await done(world.factory, "Урок")

    assert "Сделано: 1" in await world.weekly()

    assert world.fake.requests == []


async def test_without_notion_the_report_still_comes(
    session_factory: Factory,  # noqa: F811
) -> None:
    world = await make_world(session_factory, connected=False)
    await done(world.factory, "Урок")

    assert "Сделано: 1" in await world.weekly()
    assert await world.later() == 0
    assert world.fake.requests == []

    # What was reported before the connection goes there after it, like the tasks.
    await world.connect()
    await world.later()
    assert [page["title"] for page in world.fake.reports()] == [WEEK_TITLE]
    await world.http.aclose()


async def test_report_comes_if_noting_it_for_notion_fails(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("app.services.notion.reports.queue_report", broken)
    await done(world.factory, "Урок")

    assert "Сделано: 1" in await world.weekly()


async def test_switched_off_report_has_no_page(world: World) -> None:
    await change_settings(world.factory, weekly_report_enabled=False)
    harness = Harness(world.factory, silent())
    world.clock.at = local(WEEK_END)

    # The wait ends at once: the hour of retries passes on the first check.
    async def sleep(seconds: float) -> None:
        world.clock.at += timedelta(days=2)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.scheduler.jobs.sleep", sleep)
        await send_weekly_report(
            harness.bot, world.factory, world.user_id, ai=None, clock=world.clock
        )
    await world.later()

    assert harness.sent() == [] and world.fake.creations() == []


async def test_notion_outage_only_delays_the_page(world: World) -> None:
    world.fake.fail("GET", "/v1/", status=503, times=10**6)
    world.fake.fail("POST", "/v1/", status=503, times=10**6)
    await done(world.factory, "Урок")

    assert "Сделано: 1" in await world.weekly()
    for _ in range(5):
        assert await world.later() == 0

    world.fake.failures.clear()
    await world.later()
    assert [page["title"] for page in world.fake.reports()] == [WEEK_TITLE]


async def test_refused_page_is_tried_less_and_less_often(world: World) -> None:
    world.fake.fail("POST", "/v1/pages", status=400, times=10**6)
    await world.weekly()

    await world.later(0)
    asked = len(world.fake.requests)
    assert await world.later(1) == 0
    assert len(world.fake.requests) == asked  # not at once

    for _ in range(40):
        await world.later()
    assert 3 < len(world.fake.made("POST", "/v1/pages")) < 30

    world.fake.failures.clear()
    await world.later(2 * 24 * 3600)
    assert [page["title"] for page in world.fake.reports()] == [WEEK_TITLE]


async def test_paused_sync_makes_no_pages(world: World) -> None:
    properties = world.fake.properties("Задачи")
    properties["Срок"] = properties.pop("Дедлайн") | {"name": "Срок"}
    await world.sync.poll()  # sees the changed field
    world.fake.requests.clear()

    assert "Итоги недели" in await world.weekly()
    assert await world.later() == 0
    assert world.fake.requests == []

    properties["Дедлайн"] = properties.pop("Срок") | {"name": "Дедлайн"}
    await world.sync.poll()
    await world.later()
    assert [page["title"] for page in world.fake.reports()] == [WEEK_TITLE]


# --- one page for one report ------------------------------------------------------------------


@pytest.mark.parametrize("lost", ["Отчёты", "Итоги недели"])
async def test_lost_answer_makes_no_second_page(world: World, lost: str) -> None:
    world.fake.lose = lost
    await world.weekly()

    await world.later(0)
    await world.later()
    await world.later()

    assert len(world.fake.reports_pages()) == 1
    assert [page["title"] for page in world.fake.reports()] == [WEEK_TITLE]
    assert len(world.fake.creations()) == 2


async def test_restart_and_a_repeated_run_make_no_second_page(world: World) -> None:
    await world.weekly()
    await world.later(0)

    world.sync = world.worker()
    await world.weekly()  # the same week is reported again
    await world.later()
    await world.later()

    assert len(world.fake.reports()) == 1


async def test_restart_between_the_lost_answer_and_the_retry(world: World) -> None:
    world.fake.lose = "Итоги недели"
    await world.weekly()
    await world.later(0)

    world.sync = world.worker()
    await world.weekly()
    await world.later()

    assert len(world.fake.reports()) == 1


async def test_reports_page_in_the_trash_is_made_anew(world: World) -> None:
    await world.monthly()
    await world.later(0)
    [old] = world.fake.reports_pages()
    world.fake.bin(old["id"])

    await world.weekly()
    await world.later(0)

    [new] = world.fake.reports_pages()
    assert new["id"] != old["id"]
    assert [page["title"] for page in world.fake.reports()] == [WEEK_TITLE]


async def test_requests_are_paced_and_logs_name_no_task(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    await add(world.factory, "Тайное дело")
    await world.weekly()
    caplog.set_level(logging.DEBUG)
    world.fake.fail("POST", "/v1/pages", status=400)

    await world.later(0)
    await world.later()

    assert len(world.fake.reports()) == 1
    times = world.fake.times
    assert all(b - a >= timedelta(seconds=0.34) for a, b in itertools.pairwise(times))
    own = [r.getMessage() for r in caplog.records if r.name.startswith("app")]
    assert own and not any("Тайное" in message for message in own)
