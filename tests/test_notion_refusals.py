"""F-50, the owner's decision of 2026-12-26: a change Notion refuses for more than a day is
told in Telegram once — which task or project and which field (ADR-030).

Notion is the fake of the queue tests with a clock of its own, Telegram is `FakeTelegram`.
"""

import asyncio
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
from sqlalchemy.ext.asyncio import AsyncSession

from app import main
from app.bot.notices import tell_refusals
from app.services.notion.sync import NotionSync
from tests.fake_notion import PAGE_ID, TOKEN
from tests.test_main import settings
from tests.test_notion_queue import (  # noqa: F401 - pytest fixtures
    Factory,
    World,
    factory,
    make_world,
    migrated,
)
from tests.test_notion_queue_review import refuse_field
from tests.test_whitelist import FakeTelegram

HOUR = 3600
DAY = 24 * HOUR


class Telegram(FakeTelegram):
    """Telegram that can be out of reach."""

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


class Told(World):
    """The owner of the queue tests, told of refusals."""

    def __init__(self, factory: Factory) -> None:  # noqa: F811
        self.telegram = Telegram()
        self.bot = Bot(token="123456:AAH-test-token-for-messages", session=self.telegram)
        super().__init__(factory)

    def worker(self) -> NotionSync:
        return NotionSync(
            self.factory,
            self.client,
            clock=self.clock,
            sleep=self.sleep,
            tell=partial(tell_refusals, self.bot, self.factory),
        )

    async def live(self, seconds: float, step: float = 600) -> None:
        """The worker's loop for this long."""
        until = self.clock.at + timedelta(seconds=seconds)
        while self.clock.at < until:
            await self.later(step)
            await self.sync.tell_refusals()

    @property
    def texts(self) -> list[str]:
        return self.telegram.texts


@pytest.fixture
async def told(factory: Factory, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Told]:  # noqa: F811
    monkeypatch.setattr("tests.test_notion_queue.World", Told)
    made = await make_world(factory)
    assert isinstance(made, Told)
    yield made
    await made.http.aclose()


async def refused_task(told: Told, title: str = "Купить хлеб") -> int:
    """A task in Notion whose description is refused from now on."""
    task_id = await told.add(title)
    await told.sync.run_once()
    refuse_field(told, "Описание")
    await told.change(task_id, description="подробности")
    return task_id


# --- when and what ------------------------------------------------------------------------------


async def test_a_field_refused_for_a_day_is_told_once(told: Told) -> None:
    await refused_task(told)

    await told.live(23 * HOUR)
    assert told.texts == []

    await told.live(2 * HOUR)
    [message] = told.texts
    assert "Задача «Купить хлеб»" in message and "Описание" in message
    assert "Название" not in message and "подробности" not in message
    [request] = told.telegram.requests
    assert isinstance(request, SendMessage) and request.chat_id == 1

    await told.live(10 * DAY, step=HOUR)
    assert len(told.texts) == 1


async def test_a_restart_neither_forgets_nor_repeats(told: Told) -> None:
    await refused_task(told)
    for _ in range(5):
        await told.live(5 * HOUR)
        told.sync = told.worker()
    await told.live(HOUR)
    assert len(told.texts) == 1

    for _ in range(5):
        told.sync = told.worker()
        await told.live(DAY, step=HOUR)
    assert len(told.texts) == 1


async def test_an_attempt_broken_off_does_not_forget_what_was_told(told: Told) -> None:
    await refused_task(told)
    await told.live(25 * HOUR)
    usual = told.fake._answer

    def stop(request: httpx.Request) -> httpx.Response:
        raise asyncio.CancelledError

    told.fake._answer = stop  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        await told.later(2 * DAY)
    told.fake._answer = usual  # type: ignore[method-assign]
    told.sync = told.worker()

    await told.live(3 * DAY, step=HOUR)
    assert len(told.texts) == 1


async def test_a_field_taken_within_a_day_is_not_told(told: Told) -> None:
    task_id = await told.add()
    await told.sync.run_once()
    refused = refuse_field(told, "Описание")
    await told.change(task_id, description="подробности")
    await told.live(12 * HOUR)

    refused["on"] = False
    await told.live(3 * DAY)

    assert await told.rows() == []
    assert told.texts == []


