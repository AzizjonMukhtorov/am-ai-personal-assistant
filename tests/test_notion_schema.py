"""F-53: a field of a database is renamed, deleted or retyped by hand.

The synchronisation stops both ways, the owner is told once which base and field are wrong,
and it goes on by itself when the field is back.

Notion is `tests/fake_notion_trash.py` made strict: it refuses a change of a property the
database does not have, as the real one does. Time is a clock of the test.
"""

import json
from collections.abc import AsyncIterator
from datetime import timedelta
from functools import partial
from typing import Any

import httpx
import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMessage

from app import main
from app.bot import notices
from app.db.models import TaskPriority
from app.notion.connect import NotionSetup
from app.services.notion.service import offer_recreation, recreate_notion
from app.services.notion.sync import NotionSync
from app.services.users import get_or_create_user
from tests.fake_notion import PAGE_ID, TOKEN
from tests.fake_notion_trash import TrashingEdits
from tests.test_main import settings
from tests.test_notion_poll import Polled, choice, day, rich, title
from tests.test_notion_queue import DUE, Factory, factory, migrated
from tests.test_whitelist import FakeTelegram

__all__ = ["factory", "migrated"]  # fixtures of the queue tests

TASKS = "Задачи"
PROJECTS = "Проекты"


class SchemaNotion(TrashingEdits):
    """The owner can change the fields; a change of a field that is not there is refused."""

    # --- what the owner does with the structure -----------------------------------------------

    def rename(self, base: str, old: str, new: str) -> None:
        fields = self.properties(base)
        field = fields.pop(old)
        field["name"] = new
        fields[new] = field
        for page in self.of(base):
            if old in page["properties"]:
                page["properties"][new] = page["properties"].pop(old)

    def drop(self, base: str, name: str) -> None:
        del self.properties(base)[name]
        for page in self.of(base):
            page["properties"].pop(name, None)

    def create(self, base: str, name: str, kind: str, **config: Any) -> None:
        """A field made anew: empty on every page."""
        self._add_property(self.source(base)["id"], name, {kind: config})
        empty: Any = [] if kind in ("title", "rich_text", "relation") else None
        for page in self.of(base):
            page["properties"][name] = {kind: empty}

    def retype(self, base: str, name: str, kind: str) -> None:
        field = self.properties(base)[name]
        self.properties(base)[name] = {"id": field["id"], "name": name, "type": kind, kind: {}}

    # --- the server ---------------------------------------------------------------------------

    def _answer(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")[1:]
        source = None
        if request.method == "POST" and parts == ["pages"]:
            source = json.loads(request.content)["parent"]["data_source_id"]
        elif request.method == "PATCH" and parts[0] == "pages" and parts[1] in self.made_pages:
            source = self.made_pages[parts[1]]["source"]
        if source in self.sources:
            fields = self.sources[source]["properties"]
            for name, value in json.loads(request.content)["properties"].items():
                if name not in fields or fields[name]["type"] != next(iter(value)):
                    return httpx.Response(400, json={"code": "validation_error"})
        return super()._answer(request)


class Telegram(FakeTelegram):
    def __init__(self) -> None:
        super().__init__()
        self.down = 0  # how many attempts fail

    async def make_request(self, bot: Bot, method: Any, timeout: int | None = None) -> Any:
        if self.down:
            self.down -= 1
            raise TelegramNetworkError(method=method, message="down")
        return await super().make_request(bot, method, timeout)

    @property
    def texts(self) -> list[str]:
        return [r.text for r in self.requests if isinstance(r, SendMessage)]


class Watched(Polled):
    """The owner of the poll tests, who gets the messages of the worker."""

    def __init__(self, factory: Factory) -> None:
        self.telegram = Telegram()
        self.bot = Bot(token="123456:AAH-test-token-for-messages", session=self.telegram)
        super().__init__(factory)

    def worker(self) -> NotionSync:
        return NotionSync(
            self.factory,
            self.client,
            clock=self.clock,
            sleep=self.sleep,
            tell=partial(notices.tell_refusals, self.bot, self.factory),
            warn=partial(notices.warn_schema, self.bot, self.factory),
        )

    @property
    def notion(self) -> SchemaNotion:
        assert isinstance(self.edits, SchemaNotion)
        return self.edits

    async def turn(self, seconds: float = 150) -> None:
        """One turn of the worker's loop that reads the edits too."""
        self.clock.at += timedelta(seconds=seconds)
        await self.sync.run_once()
        await self.sync.poll()
        await self.sync.warn_schema()
        await self.sync.tell_refusals()

    @property
    def texts(self) -> list[str]:
        return self.telegram.texts

    def queries(self) -> list[httpx.Request]:
        return [r for r in self.notion.requests if r.url.path.endswith("/query")]


@pytest.fixture
async def world(factory: Factory) -> AsyncIterator[Watched]:
    made = Watched(factory)
    async with factory() as session:
        made.user_id = (await get_or_create_user(session, telegram_id=1)).id
    await made.connect()
    made.edits.__class__ = SchemaNotion
    yield made
    await made.http.aclose()


# --- what is told --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("base", "field", "change"),
    [
        (TASKS, "Приоритет", lambda n: n.rename(TASKS, "Приоритет", "Важность")),
        (TASKS, "Дедлайн", lambda n: n.drop(TASKS, "Дедлайн")),
        (TASKS, "Название", lambda n: n.rename(TASKS, "Название", "Дело")),
        (TASKS, "Создана", lambda n: n.drop(TASKS, "Создана")),
        (TASKS, "Статус", lambda n: n.retype(TASKS, "Статус", "status")),
        (TASKS, "Описание", lambda n: n.retype(TASKS, "Описание", "number")),
        (PROJECTS, "Псевдонимы", lambda n: n.rename(PROJECTS, "Псевдонимы", "Клички")),
        (PROJECTS, "Категория", lambda n: n.retype(PROJECTS, "Категория", "multi_select")),
    ],
    ids=["renamed", "deleted", "title", "created", "status", "number", "project", "project type"],
)
async def test_a_changed_field_stops_the_sync_and_is_told(
    world: Watched, base: str, field: str, change: Any
) -> None:
    [task_id] = await world.sent("Купить хлеб")
    mark = await world.watermark()
    change(world.notion)
    world.notion.requests.clear()

    await world.turn()

    [message] = world.texts
    assert f"«{base}»" in message and f"«{field}»" in message
    assert world.queries() == []  # nothing is read
    assert await world.watermark() == mark
    [sent] = world.telegram.requests
    assert isinstance(sent, SendMessage) and sent.chat_id == 1 and sent.parse_mode is None
    assert (await world.task(task_id)).title == "Купить хлеб"


