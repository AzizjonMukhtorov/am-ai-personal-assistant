"""F-49, the owner's decision of 2026-12-25: «Создать базы заново».

A connected database that was deleted from Notion for good is made anew only on a button of
its own, after a confirmation, and is filled from the bot's database by the queue (F-50).
Nothing doubles: neither databases nor pages, whatever is pressed twice or broken off.
"""

# ruff: noqa: RUF001 - Russian property names and select values.

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from aiogram.methods import AnswerCallbackQuery, EditMessageText
from sqlalchemy import select, text

from app.bot import texts
from app.db.models import Task, UserSettings
from app.notion.client import NotionClient
from app.notion.connect import NotionSetup
from app.services.undo.service import undo
from tests.fake_notion import PAGE_ID, secret_token
from tests.fake_notion_pages import PagedNotion
from tests.test_notion_connect import bot_with
from tests.test_notion_queue import (  # noqa: F401 - pytest fixtures
    Factory,
    World,
    factory,
    linked,
    migrated,
    title_of,
    titles,
)
from tests.test_settings import press, requests
from tests.test_text_message import Harness, callback_data, owner_id

OFFER = "set:rebase"


class FragileNotion(PagedNotion):
    """Databases can be deleted for good; a relation takes only pages of its own target."""

    def delete(self, title: str) -> None:
        database = self.database(title)
        source = database["data_sources"][0]["id"]
        del self.databases[database["id"]]
        del self.sources[source]
        self.pages[PAGE_ID].remove(database["id"])
        self.made_pages = {k: p for k, p in self.made_pages.items() if p["source"] != source}

    def _answer(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")[1:]
        if parts[0] == "pages" and request.method in ("POST", "PATCH"):
            links = json.loads(request.content)["properties"].get("Проекты", {}).get("relation", [])
            source = (
                json.loads(request.content)["parent"]["data_source_id"]
                if request.method == "POST"
                else self.made_pages.get(parts[1], {}).get("source")
            )
            if links and source in self.sources:
                target = self.sources[source]["properties"]["Проекты"]["relation"]["data_source_id"]
                known = {k for k, p in self.made_pages.items() if p["source"] == target}
                if not {link["id"] for link in links} <= known:
                    return httpx.Response(400, json={"code": "validation_error"})
        return super()._answer(request)

    def _rename(self, source_id: str, body: dict[str, Any]) -> httpx.Response:
        rest = {}
        for name, change in body["properties"].items():
            if "relation" in change:
                self._add_property(source_id, name, change)  # another target
            else:
                rest[name] = change
        return super()._rename(source_id, {"properties": rest})


class Owner(World):
    """The owner in Telegram, their Notion and the worker of the queue."""

    fake: FragileNotion

    def __init__(self, factory: Factory) -> None:  # noqa: F811
        super().__init__(factory)
        # The handlers live by the real clock.
        self.clock.at = datetime.now(UTC)
        self.fake = FragileNotion(self.clock.now)
        self.http = self.fake.http()
        self.restart()

    def restart(self) -> None:
        """What a new process of the bot has in memory."""
        self.client = NotionClient(secret_token(), self.http, sleep=self.sleep)
        self.sync = self.worker()
        self.harness: Harness = bot_with(self.factory, NotionSetup(self.client, PAGE_ID))

    async def fill(self) -> None:
        """Two projects, tasks with and without them, one done and one deleted."""
        self.first = await self.add_project("Юпитер")
        self.second = await self.add_project("Марс")
        self.linked = await self.add("С проектом", project_ids=[self.first])
        self.both = await self.add("С двумя", project_ids=[self.first, self.second])
        self.plain = await self.add("Без проекта")
        self.closed = await self.add("Сделана", project_ids=[self.second])
        await self.done(self.closed)
        self.deleted = await self.add("Удалена", project_ids=[self.first])
        await self.sync.run_once()
        await self.remove(self.deleted)
        await self.later(1)
        assert await self.rows() == []
        assert len(self.fake.of("Задачи")) == 5

    async def press(self, data: str) -> None:
        await press(self.harness, data)

    def buttons(self) -> list[str]:
        """Under the `/settings` message after the last press."""
        return callback_data(requests(self.harness, EditMessageText)[-1])

    async def confirmation(self) -> str:
        """Check Notion, ask for new databases; the data of the confirming button."""
        await self.press("set:notion")
        assert OFFER in self.buttons()
        await self.press(OFFER)
        [confirm, reject] = callback_data(self.harness.sent()[-1])
        assert confirm.startswith(f"{OFFER}:") and reject.startswith("reject:")
        return confirm

    async def send_all(self) -> None:
        for _ in range(30):
            await self.later(60)

    def ids(self) -> dict[str, str]:
        return {title: self.fake.database(title)["id"] for title in ("Задачи", "Проекты")}

    async def stored(self) -> dict[str, str | None]:
        async with self.factory() as session:
            row = await session.get(UserSettings, self.user_id)
        assert row is not None and row.notion_enabled
        return {"Задачи": row.notion_tasks_db_id, "Проекты": row.notion_projects_db_id}

    async def page_ids(self) -> dict[int, str | None]:
        async with self.factory() as session:
            rows = await session.execute(select(Task.id, Task.notion_page_id))
            return dict(rows.tuples().all())

    async def check(self, *, tasks: int) -> None:
        """One pair of databases with every record in it once and rightly linked."""
        assert self.fake.titles() == ["Задачи", "Проекты"]
        assert await self.stored() == self.ids()
        assert await self.rows() == []
        assert len(self.fake.of("Задачи")) == tasks
        assert sorted(title_of(p["properties"]) for p in self.fake.of("Проекты")) == [
            "Марс",
            "Юпитер",
        ]
        first = (await self.project(self.first)).notion_page_id
        second = (await self.project(self.second)).notion_page_id
        for task_id, wanted in (
            (self.linked, {first}),
            (self.both, {first, second}),
            (self.plain, set()),
            (self.closed, {second}),
        ):
            assert set(linked(await self.page(task_id))) == wanted
        assert (await self.page(self.closed))["Статус"] == {"select": {"name": "Выполнено"}}


@pytest.fixture
async def owner(factory: Factory) -> AsyncIterator[Owner]:  # noqa: F811
    made = Owner(factory)
    made.user_id = await owner_id(factory)
    await made.connect()
    yield made
    await made.http.aclose()


# --- when the button is there ------------------------------------------------------------------


async def test_button_appears_when_the_check_finds_the_base_gone(owner: Owner) -> None:
    await owner.harness.say("/settings")
    assert OFFER not in callback_data(owner.harness.sent()[-1])

    owner.fake.delete("Задачи")
    await owner.press("set:notion")

    assert OFFER in owner.buttons()
    assert "«Задачи»" in owner.harness.sent()[-1].text
    assert texts.BUTTON_NOTION_RECREATE in owner.harness.sent()[-1].text
    await owner.harness.say("/settings")
    assert OFFER in callback_data(owner.harness.sent()[-1])
    await owner.press("set:tz")
    await owner.press("set:home")
    assert OFFER in owner.buttons()
    # «Проверить Notion» itself makes nothing.
    assert owner.fake.made("POST") == []


@pytest.mark.parametrize(
    "failure",
    [
        {"status": 401},
        {"status": 403},
        {"status": 429},
        {"status": 503},
        {"status": 400},
        {"error": httpx.ConnectError},
        {"error": httpx.ReadTimeout},
    ],
    ids=["token", "rights", "limit", "server", "rejected", "no network", "timeout"],
)
async def test_failure_of_another_kind_offers_nothing(owner: Owner, failure: Any) -> None:
    owner.fake.fail("GET", "/v1/databases/", times=100, **failure)

    await owner.press("set:notion")
    assert OFFER not in owner.buttons()

    await owner.press(OFFER)  # e.g. under an old message
    assert callback_data(owner.harness.sent()[-1]) == []
    assert owner.fake.made("POST") == []


async def test_base_in_the_trash_is_to_be_restored(owner: Owner) -> None:
    owner.fake.database("Задачи")["in_trash"] = True

    await owner.press("set:notion")

    assert OFFER not in owner.buttons()
    assert "корзин" in owner.harness.sent()[-1].text


async def test_one_base_gone_and_the_other_in_the_trash_offers_nothing_yet(owner: Owner) -> None:
    owner.fake.delete("Проекты")
    owner.fake.database("Задачи")["in_trash"] = True

    await owner.press("set:notion")

    assert OFFER not in owner.buttons()
    assert "«Задачи»" in owner.harness.sent()[-1].text


async def test_lost_access_to_the_whole_page_offers_nothing(owner: Owner) -> None:
    owner.fake.fail("GET", "/v1/", status=404, times=100)

    await owner.press("set:notion")

    assert OFFER not in owner.buttons()
    assert "NOTION_PARENT_PAGE_ID" in owner.harness.sent()[-1].text


async def test_button_goes_when_the_base_is_back(owner: Owner) -> None:
    owner.fake.fail("GET", f"/v1/databases/{owner.ids()['Задачи']}", status=404)
    await owner.press("set:notion")
    assert OFFER in owner.buttons()

    await owner.press("set:notion")

    assert OFFER not in owner.buttons()
    await owner.harness.say("/settings")
    assert OFFER not in callback_data(owner.harness.sent()[-1])


async def test_not_connected_bot_does_not_connect_by_this_button(owner: Owner) -> None:
    async with owner.factory() as session:
        await session.execute(
            text(
                "UPDATE user_settings SET notion_enabled = false,"
                " notion_tasks_db_id = NULL, notion_projects_db_id = NULL"
            )
        )
        await session.commit()

    await owner.press(OFFER)

    assert owner.fake.requests == []
    assert len(requests(owner.harness, AnswerCallbackQuery)) == 1


@pytest.mark.parametrize("data", [f"{OFFER}:", f"{OFFER}:1", f"{OFFER}:now:x"])
async def test_broken_data_changes_nothing(owner: Owner, data: str) -> None:
    await owner.press(data)

    assert owner.fake.requests == []
    assert len(requests(owner.harness, AnswerCallbackQuery)) == 1


# --- the confirmation ----------------------------------------------------------------------------


async def test_nothing_is_made_before_the_confirmation(owner: Owner) -> None:
    await owner.fill()
    owner.fake.delete("Задачи")
    owner.fake.delete("Проекты")
    owner.fake.requests.clear()
    before = await owner.stored(), await owner.page_ids()

    confirm = await owner.confirmation()

    question = owner.harness.sent()[-1].text
    assert "«Задачи»" in question and "«Проекты»" in question
    assert "доступ" in question  # Notion does not tell it from a deletion
    assert owner.fake.made("POST") == owner.fake.made("PATCH") == []

    await owner.press(callback_data(owner.harness.sent()[-1])[1])
    await owner.press(confirm)

    assert owner.fake.made("POST") == owner.fake.made("PATCH") == []
    assert (await owner.stored(), await owner.page_ids()) == before


async def test_expired_confirmation_makes_nothing(owner: Owner) -> None:
    owner.fake.delete("Задачи")
    confirm = await owner.confirmation()
    async with owner.factory() as session:
        await session.execute(text("UPDATE pending_actions SET expires_at = now()"))
        await session.commit()

    await owner.press(confirm)

    assert owner.fake.made("POST") == []
    assert requests(owner.harness, AnswerCallbackQuery)[-1].text == texts.BUTTON_EXPIRED


async def test_base_that_came_back_is_kept(owner: Owner) -> None:
    await owner.fill()
    before = await owner.stored(), await owner.page_ids()
    owner.fake.requests.clear()
    owner.fake.fail("GET", f"/v1/databases/{owner.ids()['Задачи']}", status=404, times=2)
    confirm = await owner.confirmation()

    await owner.press(confirm)
    await owner.send_all()

    assert owner.fake.made("POST") == owner.fake.made("PATCH") == []
    assert (await owner.stored(), await owner.page_ids()) == before
    assert "на месте" in owner.harness.sent()[-1].text


async def test_failed_repeated_check_makes_nothing_and_may_be_tried_again(owner: Owner) -> None:
    await owner.fill()
    owner.fake.delete("Задачи")
    confirm = await owner.confirmation()
    owner.fake.requests.clear()
    owner.fake.fail("GET", "/v1/databases/", status=503, times=3)

    await owner.press(confirm)
    assert owner.fake.made("POST") == []

    await owner.press(confirm)
    await owner.send_all()
    await owner.check(tasks=4)


async def test_only_the_owner_may_press(owner: Owner) -> None:
    owner.fake.delete("Задачи")
    confirm = await owner.confirmation()

    for data in (OFFER, confirm):
        await owner.harness.dispatcher.feed_raw_update(
            owner.harness.bot,
            {
                "update_id": 1000,
                "callback_query": {
                    "id": "1000",
                    "chat_instance": "1",
                    "from": {"id": 777, "is_bot": False, "first_name": "Stranger"},
                    "data": data,
                },
            },
        )

    assert owner.fake.made("POST") == []


# --- the new databases and what gets into them ---------------------------------------------------


@pytest.mark.parametrize(
    "gone", [["Задачи"], ["Проекты"], ["Задачи", "Проекты"]], ids=["tasks", "projects", "both"]
)
async def test_missing_bases_are_made_and_filled_once(owner: Owner, gone: list[str]) -> None:
    await owner.fill()
    before, pages = owner.ids(), await owner.page_ids()
    for title in gone:
        owner.fake.delete(title)
    confirm = await owner.confirmation()
    owner.fake.requests.clear()

    await owner.press(confirm)

    assert len(owner.fake.made("POST", "/v1/databases")) == len(gone)
    answer = owner.harness.sent()[-1].text
    assert all(f"«{title}»" in answer for title in gone)
    assert texts.NOTION_NOT_SENT_YET not in answer
    await owner.send_all()

    # The deleted task is not made again; the page it had in the surviving base stays.
    await owner.check(tasks=4 if "Задачи" in gone else 5)
    for title in ("Задачи", "Проекты"):
        assert (owner.ids()[title] == before[title]) is (title not in gone)
    created = len(owner.fake.made("POST", "/v1/pages"))
    assert created == 4 * ("Задачи" in gone) + 2 * ("Проекты" in gone)
    if "Задачи" not in gone:
        assert await owner.page_ids() == pages
        sent = [set(p) for method, p in owner.fake.writes() if method == "PATCH"]
        assert sent and all(names == {"Проекты"} for names in sent)
    await owner.harness.say("/settings")
    assert OFFER not in callback_data(owner.harness.sent()[-1])


async def test_changes_waiting_for_the_lost_base_come_with_the_new_one(owner: Owner) -> None:
    await owner.fill()
    owner.fake.delete("Задачи")
    await owner.change(owner.plain, title="Новое название")
    await owner.add("Новая")
    for _ in range(5):
        await owner.later(3600)
    assert await owner.rows()

    await owner.press(await owner.confirmation())
    await owner.send_all()

    await owner.check(tasks=5)
    assert sorted(titles(owner)) == [
        "Новая",
        "Новое название",
        "С двумя",
        "С проектом",
        "Сделана",
    ]


async def test_undone_deletion_gets_a_page_in_the_new_base(owner: Owner) -> None:
    await owner.fill()
    owner.fake.delete("Задачи")
    await owner.press(await owner.confirmation())
    await owner.send_all()

    async with owner.factory() as session:
        action = await session.scalar(
            text("SELECT max(id) FROM action_log WHERE entity_id = :id").bindparams(
                id=owner.deleted
            )
        )
    async with owner.uow() as uow:
        await undo(uow, action)
        await uow.commit()
    await owner.send_all()

    await owner.check(tasks=5)
    assert linked(await owner.page(owner.deleted)) == [
        (await owner.project(owner.first)).notion_page_id
    ]


# --- pressed twice, broken off -------------------------------------------------------------------


async def test_double_press_makes_one_pair(owner: Owner) -> None:
    await owner.fill()
    owner.fake.delete("Задачи")
    owner.fake.delete("Проекты")
    confirm = await owner.confirmation()

    await asyncio.gather(owner.press(confirm), owner.press(confirm))
    await owner.press(confirm)
    await owner.send_all()
    await owner.press(confirm)
    await owner.send_all()

    await owner.check(tasks=4)


async def test_confirmation_for_an_earlier_loss_does_not_count_for_a_new_one(owner: Owner) -> None:
    await owner.fill()
    owner.fake.delete("Задачи")
    old = await owner.confirmation()
    await owner.press(await owner.confirmation())
    owner.fake.delete("Задачи")
    owner.fake.requests.clear()

    await owner.press(old)

    assert owner.fake.made("POST") == []


@pytest.mark.parametrize("title", ["Проекты", "Задачи"])
@pytest.mark.parametrize(
    "failure",
    [{"status": 500}, {"error": httpx.ReadTimeout, "after": True}],
    ids=["not made", "answer lost"],
)
@pytest.mark.parametrize("restarted", [False, True], ids=["running", "restarted"])
async def test_failure_in_the_middle_is_finished_by_the_next_press(
    owner: Owner, title: str, failure: dict[str, Any], restarted: bool
) -> None:
    await owner.fill()
    owner.fake.delete("Задачи")
    owner.fake.delete("Проекты")
    confirm = await owner.confirmation()
    owner.fake.fail("POST", "/v1/databases", title=title, **failure)

    await owner.press(confirm)
    await owner.later(60)
    if restarted:
        owner.restart()
    await owner.press(confirm)
    await owner.send_all()

    await owner.check(tasks=4)


@pytest.mark.parametrize("path", ["/v1/databases", "/v1/data_sources", "/v1/pages"])
@pytest.mark.parametrize("gone", [["Проекты"], ["Задачи", "Проекты"]], ids=["projects", "both"])
async def test_stop_in_the_middle_leaves_nothing_twice(
    owner: Owner, path: str, gone: list[str]
) -> None:
    await owner.fill()
    for title in gone:
        owner.fake.delete(title)
    confirm = await owner.confirmation()
    usual, stops = owner.http, [True]

    def stop(request: httpx.Request) -> httpx.Response:
        response = owner.fake._handle(request)
        changing = request.method in ("POST", "PATCH") and not request.url.path.endswith("/query")
        if stops and changing and request.url.path.startswith(path):
            stops.clear()
            raise asyncio.CancelledError  # the process is gone before the answer is stored
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(stop)) as http:
        owner.http = http
        owner.restart()
        try:
            await owner.press(confirm)
            await owner.send_all()
        except asyncio.CancelledError:
            pass
    owner.http = usual
    owner.restart()

    await owner.press(confirm)
    await owner.send_all()

    await owner.check(tasks=4 if "Задачи" in gone else 5)


