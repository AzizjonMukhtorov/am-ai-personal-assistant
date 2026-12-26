"""F-50: the queue of outgoing changes — from `notion_outbox` to the owner's Notion.

Notion is `tests/fake_notion_pages.py`; time is a clock that only the worker's sleep and
the test move, so nothing here really waits.
"""

# ruff: noqa: RUF001 - Russian property names and select values.

import asyncio
import itertools
import json
import logging
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import (
    Category,
    NotionOutbox,
    Project,
    Task,
    TaskStatus,
    UserSettings,
)
from app.db.session import create_engine, create_session_factory
from app.main import build, close, start_sync
from app.notion.client import NotionClient
from app.notion.connect import NotionSetup
from app.services.clock import FixedClock
from app.services.notion.service import connect_notion
from app.services.notion.sync import NotionSync
from app.services.pending.service import confirm_pending
from app.services.tasks.schemas import CreateTaskData, UpdateTaskData
from app.services.tasks.service import (
    complete_task,
    create_task,
    delete_task,
    update_task,
)
from app.services.undo.service import undo
from app.services.uow import UnitOfWork
from app.services.users import get_or_create_user
from tests.fake_notion import PAGE_ID, TOKEN, secret_token
from tests.fake_notion_pages import PagedNotion
from tests.fake_notion_trash import TrashingNotion
from tests.test_main import settings

ROOT = Path(__file__).resolve().parent.parent
START = datetime(2026, 3, 1, 9, 30, 12, 345000, tzinfo=UTC)
DUE = datetime(2026, 3, 6, 10, 0, tzinfo=UTC)

Factory = async_sessionmaker[AsyncSession]


@pytest.fixture
def migrated(database_url: str) -> Iterator[str]:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(config, "head")
    yield database_url


@pytest.fixture
async def factory(migrated: str) -> AsyncIterator[Factory]:
    engine = create_engine(migrated)
    try:
        yield create_session_factory(engine)
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "TRUNCATE users, tasks, projects, task_projects, reminders, action_log, "
                    "pending_actions, notion_outbox RESTART IDENTITY CASCADE"
                )
            )
    finally:
        await engine.dispose()


class World:
    """One owner with a connected (or not) Notion and a worker on a clock of its own."""

    def __init__(self, factory: Factory) -> None:
        self.factory = factory
        self.clock = FixedClock(START)
        self.fake = PagedNotion(self.clock.now)
        self.http = self.fake.http()
        self.slept: list[float] = []
        self.client = NotionClient(secret_token(), self.http, sleep=self.sleep)
        self.sync = self.worker()
        self.user_id = 0

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.clock.at += timedelta(seconds=seconds)

    def worker(self) -> NotionSync:
        """A new worker, as after a restart of the bot."""
        return NotionSync(self.factory, self.client, clock=self.clock, sleep=self.sleep)

    async def connect(self) -> None:
        async with self.uow() as uow:
            outcome = await connect_notion(uow, NotionSetup(self.client, PAGE_ID))
            assert outcome.problem is None
            await uow.commit()
        self.fake.requests.clear()
        self.fake.times.clear()

    def uow(self) -> UnitOfWork:
        return UnitOfWork(self.factory, self.user_id, clock=self.clock)

    async def later(self, seconds: float = 3600) -> None:
        """Let the time pass and run the queue once."""
        self.clock.at += timedelta(seconds=seconds)
        await self.sync.run_once()

    async def category(self, name: str = "Personal") -> int:
        async with self.factory() as session:
            found = await session.scalar(select(Category.id).where(Category.name == name))
        assert found is not None
        return found

    async def add(self, title: str = "Купить хлеб", **fields: Any) -> int:
        fields.setdefault("category_id", await self.category())
        async with self.uow() as uow:
            result = await create_task(uow, CreateTaskData(title=title, **fields))
            await uow.commit()
        return result.entity_ids[0]

    async def change(self, task_id: int, **changes: Any) -> int:
        async with self.uow() as uow:
            result = await update_task(uow, task_id, UpdateTaskData(**changes))
            await uow.commit()
        assert result.action_log_id is not None
        return result.action_log_id

    async def done(self, task_id: int) -> int:
        async with self.uow() as uow:
            result = await complete_task(uow, task_id)
            await uow.commit()
        assert result.action_log_id is not None
        return result.action_log_id

    async def remove(self, task_id: int) -> None:
        async with self.uow() as uow:
            pending = await delete_task(uow, task_id)
            await confirm_pending(uow, pending.id)
            await uow.commit()

    async def add_project(self, name: str = "Юпитер") -> int:
        async with self.uow() as uow:
            project = Project(name=name)
            uow.projects.add(project)
            await uow.record("create_project", project, before=None)
            await uow.commit()
        return project.id

    async def rows(self) -> list[NotionOutbox]:
        async with self.factory() as session:
            found = await session.scalars(select(NotionOutbox).order_by(NotionOutbox.id))
            return list(found)

    async def task(self, task_id: int) -> Task:
        async with self.factory() as session:
            found = await session.get(Task, task_id)
        assert found is not None
        return found

    async def project(self, project_id: int) -> Project:
        async with self.factory() as session:
            found = await session.get(Project, project_id)
        assert found is not None
        return found

    async def page(self, task_id: int) -> dict[str, Any]:
        page_id = (await self.task(task_id)).notion_page_id
        assert page_id is not None
        properties: dict[str, Any] = self.fake.made_pages[page_id]["properties"]
        return properties


