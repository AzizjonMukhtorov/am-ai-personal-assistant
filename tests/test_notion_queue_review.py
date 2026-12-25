"""Review of F-50: a refused field, long waits, one limit of requests, a change of the zone.

Also the requirements that had no test: the start of the queue with the bot, the minute that
tells tasks with one title apart, and a search of Notion that lags behind (ADR-030).
"""

import asyncio
import itertools
import json
from collections.abc import Callable
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from app import main
from app.db.models import UserSettings
from app.notion import client as client_module
from app.notion.client import NotionClient
from app.services.notion import sync as sync_module
from app.services.notion.service import connect_notion
from app.services.notion.sync import NotionSync
from app.services.settings.service import UpdateSettingsData, update_settings
from tests.fake_notion import PAGE_ID, TOKEN, secret_token
from tests.test_main import settings
from tests.test_notion_queue import (  # noqa: F401 - pytest fixtures
    DUE,
    World,
    factory,
    linked,
    migrated,
    title_of,
    titles,
    world,
)

DAY = 24 * 3600
Answer = Callable[[httpx.Request], httpx.Response]


def intercept(world: World, handle: Callable[[httpx.Request, Answer], httpx.Response]) -> None:  # noqa: F811
    """Let `handle` answer instead of the fake; it is given the fake's own answer."""
    usual = world.fake._answer
    world.fake._answer = lambda request: handle(request, usual)  # type: ignore[method-assign]


def refuse_field(world: World, name: str, status: int = 400) -> dict[str, bool]:  # noqa: F811
    """Notion takes no change with this property while `on` is set."""
    state = {"on": True}

    def handle(request: httpx.Request, usual: Answer) -> httpx.Response:
        change = request.method == "PATCH" and "/pages/" in request.url.path
        if state["on"] and change and name in json.loads(request.content)["properties"]:
            return httpx.Response(status, json={"code": "refused"})
        return usual(request)

    intercept(world, handle)
    return state


async def pass_time(world: World, seconds: float, step: float = 5) -> None:  # noqa: F811
    """The worker's loop for this long."""
    until = world.clock.at + timedelta(seconds=seconds)
    while world.clock.at < until:
        await world.later(step)


# --- a refused field holds back only itself (finding 1) -----------------------------------------


@pytest.mark.parametrize("status", [400, 404])
async def test_refused_field_does_not_hold_back_the_others(world: World, status: int) -> None:  # noqa: F811
    project_id = await world.add_project()
    task_id = await world.add("Старое")
    await world.sync.run_once()
    refused = refuse_field(world, "Проекты", status)

    await world.change(task_id, project_ids=[project_id])
    await world.change(task_id, title="Новое")
    await world.done(task_id)
    await world.later(1)

    page = await world.page(task_id)
    assert title_of(page) == "Новое"
    assert page["Статус"] == {"select": {"name": "Выполнено"}}
    [row] = await world.rows()
    assert row.last_error

    refused["on"] = False
    await world.later(2 * DAY)
    assert linked(page) == [(await world.project(project_id)).notion_page_id]
    assert await world.rows() == []


async def test_change_made_while_a_refused_one_waits_is_sent_at_once(world: World) -> None:  # noqa: F811
    project_id = await world.add_project()
    task_id = await world.add()
    await world.sync.run_once()
    refuse_field(world, "Проекты")
    await world.change(task_id, project_ids=[project_id])
    await pass_time(world, 3600, step=60)
    world.fake.requests.clear()

    await world.done(task_id)
    await world.later(1)

    assert [set(sent) for _, sent in world.fake.writes()] == [{"Статус", "Выполнена"}]
    assert len(await world.rows()) == 1


async def test_text_that_does_not_fit_holds_back_only_itself(world: World) -> None:  # noqa: F811
    task_id = await world.add()
    await world.sync.run_once()

    await world.change(task_id, description="секрет " * 30_000, title="Новое")
    await world.later(1)
    assert title_of(await world.page(task_id)) == "Новое"
    assert len(await world.rows()) == 1

    # The corrected text settles the refused one too.
    await world.change(task_id, description="коротко")
    await world.later(1)
    [part] = (await world.page(task_id))["Описание"]["rich_text"]
    assert part["text"]["content"] == "коротко"
    assert await world.rows() == []


async def test_project_that_cannot_be_created_holds_back_only_the_links(world: World) -> None:  # noqa: F811
    task_id = await world.add()
    await world.sync.run_once()
    world.fake.fail("POST", "/v1/pages", status=400, times=100)
    project_id = await world.add_project()

    await world.change(task_id, project_ids=[project_id])
    await world.done(task_id)
    await world.later(1)

    assert (await world.page(task_id))["Статус"] == {"select": {"name": "Выполнено"}}
    assert {row.entity_type for row in await world.rows()} == {"project", "task"}

    world.fake.failures.clear()
    await world.later(2 * DAY)
    await world.later(2 * DAY)
    assert linked(await world.page(task_id)) == [(await world.project(project_id)).notion_page_id]
    assert await world.rows() == []