async def test_a_new_refusal_after_the_old_one_is_over_is_told(told: Told) -> None:
    task_id = await told.add()
    await told.sync.run_once()
    refused = refuse_field(told, "Описание")
    await told.change(task_id, description="первое")
    await told.live(2 * DAY)
    refused["on"] = False
    await told.live(2 * DAY)
    assert await told.rows() == []

    refused["on"] = True
    await told.change(task_id, description="второе")
    await told.live(12 * HOUR)
    assert len(told.texts) == 1
    await told.live(2 * DAY)
    assert len(told.texts) == 2


async def test_another_value_of_the_refused_field_is_the_same_refusal(told: Told) -> None:
    task_id = await refused_task(told)
    await told.live(25 * HOUR)
    assert len(told.texts) == 1

    await told.change(task_id, description="другие подробности")
    await told.live(4 * DAY, step=HOUR)

    assert len(told.texts) == 1


async def test_another_field_of_the_same_task_is_told_alone(told: Told) -> None:
    task_id = await refused_task(told)
    await told.live(25 * HOUR)

    refuse_field(told, "Название")
    await told.change(task_id, title="Купить молоко")
    await told.live(3 * DAY)

    [_, second] = told.texts
    assert "Название" in second and "Описание" not in second


async def test_a_deleted_task_is_not_told_about(told: Told) -> None:
    task_id = await refused_task(told)
    await told.live(HOUR)
    await told.remove(task_id)

    await told.live(3 * DAY)

    assert told.texts == []


# --- what is no refusal of a field --------------------------------------------------------------


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503, None])
async def test_an_outage_and_a_wrong_token_are_not_told(told: Told, status: int | None) -> None:
    task_id = await told.add()
    await told.sync.run_once()
    error = {"error": httpx.ConnectError} if status is None else {"status": status}
    told.fake.fail("PATCH", "/v1/pages", times=100_000, **error)
    await told.change(task_id, description="подробности")
    await told.add("Ещё одна")

    await told.live(4 * DAY, step=HOUR)

    assert await told.rows()
    assert told.texts == []


async def test_an_outage_after_one_refusal_is_not_told(told: Told) -> None:
    await refused_task(told)
    await told.live(HOUR)
    told.fake.fail("PATCH", "/v1/pages", status=503, times=100_000)
    usual = told.fake._answer
    told.fake._answer = lambda request: (  # type: ignore[method-assign]
        httpx.Response(503) if request.method == "PATCH" else usual(request)
    )
    await told.live(3 * DAY, step=HOUR)
    assert told.texts == []

    told.fake._answer = usual  # type: ignore[method-assign]
    told.fake.failures.clear()
    await told.live(2 * HOUR)
    assert len(told.texts) == 1  # refused again, more than a day after the first time


# --- records that never got a page --------------------------------------------------------------


async def test_a_task_that_cannot_be_created_is_told(told: Told) -> None:
    await told.add("Длинная", description="секрет " * 30_000)

    await told.live(3 * DAY)

    [message] = told.texts
    assert "Задача «Длинная»" in message and "Описание" in message
    assert "секрет" not in message


async def test_a_refused_project_is_told_without_the_tasks_that_wait_for_it(told: Told) -> None:
    told.fake.fail("POST", "/v1/pages", status=400, times=100_000)
    project_id = await told.add_project("Юпитер")
    await told.add("Ждёт проект", project_ids=[project_id])

    await told.live(3 * DAY)

    [message] = told.texts
    assert "Проект «Юпитер»" in message and "не создаётся" in message
    assert "Ждёт проект" not in message


async def test_a_page_that_is_gone_is_told_once_whatever_changes(told: Told) -> None:
    task_id = await told.add()
    await told.sync.run_once()
    page_id = (await told.task(task_id)).notion_page_id
    assert page_id is not None
    del told.fake.made_pages[page_id]
    await told.change(task_id, description="подробности")
    await told.live(2 * DAY)
    await told.change(task_id, title="Купить молоко")
    await told.live(3 * DAY)

    [message] = told.texts
    assert "Задача «Купить хлеб»" in message and "не найдена" in message


# --- many at once -------------------------------------------------------------------------------


async def test_many_refusals_are_one_message(told: Told) -> None:
    ids = [await told.add(f"Задача {number:02}") for number in range(14)]
    await told.sync.run_once()
    refuse_field(told, "Описание")
    for task_id in ids:
        await told.change(task_id, description="подробности")

    await told.live(3 * DAY)

    [message] = told.texts
    assert len(message) <= 4096
    named = [number for number in range(14) if f"Задача {number:02}" in message]
    assert len(named) == 10
    assert "ещё 4" in message