async def make_world(factory: Factory, *, connected: bool = True) -> World:
    world = World(factory)
    async with factory() as session:
        world.user_id = (await get_or_create_user(session, telegram_id=1)).id
    if connected:
        await world.connect()
    return world


@pytest.fixture
async def world(factory: Factory) -> AsyncIterator[World]:
    made = await make_world(factory)
    yield made
    await made.http.aclose()


def title_of(properties: dict[str, Any]) -> str:
    return "".join(part["text"]["content"] for part in properties["Название"]["title"])


def titles(world: World) -> list[str]:
    return [title_of(page["properties"]) for page in world.fake.of("Задачи")]


def linked(properties: dict[str, Any]) -> list[str]:
    return [link["id"] for link in properties["Проекты"]["relation"]]


# --- The ordinary way -------------------------------------------------------------------------


async def test_new_task_becomes_a_page_and_leaves_the_queue(world: World) -> None:
    task_id = await world.add("Купить хлеб", due_at=DUE, due_has_time=True)
    updated_at = (await world.task(task_id)).updated_at

    await world.sync.run_once()

    properties = await world.page(task_id)
    assert title_of(properties) == "Купить хлеб"
    assert properties["Статус"] == {"select": {"name": "К выполнению"}}
    assert properties["Категория"] == {"select": {"name": "Personal"}}
    assert properties["Дедлайн"] == {"date": {"start": "2026-03-06T15:00:00+05:00"}}
    assert properties["Создана"]["date"]["start"].startswith("2026-03-01T14:30:12")
    assert len(world.fake.of("Задачи")) == 1
    assert await world.rows() == []
    # Writing the page ID is not an edit by the owner.
    assert (await world.task(task_id)).updated_at == updated_at


async def test_nothing_to_send_means_no_requests(world: World) -> None:
    await world.sync.run_once()

    assert world.fake.requests == []


async def test_no_more_than_about_three_requests_a_second(world: World) -> None:
    count = 12
    for number in range(count):
        await world.add(f"Задача {number}")

    await world.sync.run_once()

    times = world.fake.times
    assert len(world.fake.of("Задачи")) == count
    assert len(times) >= count
    gaps = [(b - a).total_seconds() for a, b in itertools.pairwise(times)]
    assert min(gaps) >= 0.33
    assert (times[-1] - times[0]).total_seconds() <= len(times) * 0.5


# --- Only what changed ------------------------------------------------------------------------