async def test_a_relation_that_leads_elsewhere_is_a_changed_field(world: Watched) -> None:
    await world.sent("Купить хлеб")
    relation = world.notion.properties(TASKS)["Проекты"]["relation"]
    relation["data_source_id"] = world.notion.source(TASKS)["id"]

    await world.turn()

    [message] = world.texts
    assert "«Задачи»" in message and "«Проекты»" in message


async def test_the_message_names_the_types_and_the_new_name(world: Watched) -> None:
    await world.sent("Купить хлеб")
    world.notion.rename(TASKS, "Приоритет", "Важность")
    world.notion.retype(TASKS, "Дедлайн", "rich_text")

    await world.turn()

    [message] = world.texts
    assert "«Важность»" in message
    [due] = [line for line in message.splitlines() if "«Дедлайн»" in line]
    assert "текст" in due.lower() and "дата" in due.lower()


# --- the pause -----------------------------------------------------------------------------------


async def test_nothing_is_sent_while_paused_and_no_refusal_piles_up(world: Watched) -> None:
    [task_id] = await world.sent("Купить хлеб")
    world.notion.rename(TASKS, "Приоритет", "Важность")
    await world.turn()
    world.notion.requests.clear()

    await world.change(task_id, title="Купить молоко")
    added = await world.add("Новая задача")
    project = await world.add_project()
    for _ in range(60):
        await world.turn(3600)

    assert world.notion.writes() == []
    assert world.queries() == []
    assert (await world.task(added)).notion_page_id is None
    assert (await world.project(project)).notion_page_id is None
    rows = await world.rows()
    assert len(rows) == 3
    assert all(row.attempts == 0 and row.last_error is None for row in rows)
    assert len(world.texts) == 1