async def test_refusals_of_one_hour_are_at_most_two_messages(told: Told) -> None:
    ids = [await told.add(f"Задача {number}") for number in range(6)]
    await told.sync.run_once()
    refuse_field(told, "Описание")
    for task_id in ids:
        await told.change(task_id, description="подробности")
        await told.live(600, step=60)

    await told.live(3 * DAY, step=300)

    assert len(told.texts) <= 2
    everything = "\n".join(told.texts)
    assert all(everything.count(f"Задача {number}»") == 1 for number in range(6))


async def test_long_and_odd_titles_fit(told: Told) -> None:
    for number in range(10):
        await refused_task(told, f"<b>{number} & " + "🚀" * 1500)

    await told.live(3 * DAY)

    [message] = told.texts
    assert len(message.encode("utf-16-le")) // 2 <= 4096
    assert "<b>0 & 🚀" in message
    [request] = told.telegram.requests
    assert isinstance(request, SendMessage) and request.parse_mode is None


# --- sending ------------------------------------------------------------------------------------


async def test_a_message_not_sent_is_tried_again_and_comes_once(
    told: Told, caplog: pytest.LogCaptureFixture
) -> None:
    await refused_task(told)
    told.telegram.down = 4

    await told.live(25 * HOUR)
    told.sync = told.worker()
    await told.live(2 * DAY)

    assert told.telegram.down == 0
    assert len(told.texts) == 1
    assert "Купить хлеб" not in caplog.text


async def test_a_message_sent_but_not_noted_does_not_come_again(
    told: Told, monkeypatch: pytest.MonkeyPatch
) -> None:
    await refused_task(told)
    usual = AsyncSession.commit
    broken = 0

    async def commit(self: AsyncSession) -> None:
        nonlocal broken
        if told.texts and broken < 3:
            broken += 1
            raise OSError("the database is gone")
        await usual(self)

    monkeypatch.setattr(AsyncSession, "commit", commit)
    await told.live(24 * HOUR + 1200)
    assert len(told.texts) == 1 and broken
    monkeypatch.undo()

    await told.live(3 * HOUR)
    told.sync = told.worker()
    await told.live(3 * DAY)
    assert len(told.texts) == 1


async def test_no_transaction_is_open_while_telegram_is_asked(told: Told) -> None:
    await refused_task(told)
    sessions: list[AsyncSession] = []

    def opened() -> AsyncSession:
        sessions.append(told.factory())
        return sessions[-1]

    busy: list[bool] = []

    async def tell(user_id: int, refusals: Any) -> None:
        assert user_id == told.user_id and refusals
        busy.append(any(session.in_transaction() for session in sessions))

    told.sync = NotionSync(
        opened,  # type: ignore[arg-type]
        told.client,
        clock=told.clock,
        sleep=told.sleep,
        tell=tell,
    )
    await told.live(2 * DAY)

    assert busy == [False]


# --- the running bot ----------------------------------------------------------------------------


async def test_the_running_worker_tells(told: Told) -> None:
    await refused_task(told)
    stop = told.clock.now() + timedelta(seconds=25 * HOUR)

    async def sleep(seconds: float) -> None:
        told.clock.at += timedelta(seconds=max(seconds, 900))
        if told.clock.at >= stop:
            raise asyncio.CancelledError

    told.sync = NotionSync(
        told.factory,
        told.client,
        clock=told.clock,
        sleep=sleep,
        tell=partial(tell_refusals, told.bot, told.factory),
    )
    with pytest.raises(asyncio.CancelledError):
        await told.sync.run()

    assert len(told.texts) == 1


async def test_the_application_tells_through_its_bot(told: Told, migrated: str) -> None:  # noqa: F811
    await refused_task(told)
    await told.live(23 * HOUR)
    components = main.build(
        settings(database_url=migrated, notion_token=TOKEN, notion_parent_page_id=PAGE_ID)
    )
    try:
        assert components.sync is not None
        components.bot.session = told.telegram
        components.sync._client = told.sync._client
        components.sync._clock = told.clock
        told.sync = components.sync
        await told.live(3 * HOUR)
    finally:
        await main.close(components)

    assert len(told.texts) == 1


async def test_what_is_noted_carries_no_text_of_the_task(told: Told) -> None:
    await refused_task(told, "Секретное дело")
    await told.live(2 * DAY)

    [row] = await told.rows()
    assert row.last_error is not None
    assert "Секретное" not in row.last_error and "подробности" not in row.last_error
    assert json.loads(row.last_error)["told"]