async def test_status_change_sends_only_its_fields_and_keeps_the_end_of_a_range(
    world: World,
) -> None:
    task_id = await world.add(due_at=DUE)
    await world.sync.run_once()
    (await world.page(task_id))["Дедлайн"] = {"date": {"start": "2026-03-06", "end": "2026-03-09"}}
    world.fake.requests.clear()

    await world.done(task_id)
    await world.later(1)

    [(method, sent)] = world.fake.writes()
    assert method == "PATCH"
    assert set(sent) == {"Статус", "Выполнена"}
    assert (await world.page(task_id))["Дедлайн"]["date"]["end"] == "2026-03-09"
    assert await world.rows() == []


async def test_moving_the_due_date_erases_the_end_of_the_range(world: World) -> None:
    task_id = await world.add(due_at=DUE, due_has_time=True)
    await world.sync.run_once()
    (await world.page(task_id))["Дедлайн"]["date"]["end"] = "2026-03-09"
    world.fake.requests.clear()

    await world.change(task_id, due_at=DUE + timedelta(days=1))
    await world.later(1)

    [(_, sent)] = world.fake.writes()
    assert sent == {"Дедлайн": {"date": {"start": "2026-03-07T15:00:00+05:00"}}}


async def test_undo_sends_the_restored_fields(world: World) -> None:
    task_id = await world.add()
    await world.sync.run_once()
    action = await world.done(task_id)
    await world.later(1)
    world.fake.requests.clear()

    async with world.uow() as uow:
        await undo(uow, action)
        await uow.commit()
    await world.later(1)

    [(_, sent)] = world.fake.writes()
    assert set(sent) == {"Статус", "Выполнена"}
    assert sent["Статус"] == {"select": {"name": "К выполнению"}}


async def test_change_of_nothing_notion_shows_makes_no_request(world: World) -> None:
    task_id = await world.add()
    await world.sync.run_once()
    world.fake.requests.clear()

    await world.change(task_id, title="Купить хлеб")
    await world.later(1)

    assert world.fake.writes() == []
    assert await world.rows() == []


# --- Projects ---------------------------------------------------------------------------------


async def test_project_is_sent_before_the_task_that_links_to_it(world: World) -> None:
    project_id = await world.add_project("Юпитер")
    task_id = await world.add(project_ids=[project_id])
    # The task must not rely on the order of the rows.
    async with world.factory() as session:
        await session.execute(
            text(
                "UPDATE notion_outbox SET next_attempt_at = next_attempt_at - interval '1 minute' "
                "WHERE entity_type = 'task'"
            )
        )
        await session.commit()

    await world.sync.run_once()

    project_page = (await world.project(project_id)).notion_page_id
    assert linked(await world.page(task_id)) == [project_page]
    assert len(world.fake.of("Проекты")) == 1
    assert await world.rows() == []


async def test_task_waits_while_its_project_cannot_be_created(world: World) -> None:
    project_id = await world.add_project()
    task_id = await world.add(project_ids=[project_id])
    world.fake.fail("POST", "/v1/pages", status=400)

    await world.sync.run_once()

    assert world.fake.of("Задачи") == []
    assert {row.entity_type for row in await world.rows()} == {"project", "task"}

    await world.later()
    assert linked(await world.page(task_id)) == [(await world.project(project_id)).notion_page_id]


@pytest.mark.parametrize("strangers", [1, 30])
async def test_links_to_unknown_pages_survive_a_change_of_projects(
    world: World, strangers: int
) -> None:
    first = await world.add_project("Юпитер")
    second = await world.add_project("Марс")
    task_id = await world.add(project_ids=[first])
    await world.sync.run_once()
    foreign = [{"id": f"11111111-0000-4000-8000-{n:012d}"} for n in range(strangers)]
    (await world.page(task_id))["Проекты"]["relation"].extend(foreign)
    world.fake.requests.clear()

    await world.change(task_id, project_ids=[second])
    await world.later(1)

    second_page = (await world.project(second)).notion_page_id
    assert sorted(linked(await world.page(task_id))) == sorted(
        [second_page, *(link["id"] for link in foreign)]
    )
    assert [set(sent) for _, sent in world.fake.writes()] == [{"Проекты"}]


