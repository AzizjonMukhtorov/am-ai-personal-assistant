"""Review of F-51: a slow clock of Notion, names passed on in a chain, no echo of a partly
refused edit, dates of completion without a time.

Also the requirements that had no test: the poll marks its start and not its end, databases
replaced meanwhile leave the mark, and a refused field is tried again after the others.
"""

# ruff: noqa: RUF001 - Russian property names and select values.

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.db.models import TaskKind, TaskStatus
from app.notion.connect import NotionSetup
from app.services.notion.service import offer_recreation, recreate_notion
from app.services.settings.service import UpdateSettingsData, update_settings
from tests.fake_notion import PAGE_ID
from tests.test_notion_poll import (  # noqa: F401 - pytest fixtures
    Polled,
    choice,
    day,
    factory,
    migrated,
    rich,
    sent_project,
    title,
    world,
)

DONE_AT = datetime(2026, 2, 20, 12, tzinfo=UTC)


async def move_to(world: Polled, timezone: str) -> None:  # noqa: F811
    async with world.uow() as uow:
        await update_settings(uow, UpdateSettingsData(timezone=timezone))
        await uow.commit()


# --- which edits are asked for ------------------------------------------------------------------


@pytest.mark.parametrize("behind", [0, 60, 180, 300])
async def test_an_edit_is_seen_though_the_clock_of_notion_is_behind(
    world: Polled,  # noqa: F811
    behind: int,
) -> None:
    [task_id] = await world.sent("Купить хлеб")
    world.edits.now = lambda: world.clock.at - timedelta(seconds=behind)
    await world.poll()
    world.clock.at += timedelta(seconds=10)
    await world.edit(task_id, Название=title("Купить молоко"))

    await world.poll()

    assert (await world.task(task_id)).title == "Купить молоко"


async def test_an_edit_made_during_a_long_poll_is_not_lost(world: Polled) -> None:  # noqa: F811
    first, second = await world.sent("Первая", "Вторая")
    first_page, second_page = await world.page_id(first), await world.page_id(second)
    await world.edit(first, Приоритет=choice("Высокий"))

    def watch(request: httpx.Request) -> None:
        # Both databases have answered already; reading the changed pages takes long.
        if request.method == "GET" and request.url.path.endswith(first_page):
            world.edits.watch = None
            world.edits.edit(second_page, Название=title("Новая"))
            world.clock.at += timedelta(minutes=20)

    world.edits.watch = watch
    await world.poll()
    assert world.edits.watch is None
    assert (await world.task(second)).title == "Вторая"

    await world.poll()

    assert (await world.task(second)).title == "Новая"


async def test_databases_replaced_during_a_poll_leave_the_mark(world: Polled) -> None:  # noqa: F811
    [task_id] = await world.sent("Купить хлеб")
    mark = await world.watermark()
    old_page = await world.page_id(task_id)
    await world.edit(task_id, Название=title("Из старой базы"))
    replaced = []

    async def replace() -> None:
        gone = world.fake.database("Задачи")["id"]
        del world.fake.databases[gone]
        world.fake.pages[PAGE_ID].remove(gone)
        async with world.uow() as uow:
            question = await offer_recreation(uow)
            await uow.commit()
        async with world.uow() as uow:
            outcome = await recreate_notion(uow, NotionSetup(world.client, PAGE_ID), question)
            assert outcome.problem is None
            await uow.commit()

    async def handle(request: httpx.Request) -> httpx.Response:
        answer = world.edits._handle(request)
        if not replaced and request.url.path.endswith(old_page):
            replaced.append(True)
            await replace()
        return answer

    transport = httpx.MockTransport(handle)
    async with httpx.AsyncClient(transport=transport) as http:
        world.client._http = http
        world.sync = world.worker()
        await world.poll()
    assert replaced

    assert (await world.task(task_id)).title == "Купить хлеб"
    assert await world.watermark() == mark


# --- a chain of names ---------------------------------------------------------------------------


@pytest.mark.parametrize("length", [2, 4])
async def test_projects_renamed_in_a_chain_all_get_their_names(
    world: Polled,  # noqa: F811
    length: int,
) -> None:
    names = [f"Проект {number}" for number in range(length)]
    made = [await sent_project(world, name) for name in names]
    await world.poll(600)
    await world.poll(600)
    world.clock.at += timedelta(seconds=10)
    # Each takes the name of the one before it, and the first frees its own.
    for (_, page), name in zip(made, ["Новый", *names], strict=False):
        world.edits.edit(page, Название=title(name))
    # The last one comes first.
    pages = world.edits.made_pages
    for _, page in reversed(made):
        pages[page] = pages.pop(page)

    await world.poll(600)

    found = [(await world.project(project_id)).name for project_id, _ in made]
    assert found == ["Новый", *names[:-1]]


