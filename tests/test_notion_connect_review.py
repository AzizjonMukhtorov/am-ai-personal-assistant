"""Review of F-49: the token in library logs, presses that overlap, an old button.

Also the requirements of ADR-028 that had no test: what is stored after half a failure,
which refusals are repeated and which are reported, answers of an unexpected shape.
"""

import asyncio
import logging
from typing import Any

import httpx
import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery, EditMessageText
from pydantic import SecretStr
from sqlalchemy import text

from app.log import JsonFormatter, secrets_from_settings
from app.notion import client as client_module
from app.notion.client import NotionClient, NotionError
from app.notion.connect import NotionProblem
from tests.fake_notion import TOKEN, FakeNotion
from tests.test_evening_briefing import Factory
from tests.test_main import settings
from tests.test_notion_connect import (
    Notion,
    bot_with,
    connect,
    ids,
    make_setup,
    notion,  # noqa: F401 - pytest fixture
    saved,
)
from tests.test_settings import press, requests
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    Harness,
    make_task,
    migrated,
    owner_id,
    session_factory,
)
from tests.test_whitelist import OWNER_ID

UNFIT = [f"{TOKEN}\n", f"{TOKEN}\r\n", f" {TOKEN}", TOKEN.replace("_", "\n", 1), f"{TOKEN}\0", ""]
UNFIT_IDS = ["line break", "windows line break", "space", "break inside", "zero", "empty"]


# --- the token in the logs of the libraries (finding 1) -----------------------------------------


