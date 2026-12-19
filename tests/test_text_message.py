"""F-24: a text message goes to the AI model, its tool calls run, the owner sees cards.

The AI client is a fake that returns prepared tool calls. Calls are executed by
`app.services.assistant.execute_calls`; one bad call is skipped and reported,
the others still run.
"""

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from aiogram import Bot
from aiogram.methods import SendMessage
from aiogram.types import InlineKeyboardMarkup
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import UNAVAILABLE_MESSAGE, AIReply, ToolCall
from app.bot.dispatcher import create_dispatcher
from app.bot.handlers import callbacks, messages
from app.db.models import Category, Project, Task, TaskProject, TaskStatus
from app.db.session import create_engine, create_session_factory
from app.main import build, close
from app.services.assistant import CallOutcome, execute_calls
from app.services.clock import FixedClock
from app.services.errors import InvalidInput, NotFound, NotSupported
from app.services.results import PendingAction, Result
from app.services.tasks.schemas import CreateTaskData
from app.services.tasks.service import create_task
from app.services.tools import tool_definitions
from app.services.uow import UnitOfWork
from app.services.users import get_or_create_user
from tests.test_main import settings
from tests.test_whitelist import OWNER_ID, STRANGER_ID, FakeTelegram

ROOT = Path(__file__).resolve().parent.parent
DUSHANBE = ZoneInfo("Asia/Dushanbe")
# Friday, 2026-03-06, 14:30 in Dushanbe (UTC+5).
NOW = datetime(2026, 3, 6, 9, 30, tzinfo=UTC)


# --- fixtures ---------------------------------------------------------------------------------


@pytest.fixture
def migrated(database_url: str) -> Iterator[str]:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(config, "head")
    yield database_url


@pytest.fixture
async def session_factory(migrated: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(migrated)
    try:
        yield create_session_factory(engine)
        async with engine.begin() as connection:
            await connection.execute(text("TRUNCATE users RESTART IDENTITY CASCADE"))
            await connection.execute(text("DELETE FROM categories WHERE user_id IS NOT NULL"))
    finally:
        await engine.dispose()


async def owner_id(factory: async_sessionmaker[AsyncSession]) -> int:
    async with factory() as session:
        return (await get_or_create_user(session, telegram_id=OWNER_ID)).id


async def category_id(factory: async_sessionmaker[AsyncSession], name: str) -> int:
    async with factory() as session:
        found = await session.scalar(
            select(Category.id).where(Category.user_id.is_(None), Category.name == name)
        )
    assert found is not None
    return found


async def make_project(
    factory: async_sessionmaker[AsyncSession],
    name: str,
    *,
    aliases: list[str] | None = None,
    category: str | None = None,
) -> int:
    user_id = await owner_id(factory)
    default = await category_id(factory, category) if category else None
    async with factory() as session:
        project = Project(
            user_id=user_id, name=name, aliases=aliases or [], default_category_id=default
        )
        session.add(project)
        await session.commit()
        return project.id


async def make_task(factory: async_sessionmaker[AsyncSession], title: str) -> int:
    user_id = await owner_id(factory)
    personal = await category_id(factory, "Personal")
    async with UnitOfWork(factory, user_id) as uow:
        created = await create_task(uow, CreateTaskData(title=title, category_id=personal))
        await uow.commit()
    return created.entity_ids[0]


async def all_tasks(factory: async_sessionmaker[AsyncSession]) -> list[Task]:
    async with factory() as session:
        return list((await session.scalars(select(Task).order_by(Task.id))).all())


async def project_links(factory: async_sessionmaker[AsyncSession], task_id: int) -> list[int]:
    async with factory() as session:
        result = await session.scalars(
            select(TaskProject.project_id).where(TaskProject.task_id == task_id)
        )
        return sorted(result)


def call(tool: str, /, **arguments: Any) -> ToolCall:
    return ToolCall(name=tool, arguments=arguments)


def create(title: str, **arguments: Any) -> ToolCall:
    return call("create_task", title=title, **arguments)


# --- the AI model and Telegram ----------------------------------------------------------------


class FakeAI:
    """Stands in for AIClient: records requests and returns a prepared reply."""

    def __init__(self, reply: AIReply) -> None:
        self.reply = reply
        self.requests: list[tuple[list[dict[str, Any]], list[dict[str, Any]]]] = []

    async def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> AIReply:
        self.requests.append((messages, tools))
        return self.reply


def calls_reply(*calls: ToolCall) -> AIReply:
    return AIReply(ok=True, provider="groq", tool_calls=list(calls))


class Harness:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession], ai: FakeAI) -> None:
        self.ai = ai
        self.telegram = FakeTelegram()
        self.bot = Bot(token="123456:AAH-test-token-for-messages", session=self.telegram)
        self.dispatcher = create_dispatcher(
            owner_telegram_id=OWNER_ID, session_factory=session_factory
        )
        self.dispatcher.workflow_data["ai"] = ai
        self.dispatcher.include_router(callbacks.create_router())
        self.dispatcher.include_router(messages.create_router())
        self._update_id = 0

    async def say(self, text: str, *, sender: int = OWNER_ID) -> None:
        self._update_id += 1
        await self.dispatcher.feed_raw_update(
            self.bot,
            {
                "update_id": self._update_id,
                "message": {
                    "message_id": self._update_id,
                    "date": 1_700_000_000,
                    "chat": {"id": sender, "type": "private"},
                    "from": {"id": sender, "is_bot": False, "first_name": "Test"},
                    "text": text,
                },
            },
        )

    def sent(self) -> list[SendMessage]:
        return [r for r in self.telegram.requests if isinstance(r, SendMessage)]

    def cards(self) -> list[SendMessage]:
        """Sent messages with a task card keyboard (an edit: button)."""
        return [m for m in self.sent() if "edit:" in " ".join(callback_data(m))]