# --- Order ------------------------------------------------------------------------------------


async def test_changes_of_one_task_arrive_in_order(world: World) -> None:
    task_id = await world.add("Первое")
    world.fake.fail("POST", "/v1/pages", status=500)
    await world.sync.run_once()

    await world.change(task_id, title="Второе")
    await world.change(task_id, title="Третье")
    await world.later()

    assert titles(world) == ["Третье"]
    assert await world.rows() == []


async def test_change_made_while_a_request_is_in_flight_is_sent_next(world: World) -> None:
    task_id = await world.add("Первое")
    fake = world.fake

    async def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/pages":
            await world.change(task_id, title="Второе")
        return fake._handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        world.client = NotionClient(secret_token(), http, sleep=world.sleep)
        world.sync = world.worker()
        await world.sync.run_once()
        await world.later(1)

    assert [method for method, _ in fake.writes()] == ["POST", "PATCH"]
    assert titles(world) == ["Второе"]
    assert await world.rows() == []


# --- Failures ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "failure",
    [{"status": 429}, {"status": 500}, {"status": 529}, {"error": httpx.ConnectError}],
)
async def test_failure_is_retried_with_a_growing_delay(
    world: World, failure: dict[str, Any]
) -> None:
    task_id = await world.add()
    world.fake.fail("POST", "/v1/pages", times=1000, **failure)

    delays: list[float] = []
    for _ in range(12):
        await world.sync.run_once()
        [row] = await world.rows()
        delays.append((row.next_attempt_at - world.clock.now()).total_seconds())
        assert row.last_error
        # Not a moment before it is due.
        made = len(world.fake.requests)
        world.clock.at += timedelta(seconds=delays[-1] - 1)
        await world.sync.run_once()
        assert len(world.fake.requests) == made
        world.clock.at += timedelta(seconds=2)

    assert delays[0] > 0
    assert delays[:4] == sorted(set(delays[:4]))  # strictly growing
    assert delays == sorted(delays)
    assert delays[-1] <= 3600
    assert (await world.rows())[0].attempts == 12

    world.fake.failures.clear()
    await world.later()
    assert len(world.fake.of("Задачи")) == 1
    assert (await world.task(task_id)).notion_page_id is not None
    assert await world.rows() == []


@pytest.mark.parametrize("status", [401, 500, 429])
async def test_an_outage_stops_the_pass_and_later_all_is_sent(world: World, status: int) -> None:
    for number in range(5):
        await world.add(f"Задача {number}")
    world.fake.fail("POST", "/v1/pages", status=status, times=1000)
    world.fake.fail("GET", "/v1/", status=status, times=1000)

    await world.sync.run_once()

    tried = [row for row in await world.rows() if row.attempts]
    assert len(tried) == 1

    world.fake.failures.clear()
    for _ in range(5):
        await world.later()
    assert len(world.fake.of("Задачи")) == 5
    assert await world.rows() == []


async def test_a_rejected_task_does_not_stop_the_others(world: World) -> None:
    await world.add("Первая")
    await world.add("Вторая")
    world.fake.fail("POST", "/v1/pages", status=400)

    await world.sync.run_once()

    assert titles(world) == ["Вторая"]
    assert len(await world.rows()) == 1


@pytest.mark.parametrize(
    "description",
    [
        "секрет " * 30_000,  # more than 100 parts of 2000: `MappingError`
        "中" * 190_000,  # fits the parts, but the request is over 500 KB
    ],
    ids=["mapping", "size"],
)
async def test_what_cannot_be_sent_is_logged_without_its_text_and_skipped(
    world: World, caplog: pytest.LogCaptureFixture, description: str
) -> None:
    broken = await world.add("Тайное название", description=description)
    await world.add("Обычная")

    with caplog.at_level(logging.DEBUG):
        await world.sync.run_once()

    assert titles(world) == ["Обычная"]
    assert all(len(r.content) <= 500_000 for r in world.fake.requests)
    [row] = await world.rows()
    assert (row.entity_id, row.attempts) == (broken, 1)
    assert row.last_error
    assert row.next_attempt_at > world.clock.now()
    errors = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert errors
    everything = caplog.text + row.last_error
    for private in ("секрет", "Тайное", "中", TOKEN):
        assert private not in everything