async def test_a_name_that_stays_taken_does_not_stop_the_poll(world: Polled) -> None:  # noqa: F811
    await sent_project(world, "Марс")
    project_id, page = await sent_project(world, "Юпитер")
    mark = await world.watermark()

    world.edits.edit(page, Название=title("Марс"), Описание=rich("новое"))
    assert await world.poll() == 1

    project = await world.project(project_id)
    assert (project.name, project.description) == ("Юпитер", "новое")
    assert await world.watermark() != mark


# --- an edit that is taken only in part ---------------------------------------------------------


async def test_a_partly_refused_edit_does_not_go_back(world: Polled) -> None:  # noqa: F811
    [task_id] = await world.sent("Купить хлеб")
    await world.edit(
        task_id,
        Статус=choice("Выполнено"),
        Выполнена=day("2026-02-20T12:00:00Z"),
        Дедлайн=day("1990-01-01"),
    )

    await world.poll()

    task = await world.task(task_id)
    assert (task.status, task.completed_at) == (TaskStatus.DONE, DONE_AT)
    assert task.due_at is None
    assert await world.rows() == []
    [log] = await world.logs("notion")
    assert log.after is not None and log.after["completed_at"] is not None

    # The next edit of the date is not overwritten by the bot either.
    await world.edit(task_id, Выполнена=day("2026-02-21T12:00:00Z"))
    await world.later(5)
    await world.poll()
    assert (await world.task(task_id)).completed_at == DONE_AT + timedelta(days=1)


async def test_a_refused_date_of_completion_is_replaced_by_the_bots(
    world: Polled,  # noqa: F811
) -> None:
    [task_id] = await world.sent("Купить хлеб")
    await world.edit(task_id, Статус=choice("Выполнено"), Выполнена=day("1990-01-01"))

    await world.poll()
    task = await world.task(task_id)
    assert task.status == TaskStatus.DONE and task.completed_at is not None

    await world.later(5)
    shown = (await world.page(task_id))["Выполнена"]["date"]["start"]
    assert datetime.fromisoformat(shown).year == 2026


async def test_a_meeting_is_taken_after_its_time(world: Polled) -> None:  # noqa: F811
    [task_id] = await world.sent("Планёрка")
    # «Выполнена» is refused, so the fields go one by one: the type comes before the time.
    await world.edit(
        task_id,
        Тип=choice("Встреча"),
        Дедлайн=day("2026-03-07T10:00:00+05:00"),
        Статус=choice("Выполнено"),
        Выполнена=day("1990-01-01"),
    )

    await world.poll()

    task = await world.task(task_id)
    assert task.kind == TaskKind.MEETING
    assert task.due_at == datetime(2026, 3, 7, 5, tzinfo=UTC)


async def test_what_is_taken_of_an_edit_is_one_change(world: Polled) -> None:  # noqa: F811
    [task_id] = await world.sent("Планёрка")
    await world.edit(
        task_id,
        Тип=choice("Встреча"),
        Приоритет=choice("Высокий"),
        Дедлайн=day("2026-03-07T10:00:00+05:00"),
        Статус=choice("Выполнено"),
        Выполнена=day("1990-01-01"),
    )

    assert await world.poll() == 1

    [log] = await world.logs("notion")
    assert log.before is not None and log.after is not None
    assert (log.before["kind"], log.before["priority"]) == ("task", "medium")
    assert (log.after["kind"], log.after["priority"]) == ("meeting", "high")


# --- «Выполнена» without a time -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("Asia/Dushanbe", "America/New_York"),
        ("America/New_York", "Asia/Dushanbe"),
        ("Asia/Dushanbe", "Asia/Tokyo"),
        ("Asia/Kolkata", "Asia/Kathmandu"),
    ],
)
async def test_a_new_time_zone_is_no_edit_of_a_day_of_completion(
    world: Polled,  # noqa: F811
    before: str,
    after: str,
) -> None:
    await move_to(world, before)
    [task_id] = await world.sent("Купить хлеб")
    await world.edit(task_id, Статус=choice("Выполнено"), Выполнена=day("2026-02-20"))
    await world.poll()
    stored = (await world.task(task_id)).completed_at
    logged = len(await world.logs())

    await move_to(world, after)
    assert await world.poll(1) == 0

    assert (await world.task(task_id)).completed_at == stored
    assert len(await world.logs()) == logged


async def test_another_day_of_completion_is_an_edit(world: Polled) -> None:  # noqa: F811
    [task_id] = await world.sent("Купить хлеб")
    for number in (20, 21, 20):
        await world.edit(task_id, Статус=choice("Выполнено"), Выполнена=day(f"2026-02-{number}"))
        await world.poll()
        completed_at = (await world.task(task_id)).completed_at
        assert completed_at == datetime(2026, 2, number, 18, 59, 59, tzinfo=UTC)


async def test_the_same_day_without_a_time_keeps_the_moment(world: Polled) -> None:  # noqa: F811
    [task_id] = await world.sent("Купить хлеб")
    await world.done(task_id)
    await world.later(1)
    stored = (await world.task(task_id)).completed_at
    assert stored is not None

    await world.edit(task_id, Выполнена=day("2026-03-01"))
    await world.poll()

    assert (await world.task(task_id)).completed_at == stored