async def test_one_message_however_long_and_after_a_restart(world: Watched) -> None:
    await world.sent("Купить хлеб")
    world.notion.drop(TASKS, "Дедлайн")
    for _ in range(5):
        await world.turn()
    world.sync = world.worker()
    for _ in range(5):
        await world.turn()

    assert len(world.texts) == 1


async def test_a_restarted_bot_sends_nothing_before_the_field_is_back(world: Watched) -> None:
    [task_id] = await world.sent("Купить хлеб")
    world.notion.rename(TASKS, "Приоритет", "Важность")
    await world.turn()
    await world.change(task_id, title="Купить молоко")
    world.notion.requests.clear()

    world.sync = world.worker()
    await world.later()

    assert world.notion.requests == []


async def test_sync_goes_on_by_itself_and_nothing_is_lost(world: Watched) -> None:
    first, second = await world.sent("Купить хлеб", "Позвонить в банк")
    mark = await world.watermark()
    world.notion.rename(TASKS, "Приоритет", "Важность")
    await world.turn()
    await world.change(first, title="Купить молоко")
    added = await world.add("Новая задача")
    await world.edit(second, Название=title("Позвонить в другой банк"))
    await world.turn()
    assert (await world.task(second)).title == "Позвонить в банк"

    world.notion.rename(TASKS, "Важность", "Приоритет")
    await world.turn()
    await world.turn()

    assert (await world.task(second)).title == "Позвонить в другой банк"
    assert (await world.page(first))["Название"]["title"][0]["text"]["content"] == "Купить молоко"
    assert (await world.task(added)).notion_page_id is not None
    assert await world.rows() == []
    assert await world.watermark() != mark
    assert len(world.texts) == 1


async def test_the_later_of_two_edits_wins_after_the_pause(world: Watched) -> None:
    [task_id] = await world.sent("Купить хлеб")
    world.notion.rename(TASKS, "Приоритет", "Важность")
    await world.turn()
    await world.change(task_id, title="Из бота")
    world.clock.at += timedelta(seconds=300)
    await world.edit(task_id, Название=title("Из Notion"))

    world.notion.rename(TASKS, "Важность", "Приоритет")
    await world.turn()
    await world.turn()

    assert (await world.task(task_id)).title == "Из Notion"
    assert (await world.page(task_id))["Название"]["title"][0]["text"]["content"] == "Из Notion"


async def test_a_value_the_owner_cleared_while_paused_stays_cleared(world: Watched) -> None:
    task_id = await world.add(due_at=DUE, due_has_time=True)
    await world.turn()
    world.notion.rename(TASKS, "Приоритет", "Важность")
    await world.turn()
    await world.edit(task_id, Дедлайн=day(None))

    world.notion.rename(TASKS, "Важность", "Приоритет")
    await world.turn()
    await world.turn()

    assert (await world.task(task_id)).due_at is None


async def test_a_second_break_is_told_anew(world: Watched) -> None:
    await world.sent("Купить хлеб")
    for count in (1, 2):
        world.notion.rename(TASKS, "Приоритет", "Важность")
        await world.turn()
        assert len(world.texts) == count
        world.notion.rename(TASKS, "Важность", "Приоритет")
        await world.turn()
        assert len(world.texts) == count


async def test_another_field_broken_during_the_pause_is_told_too(world: Watched) -> None:
    await world.sent("Купить хлеб")
    world.notion.rename(TASKS, "Приоритет", "Важность")
    await world.turn()
    world.notion.rename(PROJECTS, "Псевдонимы", "Клички")
    await world.turn()
    await world.turn()

    assert len(world.texts) == 2
    assert "«Приоритет»" in world.texts[1] and "«Псевдонимы»" in world.texts[1]

    world.notion.rename(TASKS, "Важность", "Приоритет")
    world.notion.requests.clear()
    await world.turn()

    assert len(world.texts) == 2  # what is left was told
    assert world.queries() == []  # and it still holds everything


# --- what is no change of the structure ----------------------------------------------------------