async def test_an_unreachable_notion_does_not_disturb_the_bot(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.fake.fail("POST", "/v1/", error=httpx.ConnectError, times=1000)
    world.fake.fail("GET", "/v1/", error=httpx.ConnectError, times=1000)
    task_id = await world.add("Тайное название")

    with caplog.at_level(logging.DEBUG):
        await world.sync.run_once()
    await world.done(task_id)
    await world.later()

    assert (await world.task(task_id)).status == TaskStatus.DONE
    assert len(await world.rows()) == 2
    assert "Тайное" not in caplog.text and TOKEN not in caplog.text


async def test_the_worker_goes_on_after_an_unexpected_error(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    passes: list[int] = []

    async def broken() -> int:
        passes.append(1)
        if len(passes) == 1:
            raise RuntimeError("Тайное название")
        if len(passes) == 3:
            raise asyncio.CancelledError
        return 0

    world.sync.run_once = broken  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        await world.sync.run()

    assert len(passes) == 3
    assert "Тайное" not in caplog.text
    assert world.slept and min(world.slept) > 0


# --- A restart and lost answers ----------------------------------------------------------------


@pytest.mark.parametrize("renamed", [False, True])
async def test_lost_answer_on_creation_leaves_one_page(world: World, renamed: bool) -> None:
    task_id = await world.add("Купить хлеб")
    world.fake.fail("POST", "/v1/pages", error=httpx.ReadTimeout, after=True)

    await world.sync.run_once()
    if renamed:
        await world.change(task_id, title="Купить молоко")
    await world.later()

    assert titles(world) == ["Купить молоко" if renamed else "Купить хлеб"]
    assert (await world.task(task_id)).notion_page_id is not None
    assert await world.rows() == []


async def test_twin_tasks_with_lost_answers_get_a_page_each(world: World) -> None:
    first = await world.add("Купить хлеб")
    second = await world.add("Купить хлеб")
    world.fake.fail("POST", "/v1/pages", error=httpx.ReadTimeout, after=True, times=2)

    for _ in range(3):
        await world.later()

    pages = {(await world.task(task_id)).notion_page_id for task_id in (first, second)}
    assert None not in pages and len(pages) == 2
    assert len(world.fake.of("Задачи")) == 2


async def test_lost_answer_on_a_project_leaves_one_page(world: World) -> None:
    project_id = await world.add_project()
    world.fake.fail("POST", "/v1/pages", error=httpx.ReadTimeout, after=True)

    await world.sync.run_once()
    await world.later()

    assert len(world.fake.of("Проекты")) == 1
    assert (await world.project(project_id)).notion_page_id is not None
    assert await world.rows() == []


async def test_restart_in_the_middle_of_a_send_loses_nothing(world: World) -> None:
    task_id = await world.add()
    fake = world.fake

    def stop(request: httpx.Request) -> httpx.Response:
        response = fake._handle(request)
        if request.method == "POST" and request.url.path == "/v1/pages":
            raise asyncio.CancelledError  # the process stops before the answer is stored
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(stop)) as http:
        client = NotionClient(secret_token(), http, sleep=world.sleep)
        stopped = NotionSync(world.factory, client, clock=world.clock, sleep=world.sleep)
        with pytest.raises(asyncio.CancelledError):
            await stopped.run_once()
    assert len(await world.rows()) == 1

    await world.later()

    assert len(fake.of("Задачи")) == 1
    assert (await world.task(task_id)).notion_page_id is not None
    assert await world.rows() == []


async def test_no_transaction_is_open_while_notion_answers(world: World) -> None:
    project_id = await world.add_project()
    await world.add(project_ids=[project_id])
    fake = world.fake
    busy: list[int] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        async with world.factory() as session:
            busy.append(
                await session.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE datname = current_database() AND state LIKE 'idle in%'"
                    )
                )
            )
        return fake._handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        world.client = NotionClient(secret_token(), http, sleep=world.sleep)
        await world.worker().run_once()

    assert busy and set(busy) == {0}
    assert await world.rows() == []


