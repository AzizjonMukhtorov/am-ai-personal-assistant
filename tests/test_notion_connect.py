"""F-49: `connect_notion` creates the «Задачи» and «Проекты» databases on the owner's page.

It runs only on a button in `/settings`. Running it again, or after a failure in the middle,
never leaves a second copy of a database. Without a token the bot works and nothing is sent.
The token goes to Notion and nowhere else. Notion here is `tests/fake_notion.py`.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from aiogram.methods import AnswerCallbackQuery, EditMessageText
from pydantic import SecretStr
from sqlalchemy import text

from app.ai.client import AIReply
from app.bot.handlers import settings as settings_handlers
from app.db.models import TaskKind, TaskPriority, TaskSource, TaskStatus, UserSettings
from app.log import JsonFormatter
from app.main import build, close
from app.notion import mapping
from app.notion.client import NotionClient
from app.notion.connect import NotionProblem, NotionSetup
from app.services.errors import NotionNotConfigured
from app.services.notion.service import connect_notion
from app.services.uow import UnitOfWork
from tests.fake_notion import PAGE_ID, TOKEN, VERSION, FakeNotion, secret_token
from tests.test_evening_briefing import Factory
from tests.test_main import settings
from tests.test_search import stranger_id
from tests.test_settings import press, requests, stored
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    FakeAI,
    Harness,
    callback_data,
    migrated,
    owner_id,
    session_factory,
)

CATEGORY_NAMES = "SELECT name FROM categories WHERE user_id IS NULL ORDER BY sort_order"
TASK_PROPERTIES = {
    "Название": "title",
    "Описание": "rich_text",
    "Статус": "select",
    "Приоритет": "select",
    "Тип": "select",
    "Категория": "select",
    "Проекты": "relation",
    "Дедлайн": "date",
    "Источник": "select",
    "Создана": "date",
    "Выполнена": "date",
}
PROJECT_PROPERTIES = {
    "Название": "title",
    "Псевдонимы": "rich_text",
    "Категория": "select",
    "Статус": "select",
    "Описание": "rich_text",
    "Задачи": "relation",
}


@dataclass
class Notion:
    fake: FakeNotion
    setup: NotionSetup
    waits: list[float]


def make_setup(
    fake: FakeNotion, http: httpx.AsyncClient, *, page: str = PAGE_ID, token: str = TOKEN
) -> tuple[NotionSetup, list[float]]:
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    client = NotionClient(SecretStr(token), http, sleep=sleep)
    return NotionSetup(client, page), waits


@pytest.fixture
async def notion() -> AsyncIterator[Notion]:
    fake = FakeNotion()
    async with fake.http() as http:
        setup, waits = make_setup(fake, http)
        yield Notion(fake, setup, waits)


async def connect(factory: Factory, setup: NotionSetup | None) -> Any:
    async with UnitOfWork(factory, await owner_id(factory)) as uow:
        outcome = await connect_notion(uow, setup)
        await uow.commit()
    return outcome


async def saved(factory: Factory) -> tuple[bool, str | None, str | None]:
    row: UserSettings = await stored(factory)
    return row.notion_enabled, row.notion_tasks_db_id, row.notion_projects_db_id


def ids(fake: FakeNotion) -> tuple[bool, str, str]:
    return True, fake.database("Задачи")["id"], fake.database("Проекты")["id"]


def types(fake: FakeNotion, title: str) -> dict[str, str]:
    return {name: prop["type"] for name, prop in fake.properties(title).items()}


def options(fake: FakeNotion, title: str, name: str) -> list[str]:
    return [option["name"] for option in fake.properties(title)[name]["select"]["options"]]


# --- the databases ----------------------------------------------------------------------------


async def test_both_databases_are_created_on_the_page_and_saved(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
) -> None:
    other = await stranger_id(session_factory)

    outcome = await connect(session_factory, notion.setup)

    assert outcome.problem is None
    assert sorted(outcome.created) == ["Задачи", "Проекты"]
    assert notion.fake.titles() == ["Задачи", "Проекты"]
    for title in ("Задачи", "Проекты"):
        assert notion.fake.database(title)["parent"]["page_id"] == PAGE_ID
    assert await saved(session_factory) == ids(notion.fake)
    theirs = await stored(session_factory, other)
    assert (theirs.notion_enabled, theirs.notion_tasks_db_id) == (False, None)


async def test_fields_are_those_of_the_documented_table(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
) -> None:
    await connect(session_factory, notion.setup)

    assert types(notion.fake, "Задачи") == TASK_PROPERTIES  # «Создана» is a Date (ADR-027)
    assert types(notion.fake, "Проекты") == PROJECT_PROPERTIES
    relation = notion.fake.properties("Задачи")["Проекты"]["relation"]
    assert relation["data_source_id"] == notion.fake.source("Проекты")["id"]
    back = notion.fake.properties("Проекты")["Задачи"]["relation"]
    assert back["data_source_id"] == notion.fake.source("Задачи")["id"]


async def test_select_options_are_the_names_the_conversion_writes(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
) -> None:
    await connect(session_factory, notion.setup)
    async with session_factory() as session:
        categories = list(await session.scalars(text(CATEGORY_NAMES)))

    fake = notion.fake
    assert options(fake, "Задачи", "Статус") == list(mapping.TASK_STATUS_LABELS.values())
    assert options(fake, "Задачи", "Приоритет") == list(mapping.PRIORITY_LABELS.values())
    assert options(fake, "Задачи", "Тип") == list(mapping.KIND_LABELS.values())
    assert options(fake, "Задачи", "Источник") == list(mapping.SOURCE_LABELS.values())
    assert options(fake, "Задачи", "Категория") == categories
    assert options(fake, "Проекты", "Категория") == categories
    assert options(fake, "Проекты", "Статус") == list(mapping.PROJECT_STATUS_LABELS.values())


async def test_every_written_property_exists_with_its_type(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
) -> None:
    await connect(session_factory, notion.setup)
    now = datetime(2026, 3, 6, 9, 30, tzinfo=UTC)
    task = mapping.TaskFields(
        title="Отчёт",
        description="текст",
        status=TaskStatus.DONE,
        priority=TaskPriority.HIGH,
        kind=TaskKind.TASK,
        category_id=1,
        project_ids=(),
        due_at=now,
        due_has_time=True,
        source=TaskSource.TEXT,
        completed_at=now,
        created_at=now,
    )
    refs = mapping.Refs(categories={1: "Personal"}, project_pages={}, zone=ZoneInfo("UTC"))

    written = mapping.task_properties(task, refs)

    assert {name: next(iter(value)) for name, value in written.items()} == types(
        notion.fake, "Задачи"
    )


async def test_requests_are_signed_and_pin_the_api_version(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
) -> None:
    await connect(session_factory, notion.setup)

    assert notion.fake.requests
    for request in notion.fake.requests:
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        assert request.headers["Notion-Version"] == VERSION
        assert request.url.host == "api.notion.com"


@pytest.mark.parametrize(
    "page",
    [
        "01234567-89ab-cdef-0123-456789abcdef",
        f"https://www.notion.so/workspace/Moi-zadachi-{PAGE_ID}?pvs=4",
        f"  https://app.notion.com/p/{PAGE_ID}  ",
    ],
    ids=["dashes", "link with a title", "link"],
)
async def test_page_may_be_given_as_a_link(
    session_factory: Factory,  # noqa: F811
    page: str,
) -> None:
    fake = FakeNotion()
    async with fake.http() as http:
        setup, _ = make_setup(fake, http, page=page)

        assert (await connect(session_factory, setup)).problem is None

    assert fake.titles() == ["Задачи", "Проекты"]


@pytest.mark.parametrize("page", ["моя страница", "12345", "https://www.notion.so/", "../users"])
async def test_broken_page_id_sends_nothing(
    session_factory: Factory,  # noqa: F811
    page: str,
) -> None:
    fake = FakeNotion()
    async with fake.http() as http:
        setup, _ = make_setup(fake, http, page=page)

        outcome = await connect(session_factory, setup)

    assert outcome.problem is NotionProblem.BAD_PAGE_ID
    assert fake.requests == []


# --- again, and after a failure ---------------------------------------------------------------


async def test_second_run_creates_nothing(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
) -> None:
    await connect(session_factory, notion.setup)
    before = await saved(session_factory)

    outcome = await connect(session_factory, notion.setup)

    assert (outcome.problem, outcome.created) == (None, [])
    assert len(notion.fake.made("POST")) == 2
    assert await saved(session_factory) == before


async def test_two_presses_at_once_create_one_pair(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
) -> None:
    await owner_id(session_factory)

    first, second = await asyncio.gather(
        connect(session_factory, notion.setup), connect(session_factory, notion.setup)
    )

    assert first.problem is None and second.problem is None
    assert notion.fake.titles() == ["Задачи", "Проекты"]
    assert await saved(session_factory) == ids(notion.fake)


@pytest.mark.parametrize("title", ["Проекты", "Задачи"])
async def test_failed_creation_is_finished_by_the_next_run(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
    title: str,
) -> None:
    notion.fake.fail("POST", "/v1/databases", status=500, title=title)

    outcome = await connect(session_factory, notion.setup)

    assert outcome.problem is NotionProblem.UNAVAILABLE
    assert (await saved(session_factory))[0] is False
    assert (await connect(session_factory, notion.setup)).problem is None
    assert notion.fake.titles() == ["Задачи", "Проекты"]
    assert await saved(session_factory) == ids(notion.fake)


@pytest.mark.parametrize("title", ["Проекты", "Задачи"])
async def test_lost_answer_leaves_no_second_database(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
    title: str,
) -> None:
    notion.fake.fail("POST", "/v1/databases", error=httpx.ReadTimeout, after=True, title=title)

    assert (await connect(session_factory, notion.setup)).problem is NotionProblem.UNAVAILABLE
    assert (await connect(session_factory, notion.setup)).problem is None

    assert notion.fake.titles() == ["Задачи", "Проекты"]
    assert await saved(session_factory) == ids(notion.fake)


async def test_databases_left_by_a_lost_transaction_are_found(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
) -> None:
    async with UnitOfWork(session_factory, await owner_id(session_factory)) as uow:
        await connect_notion(uow, notion.setup)  # never committed

    outcome = await connect(session_factory, notion.setup)

    assert (outcome.problem, outcome.created) == (None, [])
    assert notion.fake.titles() == ["Задачи", "Проекты"]
    assert await saved(session_factory) == ids(notion.fake)


async def test_found_among_many_blocks(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
) -> None:
    notion.fake.page_size = 1
    async with UnitOfWork(session_factory, await owner_id(session_factory)) as uow:
        await connect_notion(uow, notion.setup)

    await connect(session_factory, notion.setup)

    assert notion.fake.titles() == ["Задачи", "Проекты"]


async def test_the_owners_own_database_of_the_same_name_is_left_alone(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
) -> None:
    own = notion.fake.add_database("Задачи", {"Name": {"title": {}}})

    assert (await connect(session_factory, notion.setup)).problem is None

    enabled, tasks_id, _ = await saved(session_factory)
    assert enabled and tasks_id != own
    assert notion.fake.titles() == ["Задачи", "Задачи", "Проекты"]
    assert notion.fake.made("PATCH") == []


async def test_back_relation_gets_its_name(session_factory: Factory) -> None:  # noqa: F811
    fake = FakeNotion(names_synced=False)
    async with fake.http() as http:
        setup, _ = make_setup(fake, http)

        assert (await connect(session_factory, setup)).problem is None

    assert types(fake, "Проекты") == PROJECT_PROPERTIES


async def test_failed_naming_of_the_back_relation_is_finished_later(
    session_factory: Factory,  # noqa: F811
) -> None:
    fake = FakeNotion(names_synced=False)
    fake.fail("PATCH", "/v1/data_sources/", status=500, times=1)
    async with fake.http() as http:
        setup, _ = make_setup(fake, http)

        assert (await connect(session_factory, setup)).problem is NotionProblem.UNAVAILABLE
        assert (await connect(session_factory, setup)).problem is None

    assert types(fake, "Проекты") == PROJECT_PROPERTIES
    assert fake.titles() == ["Задачи", "Проекты"]


@pytest.mark.parametrize("gone", ["trash", "deleted"])
async def test_a_missing_base_of_a_connected_bot_is_reported_not_recreated(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
    gone: str,
) -> None:
    await connect(session_factory, notion.setup)
    before = await saved(session_factory)
    database = notion.fake.database("Задачи")
    if gone == "trash":
        database["in_trash"] = True
    else:
        del notion.fake.databases[database["id"]]
        notion.fake.pages[PAGE_ID].remove(database["id"])

    outcome = await connect(session_factory, notion.setup)

    assert (outcome.problem, outcome.base) == (NotionProblem.BASE_MISSING, "Задачи")
    assert len(notion.fake.made("POST")) == 2
    assert await saved(session_factory) == before


async def test_a_base_deleted_before_the_connection_was_complete_is_created_again(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
) -> None:
    notion.fake.fail("POST", "/v1/databases", status=500, title="Задачи")
    await connect(session_factory, notion.setup)
    notion.fake.database("Проекты")["in_trash"] = True

    outcome = await connect(session_factory, notion.setup)

    assert outcome.problem is None
    assert sorted(outcome.created) == ["Задачи", "Проекты"]
    enabled, _, projects_id = await saved(session_factory)
    assert enabled and not notion.fake.databases[projects_id]["in_trash"]


# --- Notion refuses or is away ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("failure", "problem"),
    [
        ({"status": 401}, NotionProblem.UNAUTHORIZED),
        ({"status": 403}, NotionProblem.FORBIDDEN),
        ({"status": 404}, NotionProblem.PAGE_NOT_FOUND),
        ({"status": 400}, NotionProblem.REJECTED),
        ({"status": 503}, NotionProblem.UNAVAILABLE),
        ({"error": httpx.ConnectError}, NotionProblem.UNAVAILABLE),
        ({"error": httpx.ReadTimeout}, NotionProblem.UNAVAILABLE),
    ],
    ids=["token", "rights", "page", "rejected", "server", "no network", "timeout"],
)
async def test_errors_are_named_and_enable_nothing(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
    failure: dict[str, Any],
    problem: NotionProblem,
) -> None:
    notion.fake.fail("GET", "/v1/", times=100, **failure)

    outcome = await connect(session_factory, notion.setup)

    assert outcome.problem is problem
    assert notion.fake.made("POST") == []
    assert await saved(session_factory) == (False, None, None)


async def test_answer_that_is_not_json_is_an_outage(session_factory: Factory) -> None:  # noqa: F811
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text="<html>"))
    ) as http:
        setup, _ = make_setup(FakeNotion(), http)

        outcome = await connect(session_factory, setup)

    assert outcome.problem is NotionProblem.UNAVAILABLE


async def test_rate_limit_is_waited_out(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
) -> None:
    notion.fake.fail("POST", "/v1/databases", status=429, retry_after="7")

    assert (await connect(session_factory, notion.setup)).problem is None

    assert notion.waits == [7]
    assert notion.fake.titles() == ["Задачи", "Проекты"]


async def test_creation_is_not_repeated_after_a_server_error(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
) -> None:
    notion.fake.fail("POST", "/v1/databases", status=502, times=100)

    await connect(session_factory, notion.setup)

    assert len(notion.fake.made("POST")) == 1  # it may have been carried out


async def test_reading_is_repeated_after_a_short_outage(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
) -> None:
    notion.fake.fail("GET", "/v1/blocks/", status=503)

    assert (await connect(session_factory, notion.setup)).problem is None
    assert len(notion.waits) == 1


# --- without a token --------------------------------------------------------------------------


async def test_without_a_token_nothing_is_connected(session_factory: Factory) -> None:  # noqa: F811
    with pytest.raises(NotionNotConfigured):
        await connect(session_factory, None)

    assert await saved(session_factory) == (False, None, None)


@pytest.mark.parametrize(
    "values",
    [{}, {"notion_token": TOKEN}, {"notion_parent_page_id": PAGE_ID}],
    ids=["nothing", "no page", "no token"],
)
async def test_application_starts_with_notion_switched_off(values: dict[str, str]) -> None:
    components = build(settings(**values))
    try:
        assert components.dispatcher.workflow_data["notion"] is None
    finally:
        await close(components)


async def test_application_with_a_token_can_connect() -> None:
    components = build(settings(notion_token=TOKEN, notion_parent_page_id=PAGE_ID))
    try:
        assert isinstance(components.dispatcher.workflow_data["notion"], NotionSetup)
    finally:
        await close(components)


# --- the token --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("token", "failure"),
    [
        (TOKEN, None),
        (TOKEN, {"status": 401}),
        (TOKEN, {"error": httpx.ConnectError}),
        (f"{TOKEN}»", None),  # not a legal header value
    ],
    ids=["success", "refused", "no network", "not ascii"],
)
async def test_token_is_in_no_log_outcome_or_table(
    session_factory: Factory,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
    token: str,
    failure: dict[str, Any] | None,
) -> None:
    caplog.set_level(logging.DEBUG)
    fake = FakeNotion()
    if failure:
        fake.fail("GET", "/v1/", times=100, **failure)
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake._handle)) as http:
        setup, _ = make_setup(fake, http, token=token)

        outcome = await connect(session_factory, setup)

    # Formatted without the list of secrets: they must not get there in the first place.
    formatter = JsonFormatter()
    logged = "\n".join(formatter.format(record) for record in caplog.records)
    async with session_factory() as session:
        row = str((await session.execute(text("SELECT * FROM user_settings"))).all())
    for where in (logged, repr(outcome), row, repr(setup)):
        assert TOKEN not in where


async def test_library_error_that_quotes_the_header_is_not_passed_on(
    session_factory: Factory,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    def refuse(request: httpx.Request) -> httpx.Response:
        # What httpx says about a token with a line break in it.
        value = request.headers["Authorization"]
        raise httpx.LocalProtocolError(f"Illegal header value {value!r}", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as http:
        setup, _ = make_setup(FakeNotion(), http)

        outcome = await connect(session_factory, setup)

    assert outcome.problem is not None
    formatter = JsonFormatter()
    assert TOKEN not in "\n".join(formatter.format(record) for record in caplog.records)
    assert TOKEN not in repr(outcome)


# --- /settings --------------------------------------------------------------------------------


def bot_with(factory: Factory, setup: NotionSetup | None) -> Harness:
    harness = Harness(factory, FakeAI(AIReply(ok=False)))
    harness.dispatcher.workflow_data["notion"] = setup
    harness.dispatcher.include_router(settings_handlers.create_router())
    return harness


async def test_settings_offers_to_connect_and_touches_notion_only_on_the_button(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
) -> None:
    harness = bot_with(session_factory, notion.setup)

    await harness.say("/settings")

    [message] = harness.sent()
    assert "set:notion" in callback_data(message)
    assert "Notion: не подключён" in message.text
    assert notion.fake.requests == []


async def test_button_connects_and_says_so(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
) -> None:
    harness = bot_with(session_factory, notion.setup)

    await press(harness, "set:notion")

    assert notion.fake.titles() == ["Задачи", "Проекты"]
    assert await saved(session_factory) == ids(notion.fake)
    assert len(requests(harness, AnswerCallbackQuery)) == 1
    [message] = harness.sent()
    assert "«Задачи»" in message.text and "«Проекты»" in message.text
    assert "Notion: подключён" in requests(harness, EditMessageText)[-1].text

    await press(harness, "set:notion")

    assert len(notion.fake.made("POST")) == 2
    assert "уже" in harness.sent()[-1].text


async def test_button_without_a_token_explains_what_to_set(
    session_factory: Factory,  # noqa: F811
) -> None:
    harness = bot_with(session_factory, None)

    await harness.say("/settings")
    [message] = harness.sent()
    assert "Notion: выключен" in message.text

    await press(harness, "set:notion")

    [answer] = requests(harness, AnswerCallbackQuery)
    assert answer.show_alert
    assert "NOTION_TOKEN" in answer.text and "NOTION_PARENT_PAGE_ID" in answer.text
    assert len(answer.text) <= 200  # the limit of a button answer
    assert await saved(session_factory) == (False, None, None)


@pytest.mark.parametrize(
    ("failure", "words"),
    [
        ({"status": 401}, "NOTION_TOKEN"),
        ({"status": 403}, "прав"),
        ({"status": 404}, "Подключения"),
        ({"error": httpx.ConnectError}, "позже"),
        ({"status": 400}, "NOTION_PARENT_PAGE_ID"),
    ],
    ids=["token", "rights", "page", "no network", "rejected"],
)
async def test_owner_is_told_what_is_wrong_and_the_bot_goes_on(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
    failure: dict[str, Any],
    words: str,
) -> None:
    notion.fake.fail("GET", "/v1/", times=100, **failure)
    harness = bot_with(session_factory, notion.setup)

    await press(harness, "set:notion")

    [message] = harness.sent()
    assert words in message.text
    assert "English" not in message.text and TOKEN not in message.text
    await harness.say("/settings")
    assert "Notion: не подключён" in harness.sent()[-1].text


async def test_missing_base_is_named(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
) -> None:
    harness = bot_with(session_factory, notion.setup)
    await press(harness, "set:notion")
    notion.fake.database("Проекты")["in_trash"] = True

    await press(harness, "set:notion")

    assert "«Проекты»" in harness.sent()[-1].text
    assert "корзин" in harness.sent()[-1].text


async def test_button_with_extra_data_changes_nothing(
    session_factory: Factory,  # noqa: F811
    notion: Notion,
) -> None:
    harness = bot_with(session_factory, notion.setup)

    await press(harness, "set:notion:now")

    assert notion.fake.requests == []
    assert len(requests(harness, AnswerCallbackQuery)) == 1


def test_fake_answers_only_signed_requests() -> None:
    # Guard: the tests above would pass vacuously if the fake accepted anything.
    request = httpx.Request("GET", f"https://api.notion.com/v1/blocks/{PAGE_ID}/children")

    assert FakeNotion()._handle(request).status_code == 401
    assert secret_token().get_secret_value() == TOKEN