async def test_own_fields_and_options_of_the_owner_are_fine(world: Watched) -> None:
    [task_id] = await world.sent("Купить хлеб")
    world.notion.create(TASKS, "Заметки", "rich_text")
    world.notion.create(PROJECTS, "Бюджет", "number")
    world.notion.properties(TASKS)["Категория"]["select"]["options"].append({"name": "Дом"})
    await world.edit(task_id, Категория=choice("Дом"), Приоритет=choice("Высокий"))

    await world.turn()

    assert world.texts == []
    assert (await world.task(task_id)).priority == TaskPriority.HIGH


@pytest.mark.parametrize(
    "failure",
    [{"status": 401}, {"status": 500}, {"status": 429}, {"error": httpx.ConnectError}],
)
async def test_notion_that_does_not_serve_is_no_changed_field(
    world: Watched, failure: dict[str, Any]
) -> None:
    await world.sent("Купить хлеб")
    world.notion.fail("GET", "/v1/data_sources", times=99, **failure)

    await world.turn()

    assert world.texts == []


@pytest.mark.parametrize("how", ["trash", "gone"])
async def test_a_database_that_is_away_is_no_changed_field(world: Watched, how: str) -> None:
    await world.sent("Купить хлеб")
    database = world.notion.database(PROJECTS)
    # Notion takes the relation away with the database it led to.
    del world.notion.properties(TASKS)["Проекты"]
    for page in world.notion.of(TASKS):
        page["properties"].pop("Проекты")
    if how == "trash":
        database["in_trash"] = True
    else:
        del world.notion.sources[database["data_sources"][0]["id"]]
        del world.notion.databases[database["id"]]
    world.sync = world.worker()

    await world.turn()

    assert world.texts == []


async def test_new_databases_end_the_pause(world: Watched) -> None:
    [task_id] = await world.sent("Купить хлеб")
    world.notion.rename(TASKS, "Приоритет", "Важность")
    await world.turn()
    for base in (TASKS, PROJECTS):
        database = world.notion.database(base)
        del world.notion.databases[database["id"]]
        world.notion.pages[PAGE_ID].remove(database["id"])
    async with world.uow() as uow:
        pending = await offer_recreation(uow)
        await uow.commit()
    async with world.uow() as uow:
        outcome = await recreate_notion(uow, NotionSetup(world.client, PAGE_ID), pending)
        assert outcome.problem is None
        await uow.commit()
    assert (await world.task(task_id)).notion_page_id is None

    await world.later()

    assert (await world.task(task_id)).notion_page_id is not None
    assert len(world.texts) == 1


# --- found out by the queue ----------------------------------------------------------------------


async def test_a_change_refused_before_the_poll_noticed_stops_the_queue(world: Watched) -> None:
    [task_id] = await world.sent("Купить хлеб")
    world.notion.rename(TASKS, "Приоритет", "Важность")
    await world.change(task_id, title="Купить молоко", priority=TaskPriority.HIGH)
    world.notion.requests.clear()

    await world.later(1)
    await world.sync.warn_schema()

    assert len(world.notion.writes()) == 1  # no property is sent on its own after that
    [row] = await world.rows()
    assert row.last_error is None
    [message] = world.texts
    assert "«Приоритет»" in message


async def test_a_new_page_refused_stops_the_queue(world: Watched) -> None:
    await world.sent("Купить хлеб")
    world.notion.rename(TASKS, "Приоритет", "Важность")
    added = await world.add("Новая задача")

    await world.later(1)
    await world.sync.warn_schema()

    [row] = await world.rows()
    assert row.last_error is None
    assert len(world.texts) == 1

    world.notion.rename(TASKS, "Важность", "Приоритет")
    await world.turn()
    await world.turn()

    assert (await world.task(added)).notion_page_id is not None
    assert len(world.notion.of(TASKS)) == 2


async def test_a_later_edit_of_the_owner_is_not_overwritten(world: Watched) -> None:
    """The page cannot be read before a waiting change is sent: nothing is sent then."""
    [task_id] = await world.sent("Купить хлеб")
    await world.change(task_id, title="Из бота")
    world.clock.at += timedelta(seconds=300)
    await world.edit(task_id, Название=title("Из Notion"))
    world.notion.rename(TASKS, "Приоритет", "Важность")
    world.notion.requests.clear()

    await world.later(120)

    assert world.notion.writes() == []

    world.notion.rename(TASKS, "Важность", "Приоритет")
    await world.turn()
    await world.turn()

    assert (await world.task(task_id)).title == "Из Notion"
    assert (await world.page(task_id))["Название"]["title"][0]["text"]["content"] == "Из Notion"