def callback_data(message: SendMessage) -> list[str]:
    markup = message.reply_markup
    if not isinstance(markup, InlineKeyboardMarkup):
        return []
    return [button.callback_data or "" for row in markup.inline_keyboard for button in row]


def tomorrow_local() -> str:
    return (datetime.now(DUSHANBE).date() + timedelta(days=1)).isoformat()


# --- the bot: one message, one or more calls --------------------------------------------------


async def test_one_create_task_call_creates_task_and_sends_card(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    harness = Harness(session_factory, FakeAI(calls_reply(create("Позвонить Алишеру"))))

    await harness.say("позвонить Алишеру")

    tasks = await all_tasks(session_factory)
    assert [task.title for task in tasks] == ["Позвонить Алишеру"]
    assert tasks[0].user_id == await owner_id(session_factory)
    cards = harness.cards()
    assert len(cards) == 1
    assert "Позвонить Алишеру" in cards[0].text
    assert f"edit:{tasks[0].id}" in callback_data(cards[0])
    assert any(data.startswith("undo:") for data in callback_data(cards[0]))


async def test_three_calls_create_three_tasks_and_three_cards(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ai = FakeAI(calls_reply(create("Купить хлеб"), create("Оплатить интернет"), create("Сон")))
    harness = Harness(session_factory, ai)

    await harness.say("купить хлеб, оплатить интернет и лечь спать вовремя")

    titles = [task.title for task in await all_tasks(session_factory)]
    assert titles == ["Купить хлеб", "Оплатить интернет", "Сон"]
    cards = harness.cards()
    assert len(cards) == 3
    for title, card in zip(titles, cards, strict=True):
        assert title in card.text


@pytest.mark.parametrize(
    "bad",
    [
        call("create_task", title="Плохая", priority="urgent"),
        call("create_task", title="Плохая", category="Нет такой"),
        call("create_task", title="Плохая", due="послезавтра"),
        call("create_task", title="Плохая", kind="meeting"),
        call("create_task", title="Плохая", colour="red"),
        call("create_task", title="Плохая", due="2099-01-01"),
        call("complete_task", task_ref={"id": 999_999}),
        call("launch_rocket", target="moon"),
    ],
)
async def test_invalid_call_is_skipped_others_run_and_owner_is_told(
    session_factory: async_sessionmaker[AsyncSession], bad: ToolCall
) -> None:
    ai = FakeAI(calls_reply(create("Первая"), bad, create("Вторая")))
    harness = Harness(session_factory, ai)

    await harness.say("три дела")

    titles = [task.title for task in await all_tasks(session_factory)]
    assert titles == ["Первая", "Вторая"]
    assert len(harness.cards()) == 2
    texts = [message.text for message in harness.sent() if message not in harness.cards()]
    assert any("не получилось" in text.lower() for text in texts)


async def test_model_gets_context_prompt_message_and_tool_definitions(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await make_project(session_factory, "SoftClub Online", aliases=["Софтклаб"])
    ai = FakeAI(calls_reply())
    harness = Harness(session_factory, ai)

    await harness.say("завтра созвон по Софтклаб")

    assert len(ai.requests) == 1
    sent_messages, tools = ai.requests[0]
    assert tools == tool_definitions()
    assert sent_messages[0]["role"] == "system"
    assert "SoftClub Online" in sent_messages[0]["content"]
    assert "Asia/Dushanbe" in sent_messages[0]["content"]
    assert sent_messages[-1] == {"role": "user", "content": "завтра созвон по Софтклаб"}


async def test_ai_failure_is_reported_and_nothing_is_created(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    harness = Harness(session_factory, FakeAI(AIReply(ok=False, error=UNAVAILABLE_MESSAGE)))

    await harness.say("купить хлеб")

    assert await all_tasks(session_factory) == []
    assert [message.text for message in harness.sent()] == [UNAVAILABLE_MESSAGE]


async def test_stranger_message_does_not_reach_the_model(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ai = FakeAI(calls_reply(create("Чужое")))
    harness = Harness(session_factory, ai)

    await harness.say("создай задачу", sender=STRANGER_ID)

    assert ai.requests == []
    assert await all_tasks(session_factory) == []


async def test_due_date_is_stored_as_end_of_local_day_and_shown_on_card(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    day = tomorrow_local()
    harness = Harness(session_factory, FakeAI(calls_reply(create("Отчёт", due=day))))

    await harness.say("отчёт до завтра")

    [task] = await all_tasks(session_factory)
    expected = datetime.combine(
        datetime.fromisoformat(day).date(), time(23, 59, 59), tzinfo=DUSHANBE
    ).astimezone(UTC)
    assert task.due_at == expected
    assert task.due_has_time is False
    assert "без срока" not in harness.cards()[0].text.lower()


async def test_project_alias_links_project_and_its_default_category(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    project_id = await make_project(
        session_factory, "SoftClub Online", aliases=["Софтклаб"], category="Teaching"
    )
    harness = Harness(session_factory, FakeAI(calls_reply(create("Урок", projects=["софтклаб"]))))

    await harness.say("урок по софтклаб")

    [task] = await all_tasks(session_factory)
    assert await project_links(session_factory, task.id) == [project_id]
    assert task.category_id == await category_id(session_factory, "Teaching")
    card = harness.cards()[0].text
    assert "SoftClub Online" in card
    assert "Teaching" in card


async def test_complete_task_by_id_marks_it_done(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    task_id = await make_task(session_factory, "Позвонить")
    harness = Harness(
        session_factory, FakeAI(calls_reply(call("complete_task", task_ref={"id": task_id})))
    )

    await harness.say(f"задача {task_id} сделана")

    [task] = await all_tasks(session_factory)
    assert task.status == TaskStatus.DONE
    assert harness.sent()


async def test_delete_task_asks_for_confirmation_with_buttons(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    task_id = await make_task(session_factory, "Лишнее")
    harness = Harness(
        session_factory, FakeAI(calls_reply(call("delete_task", task_ref={"id": task_id})))
    )

    await harness.say(f"удали задачу {task_id}")

    [task] = await all_tasks(session_factory)
    assert task.archived_at is None
    buttons = [data for message in harness.sent() for data in callback_data(message)]
    assert any(data.startswith("confirm:") for data in buttons)
    assert any(data.startswith("reject:") for data in buttons)


async def test_build_includes_message_router() -> None:
    components = build(settings())
    try:
        names = [router.name for router in components.dispatcher.sub_routers]
        assert "messages" in names
        assert "callbacks" in names
    finally:
        await close(components)


# --- the service: execute_calls ---------------------------------------------------------------


def uow_for(factory: async_sessionmaker[AsyncSession], user_id: int) -> UnitOfWork:
    return UnitOfWork(factory, user_id, clock=FixedClock(NOW))


async def run_calls(
    factory: async_sessionmaker[AsyncSession], *calls: ToolCall
) -> list[CallOutcome]:
    user_id = await owner_id(factory)
    async with uow_for(factory, user_id) as uow:
        outcomes = await execute_calls(uow, list(calls))
        await uow.commit()
    return outcomes


async def test_outcomes_follow_the_order_of_calls(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    outcomes = await run_calls(
        session_factory, create("Альфа"), call("create_task", title=""), create("Бета")
    )

    assert [outcome.tool for outcome in outcomes] == ["create_task"] * 3
    assert isinstance(outcomes[0].result, Result) and outcomes[0].error is None
    assert outcomes[1].result is None and isinstance(outcomes[1].error, InvalidInput)
    assert isinstance(outcomes[2].result, Result) and outcomes[2].error is None
    assert [task.title for task in await all_tasks(session_factory)] == ["Альфа", "Бета"]


async def test_date_with_time_is_converted_from_user_timezone(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await run_calls(
        session_factory, create("Встреча Алишер", kind="meeting", due="2026-03-07T15:00")
    )

    [task] = await all_tasks(session_factory)
    assert task.due_at == datetime(2026, 3, 7, 10, 0, tzinfo=UTC)
    assert task.due_has_time is True


async def test_category_name_is_resolved_case_insensitively(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await run_calls(session_factory, create("Тренировка", category="health & fitness"))

    [task] = await all_tasks(session_factory)
    assert task.category_id == await category_id(session_factory, "Health & Fitness")


async def test_task_without_category_or_project_still_gets_a_category(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    [outcome] = await run_calls(session_factory, create("Что-то"))

    assert outcome.error is None
    [task] = await all_tasks(session_factory)
    assert task.category_id is not None


async def test_unknown_project_does_not_block_the_task(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    [outcome] = await run_calls(session_factory, create("Лого", projects=["Юпитер"]))

    assert outcome.error is None
    [task] = await all_tasks(session_factory)
    assert await project_links(session_factory, task.id) == []
    assert outcome.unknown_projects == ("Юпитер",)


async def test_update_task_by_id_changes_fields(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    task_id = await make_task(session_factory, "Старое")

    [outcome] = await run_calls(
        session_factory,
        call(
            "update_task",
            task_ref={"id": task_id},
            changes={"title": "Новое", "due": "2026-03-10", "priority": "high"},
        ),
    )

    assert outcome.error is None
    [task] = await all_tasks(session_factory)
    assert task.title == "Новое"
    assert task.priority.value == "high"
    assert task.due_at == datetime(2026, 3, 10, 18, 59, 59, tzinfo=UTC)


async def test_delete_task_returns_pending_action(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    task_id = await make_task(session_factory, "Лишнее")

    [outcome] = await run_calls(session_factory, call("delete_task", task_ref={"id": task_id}))

    assert isinstance(outcome.result, PendingAction)
    [task] = await all_tasks(session_factory)
    assert task.archived_at is None


async def test_foreign_task_id_is_not_found(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    task_id = await make_task(session_factory, "Моё")
    async with session_factory() as session:
        stranger = await get_or_create_user(session, telegram_id=STRANGER_ID)
    async with uow_for(session_factory, stranger.id) as uow:
        [outcome] = await execute_calls(
            uow, [call("complete_task", task_ref={"id": task_id}, user_id=stranger.id)]
        )
        await uow.commit()

    assert isinstance(outcome.error, NotFound)
    [task] = await all_tasks(session_factory)
    assert task.status == TaskStatus.TODO


@pytest.mark.parametrize(
    "unsupported",
    [
        call("search_tasks", keywords="отчёт"),
        call("create_project", name="Юпитер"),
        call("draft_message", recipient="Алишер", intent="опоздаю"),
        call("update_settings", morning_briefing_time="07:00"),
        call("complete_task", task_ref={"query": "отчёт"}),
    ],
)
async def test_tools_of_later_features_are_reported_as_not_supported(
    session_factory: async_sessionmaker[AsyncSession], unsupported: ToolCall
) -> None:
    outcomes = await run_calls(session_factory, unsupported, create("Остаётся"))

    assert isinstance(outcomes[0].error, NotSupported)
    assert outcomes[1].error is None
    assert [task.title for task in await all_tasks(session_factory)] == ["Остаётся"]


async def test_failed_call_leaves_no_partial_rows(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await run_calls(session_factory, create("Встреча", kind="meeting"), create("Нормальная"))

    async with session_factory() as session:
        logs = await session.scalar(text("SELECT count(*) FROM action_log"))
        outbox = await session.scalar(text("SELECT count(*) FROM notion_outbox"))
        tasks = await session.scalar(select(func.count()).select_from(Task))
    assert (tasks, logs, outbox) == (1, 1, 1)