async def test_accepted_fields_of_a_refused_change_are_not_sent_again(world: World) -> None:  # noqa: F811
    project_id = await world.add_project()
    task_id = await world.add(due_at=DUE)
    await world.sync.run_once()
    refuse_field(world, "Проекты")

    await world.change(task_id, project_ids=[project_id], due_at=DUE + timedelta(days=1))
    await world.later(1)
    page = await world.page(task_id)
    assert page["Дедлайн"]["date"]["start"] == "2026-03-07"
    page["Дедлайн"]["date"]["end"] = "2026-03-09"  # by the owner, in Notion
    await world.later(2 * DAY)

    assert page["Дедлайн"]["date"]["end"] == "2026-03-09"
    assert len(await world.rows()) == 1


async def test_task_refused_on_creation_appears_soon_after_it_is_corrected(world: World) -> None:  # noqa: F811
    task_id = await world.add(description="секрет " * 30_000)
    await pass_time(world, DAY, step=600)
    assert titles(world) == []

    await world.change(task_id, description="коротко")
    await pass_time(world, 120)

    assert titles(world) == ["Купить хлеб"]
    assert await world.rows() == []


# --- the wait Notion asks for (finding 2) -------------------------------------------------------


async def test_long_wait_is_kept_by_the_whole_queue(world: World) -> None:  # noqa: F811
    await world.add("Первая")
    await world.add("Вторая")
    world.fake.fail("POST", "/v1/pages", status=429, retry_after="300")

    await pass_time(world, 900)

    creations = [
        at
        for request, at in zip(world.fake.requests, world.fake.times, strict=True)
        if request.url.path == "/v1/pages"
    ]
    asked = creations[0]
    following = next(at for at in world.fake.times if at > asked)
    assert (following - asked).total_seconds() >= 300
    assert sorted(titles(world)) == ["Вторая", "Первая"]
    assert await world.rows() == []


async def test_absurd_wait_is_no_more_than_a_day(world: World) -> None:  # noqa: F811
    await world.add()
    world.fake.fail("POST", "/v1/pages", status=429, retry_after="9" * 30)

    await world.sync.run_once()
    await world.later(DAY + 60)

    assert titles(world) == ["Купить хлеб"]


# --- a hopeless change is tried rarely (finding 3) ----------------------------------------------


@pytest.mark.parametrize("status", [400, 404])
async def test_hopeless_change_is_tried_about_once_a_day(world: World, status: int) -> None:  # noqa: F811
    task_id = await world.add()
    await world.sync.run_once()
    refuse_field(world, "Название", status)
    await world.change(task_id, title="Новое")
    world.fake.requests.clear()

    await pass_time(world, 2 * DAY, step=300)
    assert len(world.fake.requests) <= 20
    world.fake.requests.clear()
    await pass_time(world, 5 * DAY, step=300)

    assert 4 <= len(world.fake.requests) <= 6
    assert len(await world.rows()) == 1  # never dropped


async def test_checking_notion_brings_the_postponed_changes_back(world: World) -> None:  # noqa: F811
    task_id = await world.add()
    await world.sync.run_once()
    refused = refuse_field(world, "Название", 404)  # e.g. the access was taken away
    await world.change(task_id, title="Новое")
    await pass_time(world, 2 * DAY, step=300)
    refused["on"] = False

    await world.connect()
    await pass_time(world, 120)

    assert titles(world) == ["Новое"]


# --- one limit for the queue and the button (finding 4) -----------------------------------------