# --- a field made anew is empty ------------------------------------------------------------------


async def test_a_field_made_anew_is_filled_again_and_erases_nothing(world: Watched) -> None:
    first = await world.add("Купить хлеб", due_at=DUE, due_has_time=True, description="свежий")
    second = await world.add("Позвонить в банк", due_at=DUE, due_has_time=True)
    await world.turn()
    await world.turn(600)
    world.notion.drop(TASKS, "Дедлайн")
    world.notion.drop(TASKS, "Описание")
    await world.turn()
    world.notion.create(TASKS, "Дедлайн", "date")
    world.notion.create(TASKS, "Описание", "rich_text")
    # The pages are edited, so the poll reads them; one new field is filled by the owner.
    await world.edit(first, Приоритет=choice("Высокий"))
    await world.edit(second, Описание=rich("вписано в Notion"))

    await world.turn()
    await world.turn()

    one, two = await world.task(first), await world.task(second)
    assert (one.due_at, one.description, one.priority) == (DUE, "свежий", TaskPriority.HIGH)
    assert (two.due_at, two.description) == (DUE, "вписано в Notion")
    for task_id in (first, second):
        assert (await world.page(task_id))["Дедлайн"]["date"] is not None
    page = await world.page(first)
    assert page["Описание"]["rich_text"][0]["text"]["content"] == "свежий"
    page = await world.page(second)
    assert page["Описание"]["rich_text"][0]["text"]["content"] == "вписано в Notion"
    assert await world.rows() == []
    assert len(world.texts) == 1


async def test_a_field_made_anew_between_two_polls_is_filled_too(world: Watched) -> None:
    task_id = await world.add(due_at=DUE, due_has_time=True)
    await world.turn()
    await world.turn(600)
    world.notion.drop(TASKS, "Дедлайн")
    world.notion.create(TASKS, "Дедлайн", "date")
    await world.edit(task_id, Приоритет=choice("Высокий"))

    await world.turn()
    await world.turn()

    assert (await world.task(task_id)).due_at == DUE
    assert (await world.page(task_id))["Дедлайн"]["date"] is not None
    assert world.texts == []


# --- the message and the cost --------------------------------------------------------------------


async def test_a_message_that_did_not_get_through_is_sent_later_once(world: Watched) -> None:
    await world.sent("Купить хлеб")
    world.notion.rename(TASKS, "Приоритет", "Важность")
    world.telegram.down = 2

    for _ in range(10):
        await world.turn(600)

    assert len(world.texts) == 1


async def test_a_field_back_before_the_message_got_through_is_not_told(world: Watched) -> None:
    await world.sent("Купить хлеб")
    world.notion.rename(TASKS, "Приоритет", "Важность")
    world.telegram.down = 1
    await world.turn()
    world.notion.rename(TASKS, "Важность", "Приоритет")

    for _ in range(5):
        await world.turn(600)

    assert world.texts == []


async def test_a_check_is_one_request_for_each_database(world: Watched) -> None:
    await world.sent("Купить хлеб")
    world.notion.requests.clear()

    await world.turn()

    checks = [r for r in world.notion.made("GET") if "/data_sources/" in r.url.path]
    assert len(checks) == 2
    assert world.notion.made("GET", "/v1/databases") == []


async def test_the_bot_as_built_sends_the_message(world: Watched, migrated: str) -> None:
    await world.sent("Купить хлеб")
    world.notion.rename(TASKS, "Приоритет", "Важность")
    world.telegram.down = 1  # found out, and the message is still to be sent
    await world.turn()
    assert world.texts == []
    components = main.build(
        settings(database_url=migrated, notion_token=TOKEN, notion_parent_page_id=PAGE_ID)
    )
    try:
        assert components.sync is not None
        components.bot.session = world.telegram
        components.sync._clock = world.clock
        await components.sync.warn_schema()
    finally:
        await main.close(components)

    assert len(world.texts) == 1