@pytest.mark.parametrize("token", UNFIT, ids=UNFIT_IDS)
async def test_unfit_token_is_refused_before_the_library_can_log_it(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    # A real connection: it is `httpcore` that logs the header, a mock transport has none.
    connections = 0

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(client_module, "BASE_URL", f"http://127.0.0.1:{port}")
    caplog.set_level(logging.DEBUG)

    async with server, httpx.AsyncClient(trust_env=False) as http:
        with pytest.raises(NotionError) as error:
            await NotionClient(SecretStr(token), http).request("GET", "/users/me")

    assert error.value.status == 401
    assert connections == 0
    logged = "\n".join(JsonFormatter().format(record) for record in caplog.records)
    assert "token_value" not in logged


@pytest.mark.parametrize("token", [f"{TOKEN}\n", f"{TOKEN}\r\n", f"  {TOKEN} "])
def test_spaces_around_the_token_in_env_do_not_matter(token: str) -> None:
    loaded = settings(notion_token=token)

    assert loaded.notion_token is not None
    assert loaded.notion_token.get_secret_value() == TOKEN
    assert TOKEN in secrets_from_settings(loaded)  # masked in the form it is sent in


@pytest.mark.parametrize("token", [" ", "\n"])
def test_blank_token_is_no_token(token: str) -> None:
    assert settings(notion_token=token, notion_parent_page_id="x").notion_enabled is False


# --- presses that overlap (finding 2) -----------------------------------------------------------


def slow_http(fake: FakeNotion) -> httpx.AsyncClient:
    async def handle(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.02)
        answer = fake._handle(request)
        await asyncio.sleep(0.02)
        return answer

    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


async def test_presses_that_overlap_create_one_pair(session_factory: Factory) -> None:  # noqa: F811
    await owner_id(session_factory)
    fake = FakeNotion()
    async with slow_http(fake) as http:
        setup, _ = make_setup(fake, http)

        outcomes = await asyncio.gather(*(connect(session_factory, setup) for _ in range(3)))

    assert [outcome.problem for outcome in outcomes] == [None] * 3
    assert fake.titles() == ["Задачи", "Проекты"]
    assert len(fake.made("POST")) == 2
    assert await saved(session_factory) == ids(fake)


# --- the button is old or its message is gone (findings 3 and 4) --------------------------------


def refuse_answers(harness: Harness) -> None:
    """Telegram no longer takes answers to the pressed button."""
    make_request = harness.telegram.make_request

    async def request(bot: Any, method: Any, timeout: int | None = None) -> Any:
        result = await make_request(bot, method, timeout)
        if isinstance(method, AnswerCallbackQuery):
            raise TelegramBadRequest(method, "query is too old and response timeout expired")
        return result

    harness.telegram.make_request = request  # type: ignore[method-assign]


async def press_unreachable(harness: Harness, data: str) -> None:
    """A press on a message the bot has no access to: Telegram gives it the date 0."""
    harness._update_id += 1
    await harness.dispatcher.feed_raw_update(
        harness.bot,
        {
            "update_id": harness._update_id,
            "callback_query": {
                "id": str(harness._update_id),
                "chat_instance": "1",
                "from": {"id": OWNER_ID, "is_bot": False, "first_name": "Test"},
                "data": data,
                "message": {
                    "message_id": 1,
                    "date": 0,
                    "chat": {"id": OWNER_ID, "type": "private"},
                },
            },
        },
    )


async def test_old_press_still_connects_and_says_so(
    session_factory: Factory,  # noqa: F811
    notion: Notion,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    harness = bot_with(session_factory, notion.setup)
    refuse_answers(harness)

    await press(harness, "set:notion")

    assert await saved(session_factory) == ids(notion.fake)
    [message] = harness.sent()
    assert "«Задачи»" in message.text
    assert any(getattr(r, "action", "") == "answer_button" for r in caplog.records)


async def test_old_press_on_a_setting_still_redraws_the_message(
    session_factory: Factory,  # noqa: F811
) -> None:
    harness = bot_with(session_factory, None)
    refuse_answers(harness)

    await press(harness, "set:at:morning:0700")

    assert "07:00" in requests(harness, EditMessageText)[-1].text


@pytest.mark.parametrize("failure", [None, {"status": 401}], ids=["success", "refused"])
async def test_result_comes_although_the_pressed_message_is_unreachable(
    session_factory: Factory,  # noqa: F811
    notion: Notion,  # noqa: F811
    failure: dict[str, Any] | None,
) -> None:
    if failure:
        notion.fake.fail("GET", "/v1/", times=100, **failure)
    harness = bot_with(session_factory, notion.setup)

    await press_unreachable(harness, "set:notion")

    [message] = harness.sent()
    assert message.chat_id == OWNER_ID
    assert ("NOTION_TOKEN" if failure else "«Задачи»") in message.text


async def test_card_button_on_an_unreachable_message_still_asks(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await make_task(session_factory, "Отчёт")
    harness = bot_with(session_factory, None)

    await press_unreachable(harness, f"card:{task_id}:del")

    [message] = harness.sent()
    assert message.chat_id == OWNER_ID and "Отчёт" in message.text


# --- no transaction is open while Notion is asked (finding 5) -----------------------------------


async def test_no_transaction_is_open_while_notion_answers(
    session_factory: Factory,  # noqa: F811
) -> None:
    fake = FakeNotion()
    seen: list[int] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        async with session_factory() as session:
            seen.append(
                await session.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                        " AND pid <> pg_backend_pid() AND state LIKE 'idle in transaction%'"
                    )
                )
                or 0
            )
        return fake._handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        setup, _ = make_setup(fake, http)
        await press(bot_with(session_factory, setup), "set:notion")

    assert len(seen) > 5 and set(seen) == {0}
    assert await saved(session_factory) == ids(fake)


async def test_settings_changed_during_the_connection_are_kept(
    session_factory: Factory,  # noqa: F811
) -> None:
    fake = FakeNotion()
    await owner_id(session_factory)

    async def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            async with session_factory() as session:
                await session.execute(text("UPDATE user_settings SET default_reminder_minutes = 5"))
                await session.commit()
        return fake._handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        setup, _ = make_setup(fake, http)
        await asyncio.wait_for(connect(session_factory, setup), timeout=10)

    assert await saved(session_factory) == ids(fake)
    async with session_factory() as session:
        minutes = await session.scalar(text("SELECT default_reminder_minutes FROM user_settings"))
    assert minutes == 5


# --- requirements that had no test --------------------------------------------------------------


async def test_first_database_is_stored_although_the_second_failed(
    session_factory: Factory,  # noqa: F811
    notion: Notion,  # noqa: F811
) -> None:
    notion.fake.fail("POST", "/v1/databases", status=500, title="Задачи")

    await connect(session_factory, notion.setup)

    assert await saved(session_factory) == (False, None, notion.fake.database("Проекты")["id"])


async def test_overloaded_notion_is_asked_again(
    session_factory: Factory,  # noqa: F811
    notion: Notion,  # noqa: F811
) -> None:
    notion.fake.fail("POST", "/v1/databases", status=529, retry_after="3")

    assert (await connect(session_factory, notion.setup)).problem is None

    assert notion.waits == [3]
    assert notion.fake.titles() == ["Задачи", "Проекты"]


@pytest.mark.parametrize(
    ("seconds", "waits", "problem"),
    [("60", [60], None), ("61", [], NotionProblem.UNAVAILABLE)],
    ids=["a minute", "longer"],
)
async def test_long_wait_is_reported_instead(
    session_factory: Factory,  # noqa: F811
    notion: Notion,  # noqa: F811
    seconds: str,
    waits: list[float],
    problem: NotionProblem | None,
) -> None:
    notion.fake.fail("GET", "/v1/blocks/", status=429, retry_after=seconds)

    outcome = await connect(session_factory, notion.setup)

    assert (notion.waits, outcome.problem) == (waits, problem)


async def test_conflict_is_an_outage(
    session_factory: Factory,  # noqa: F811
    notion: Notion,  # noqa: F811
) -> None:
    notion.fake.fail("POST", "/v1/databases", status=409)

    assert (await connect(session_factory, notion.setup)).problem is NotionProblem.UNAVAILABLE


async def test_linked_view_of_a_database_is_passed_over(
    session_factory: Factory,  # noqa: F811
    notion: Notion,  # noqa: F811
) -> None:
    view = notion.fake.add_database("Проекты", {"Name": {"title": {}}})
    notion.fake.fail("GET", f"/v1/databases/{view}", status=400, times=100)

    outcome = await connect(session_factory, notion.setup)

    assert (outcome.problem, outcome.created) == (None, ["Проекты", "Задачи"])
    assert (await saved(session_factory))[2] != view


@pytest.mark.parametrize(
    "body",
    [
        "[]",
        "null",
        "{}",
        '{"results": null}',
        '{"results": [1]}',
        '{"results": [null]}',
        '{"results": [{"type": "child_database"}]}',
        '{"results": [{"type": "child_database", "child_database": "x"}]}',
        '{"results": [], "has_more": true}',
    ],
)
async def test_json_of_another_shape_is_a_problem_not_a_crash(
    session_factory: Factory,  # noqa: F811
    body: str,
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=body))
    ) as http:
        setup, _ = make_setup(FakeNotion(), http)

        outcome = await connect(session_factory, setup)

    assert outcome.problem in (NotionProblem.REJECTED, NotionProblem.UNAVAILABLE)
    assert await saved(session_factory) == (False, None, None)