async def test_queue_and_button_share_the_limit_of_requests(
    world: World,  # noqa: F811
    migrated: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for number in range(4):
        await world.add(f"Задача {number}")
    http = world.fake.http()
    monkeypatch.setattr(main.httpx, "AsyncClient", lambda: http)
    pacer = getattr(client_module, "Pacer", None)
    if pacer is not None:
        monkeypatch.setattr(main, "Pacer", lambda: pacer(clock=world.clock, sleep=world.sleep))
    components = main.build(
        settings(database_url=migrated, notion_token=TOKEN, notion_parent_page_id=PAGE_ID)
    )
    try:
        assert components.sync is not None

        async def button() -> None:
            async with world.uow() as uow:
                outcome = await connect_notion(uow, components.dispatcher.workflow_data["notion"])
                assert outcome.problem is None

        await asyncio.gather(components.sync.run_once(), button(), button())
    finally:
        await main.close(components)

    assert len(world.fake.of("Задачи")) == 4
    times = world.fake.times
    assert len(times) > 8
    assert min((b - a).total_seconds() for a, b in itertools.pairwise(times)) >= 0.33


# --- a change of the zone while a task is read (finding 5) --------------------------------------


async def test_zone_changed_while_the_task_is_read_keeps_its_date(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task_id = await world.add(due_at=DUE.replace(hour=18, minute=59, second=59))
    usual = sync_module.user_timezone
    changes: list[asyncio.Task[None]] = []

    async def change() -> None:
        async with world.uow() as uow:
            await update_settings(uow, UpdateSettingsData(timezone="Asia/Tokyo"))
            await uow.commit()

    async def waits_for_a_lock() -> bool:
        async with world.factory() as session:
            return bool(
                await session.scalar(text("SELECT count(*) FROM pg_locks WHERE NOT granted"))
            )

    async def read_zone(uow: Any) -> Any:
        if not changes:
            changes.append(asyncio.create_task(change()))
            while not changes[0].done() and not await waits_for_a_lock():
                pass
        return await usual(uow)

    monkeypatch.setattr(sync_module, "user_timezone", read_zone)
    await world.sync.run_once()
    await changes[0]

    assert (await world.page(task_id))["Дедлайн"] == {"date": {"start": "2026-03-06"}}
    async with world.factory() as session:
        row = await session.get(UserSettings, world.user_id)
    assert row is not None and row.timezone == "Asia/Tokyo"


# --- a page that the search does not show yet ---------------------------------------------------


def lagging_search(world: World, seconds: float) -> None:  # noqa: F811
    """New pages appear in the search of Notion only after a while."""
    made = {}

    def handle(request: httpx.Request, usual: Answer) -> httpx.Response:
        answer = usual(request)
        if request.method == "POST" and request.url.path == "/v1/pages":
            made[answer.json()["id"]] = world.clock.at
        if request.url.path.endswith("/query"):
            body = answer.json()
            body["results"] = [
                page
                for page in body["results"]
                if (world.clock.at - made[page["id"]]).total_seconds() >= seconds
            ]
            return httpx.Response(200, json=body)
        return answer

    intercept(world, handle)


@pytest.mark.parametrize("edited", [False, True], ids=["untouched", "edited meanwhile"])
@pytest.mark.parametrize("restarted", [False, True], ids=["running", "restarted"])
async def test_lost_answer_is_not_repeated_before_the_search_catches_up(
    world: World,  # noqa: F811
    edited: bool,
    restarted: bool,
) -> None:
    task_id = await world.add("Купить хлеб")
    lagging_search(world, 45)
    world.fake.fail("POST", "/v1/pages", error=httpx.ReadTimeout, after=True)

    await world.sync.run_once()
    if edited:
        await world.change(task_id, title="Купить молоко")
    for _ in range(60):
        if restarted:
            world.sync = world.worker()
        await world.later(5)

    assert titles(world) == ["Купить молоко" if edited else "Купить хлеб"]
    assert await world.rows() == []


async def test_stopped_creation_is_not_repeated_right_after_a_restart(world: World) -> None:  # noqa: F811
    await world.add()
    lagging_search(world, 45)

    def stop(request: httpx.Request) -> httpx.Response:
        response = world.fake._handle(request)
        if request.method == "POST" and request.url.path == "/v1/pages":
            raise asyncio.CancelledError
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(stop)) as http:
        client = NotionClient(secret_token(), http, sleep=world.sleep)
        with pytest.raises(asyncio.CancelledError):
            await NotionSync(world.factory, client, clock=world.clock, sleep=world.sleep).run_once()
    await pass_time(world, 300)

    assert titles(world) == ["Купить хлеб"]
    assert await world.rows() == []


# --- requirements that had no test --------------------------------------------------------------


async def test_page_of_another_task_with_the_same_title_is_not_taken(world: World) -> None:  # noqa: F811
    first = await world.add("Купить хлеб")
    world.fake.fail("POST", "/v1/pages", error=httpx.ReadTimeout, after=True)
    await world.sync.run_once()
    async with world.factory() as session:  # its page stays without an owner
        await session.execute(text("DELETE FROM notion_outbox"))
        await session.commit()
    world.clock.at += timedelta(minutes=2)
    second = await world.add("Купить хлеб")
    world.fake.fail("POST", "/v1/pages", status=500)

    await world.sync.run_once()
    await world.later()

    assert len(world.fake.of("Задачи")) == 2
    shown = (await world.page(second))["Создана"]["date"]["start"]
    assert shown.startswith("2026-03-01T14:32")
    assert (await world.task(first)).notion_page_id is None


@pytest.mark.parametrize("mode", ["polling", "webhook"])
async def test_queue_starts_with_the_bot(monkeypatch: pytest.MonkeyPatch, mode: Any) -> None:
    running: list[bool] = []

    class Sync:
        async def run(self) -> None:
            running.append(True)
            await asyncio.Event().wait()

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def serve(*_: Any, **__: Any) -> None:
        await asyncio.sleep(0)
        served.append(list(running))

    async def close(components: Any) -> None:
        components.sync_task.cancel()

    served: list[list[bool]] = []
    components = SimpleNamespace(bot=None, sync=Sync(), sync_task=None)
    monkeypatch.setattr(main, "build", lambda _: components)
    monkeypatch.setattr(main, "close", close)
    for name in ("set_command_menu", "start_scheduler", "start_webhook"):
        monkeypatch.setattr(main, name, nothing)
    monkeypatch.setattr(main, "create_web_app", lambda *_: None)
    monkeypatch.setattr(main, "run_polling", serve)
    monkeypatch.setattr(main.uvicorn, "Server", lambda _: SimpleNamespace(serve=serve))
    monkeypatch.setattr(main.uvicorn, "Config", lambda *_, **__: None)

    await main.run(mode, settings())

    assert served == [[True]]