# --- When the queue is off --------------------------------------------------------------------


async def test_tasks_made_before_connecting_are_sent_after_it(factory: Factory) -> None:
    world = await make_world(factory, connected=False)
    project_id = await world.add_project()
    task_id = await world.add("Старая задача", project_ids=[project_id])
    await world.done(task_id)

    await world.sync.run_once()
    assert world.fake.requests == []
    assert len(await world.rows()) == 3

    await world.connect()
    await world.later()

    assert titles(world) == ["Старая задача"]
    assert (await world.page(task_id))["Статус"] == {"select": {"name": "Выполнено"}}
    assert len(world.fake.of("Проекты")) == 1
    assert await world.rows() == []
    await world.http.aclose()


@pytest.mark.parametrize("column", ["notion_enabled", "notion_tasks_db_id"])
async def test_switched_off_or_without_databases_nothing_is_sent(world: World, column: str) -> None:
    async with world.factory() as session:
        row = await session.get(UserSettings, world.user_id)
        setattr(row, column, False if column == "notion_enabled" else None)
        await session.commit()
    await world.add()

    await world.sync.run_once()

    assert world.fake.requests == []
    [row_] = await world.rows()
    assert row_.attempts == 0


async def test_another_users_changes_stay_in_the_queue(world: World) -> None:
    async with world.factory() as session:
        stranger = (await get_or_create_user(session, telegram_id=2)).id
    async with UnitOfWork(world.factory, stranger, clock=world.clock) as uow:
        await create_task(uow, CreateTaskData(title="Чужая", category_id=await world.category()))
        await uow.commit()
    await world.add("Своя")

    await world.sync.run_once()

    assert titles(world) == ["Своя"]
    assert [row.user_id for row in await world.rows()] == [stranger]


# --- Deleted in the bot: no page is created for it (F-52 owns the rest) ------------------------


async def test_deleted_before_it_was_sent_makes_no_page(world: World) -> None:
    task_id = await world.add()
    await world.remove(task_id)

    await world.sync.run_once()

    assert world.fake.writes() == []
    assert await world.rows() == []


async def test_deleting_a_sent_task_moves_its_page_to_the_trash(world: World) -> None:
    # Changed with the owner's consent of 2026-12-26 (F-52).
    world.fake.__class__ = TrashingNotion
    task_id = await world.add()
    await world.sync.run_once()
    page_id = (await world.task(task_id)).notion_page_id
    world.fake.requests.clear()

    await world.remove(task_id)
    await world.later(1)

    [request] = [r for r in world.fake.requests if r.method != "GET"]
    assert (request.method, request.url.path) == ("PATCH", f"/v1/pages/{page_id}")
    assert json.loads(request.content) == {"in_trash": True, "properties": {}}
    assert len(world.fake.of("Задачи")) == 1
    assert await world.rows() == []


# --- The application --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("values", "runs"),
    [
        ({"notion_token": TOKEN, "notion_parent_page_id": PAGE_ID}, True),
        ({"notion_token": TOKEN}, True),
        ({"notion_parent_page_id": PAGE_ID}, False),
        ({}, False),
    ],
)
async def test_application_runs_the_queue_only_with_a_token(
    values: dict[str, str], runs: bool
) -> None:
    components = build(settings(**values))
    try:
        start_sync(components)
        assert (components.sync is not None) == runs
        assert (components.sync_task is not None) == runs
    finally:
        await close(components)
    if components.sync_task is not None:
        assert components.sync_task.done()