async def test_page_sent_during_the_change_of_bases_is_not_taken_for_a_new_one(
    owner: Owner,
) -> None:
    await owner.fill()
    late = await owner.add("Опоздавшая", project_ids=[owner.first])
    fake, changed = owner.fake, []

    async def handle(request: httpx.Request) -> httpx.Response:
        response = fake._handle(request)
        if request.method == "POST" and request.url.path == "/v1/pages" and not changed:
            # The page is made, and before the worker stores it the base is deleted and made anew.
            changed.append(True)
            fake.delete("Задачи")
            await owner.press(await owner.confirmation())
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = NotionClient(secret_token(), http, sleep=owner.sleep)
        owner.sync = type(owner.sync)(owner.factory, client, clock=owner.clock, sleep=owner.sleep)
        await owner.sync.run_once()
        assert changed
        await owner.send_all()

    await owner.check(tasks=5)
    assert linked(await owner.page(late)) == [(await owner.project(owner.first)).notion_page_id]


async def test_no_transaction_is_open_while_notion_answers(owner: Owner) -> None:
    await owner.fill()
    owner.fake.delete("Проекты")
    confirm = await owner.confirmation()
    busy: list[int] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        async with owner.factory() as session:
            found = await session.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND state LIKE 'idle in%'"
                )
            )
            busy.append(found or 0)
        return owner.fake._handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        usual, owner.http = owner.http, http
        owner.restart()
        await owner.press(confirm)
        owner.http = usual
        owner.restart()

    assert busy and set(busy) == {0}
    await owner.send_all()
    await owner.check(tasks=5)
