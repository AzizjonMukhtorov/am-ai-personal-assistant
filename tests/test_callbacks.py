"""F-19: callback buttons undo:, confirm:, reject:, done: call the right service."""

from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, EditMessageReplyMarkup, TelegramMethod
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot.dispatcher import create_dispatcher
from app.bot.handlers import callbacks
from app.db.models import Category, Task, TaskStatus
from app.db.session import create_engine, create_session_factory
from app.services.errors import NotFound, PendingExpired
from app.services.results import Result
from app.services.tasks.schemas import CreateTaskData
from app.services.tasks.service import create_task, delete_task
from app.services.uow import UnitOfWork
from app.services.users import get_or_create_user
from tests.test_whitelist import OWNER_ID, FakeTelegram

ROOT = Path(__file__).resolve().parent.parent
SERVICE_NAMES = ("undo", "complete_task", "confirm_pending", "reject_pending")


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
            await connection.execute(
                text(
                    "TRUNCATE users, tasks, projects, task_projects, reminders, action_log, "
                    "pending_actions, notion_outbox RESTART IDENTITY CASCADE"
                )
            )
            await connection.execute(text("DELETE FROM categories WHERE user_id IS NOT NULL"))
    finally:
        await engine.dispose()


class Harness:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.telegram = FakeTelegram()
        self.bot = Bot(token="123456:AAH-test-token-for-callbacks", session=self.telegram)
        self.dispatcher = create_dispatcher(
            owner_telegram_id=OWNER_ID, session_factory=session_factory
        )
        self.dispatcher.include_router(callbacks.create_router())
        self._update_id = 0

    async def press(self, data: str) -> None:
        self._update_id += 1
        await self.dispatcher.feed_raw_update(
            self.bot,
            {
                "update_id": self._update_id,
                "callback_query": {
                    "id": f"cb-{self._update_id}",
                    "from": {"id": OWNER_ID, "is_bot": False, "first_name": "Test"},
                    "chat_instance": "ci-1",
                    "data": data,
                    "message": {
                        "message_id": 1,
                        "date": 1_700_000_000,
                        "chat": {"id": OWNER_ID, "type": "private"},
                        "from": {"id": 1, "is_bot": True, "first_name": "Bot"},
                        "text": "card",
                    },
                },
            },
        )

    def requests(self, kind: type[TelegramMethod[Any]]) -> list[Any]:
        return [r for r in self.telegram.requests if isinstance(r, kind)]

    def answer_texts(self) -> list[str]:
        return [r.text or "" for r in self.requests(AnswerCallbackQuery)]


class Spy:
    """Stands in for a service function; records the call and returns or raises."""

    def __init__(self, outcome: Result | Exception) -> None:
        self.outcome = outcome
        self.calls: list[tuple[UnitOfWork, Any]] = []

    async def __call__(self, uow: UnitOfWork, argument: Any) -> Result:
        self.calls.append((uow, argument))
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


OK = Result(ok=True, message="Готово-сервис")


def install_spies(monkeypatch: pytest.MonkeyPatch) -> dict[str, Spy]:
    spies = {name: Spy(OK) for name in SERVICE_NAMES}
    for name, spy in spies.items():
        monkeypatch.setattr(callbacks, name, spy)
    return spies


async def owner_id(factory: async_sessionmaker[AsyncSession]) -> int:
    async with factory() as session:
        return (await get_or_create_user(session, telegram_id=OWNER_ID)).id


async def make_task(factory: async_sessionmaker[AsyncSession], title: str) -> int:
    user_id = await owner_id(factory)
    async with factory() as session:
        category_id = (
            await session.scalars(select(Category.id).where(Category.user_id.is_(None)))
        ).first()
    assert category_id is not None
    async with UnitOfWork(factory, user_id) as uow:
        created = await create_task(uow, CreateTaskData(title=title, category_id=category_id))
        await uow.commit()
    return created.entity_ids[0]


async def load_task(factory: async_sessionmaker[AsyncSession], task_id: int) -> Task:
    async with factory() as session:
        return (await session.execute(select(Task).where(Task.id == task_id))).scalar_one()


@pytest.mark.parametrize(
    ("data", "attribute", "argument"),
    [
        ("undo:42", "undo", 42),
        ("done:7", "complete_task", 7),
        (f"confirm:{UUID(int=5)}", "confirm_pending", UUID(int=5)),
        (f"reject:{UUID(int=6)}", "reject_pending", UUID(int=6)),
    ],
)
async def test_prefix_calls_its_service(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    data: str,
    attribute: str,
    argument: Any,
) -> None:
    spies = install_spies(monkeypatch)
    harness = Harness(session_factory)

    await harness.press(data)

    for name, spy in spies.items():
        if name != attribute:
            assert spy.calls == []
    assert len(spies[attribute].calls) == 1
    uow, received = spies[attribute].calls[0]
    assert received == argument
    assert uow.user_id == await owner_id(session_factory)
    assert uow.origin == "telegram"
    assert harness.answer_texts() == ["Готово-сервис"]


async def test_stale_buttons_are_removed_after_success(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    install_spies(monkeypatch)
    harness = Harness(session_factory)

    await harness.press("done:7")

    edits = harness.requests(EditMessageReplyMarkup)
    assert len(edits) == 1
    assert edits[0].reply_markup is None


@pytest.mark.parametrize("data", ["foo:1", "edit:1", "nonsense", "", "set:tz", "pick:3"])
async def test_unknown_prefix_is_ignored(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    data: str,
) -> None:
    spies = install_spies(monkeypatch)
    harness = Harness(session_factory)

    await harness.press(data)

    assert all(spy.calls == [] for spy in spies.values())
    assert harness.requests(EditMessageReplyMarkup) == []


@pytest.mark.parametrize(
    "data",
    ["undo:abc", "undo:", "undo:-1", "done:1.5", "done:x:y", "confirm:not-a-uuid", "reject:12"],
)
async def test_malformed_argument_is_not_passed_to_service(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    data: str,
) -> None:
    spies = install_spies(monkeypatch)
    harness = Harness(session_factory)

    await harness.press(data)

    assert all(spy.calls == [] for spy in spies.values())
    assert len(harness.answer_texts()) == 1


@pytest.mark.parametrize(
    ("error", "expected"),
    [(NotFound("x"), "не найден"), (PendingExpired("x"), "истекло")],
)
async def test_service_error_is_answered_not_raised(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    expected: str,
) -> None:
    spy = Spy(error)
    monkeypatch.setattr(callbacks, "confirm_pending", spy)
    harness = Harness(session_factory)

    await harness.press(f"confirm:{uuid4()}")

    assert len(spy.calls) == 1
    answers = harness.answer_texts()
    assert len(answers) == 1
    assert expected in answers[0].lower()


async def test_done_completes_task_in_database(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    task_id = await make_task(session_factory, "Позвонить")
    harness = Harness(session_factory)

    await harness.press(f"done:{task_id}")

    task = await load_task(session_factory, task_id)
    assert task.status == TaskStatus.DONE
    assert task.completed_at is not None


async def test_confirm_and_undo_work_end_to_end(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    task_id = await make_task(session_factory, "Лишнее")
    user_id = await owner_id(session_factory)
    async with UnitOfWork(session_factory, user_id) as uow:
        pending = await delete_task(uow, task_id)
        await uow.commit()
    harness = Harness(session_factory)

    await harness.press(f"confirm:{pending.id}")

    assert (await load_task(session_factory, task_id)).archived_at is not None
    async with session_factory() as session:
        log_id = await session.scalar(
            text("SELECT id FROM action_log WHERE action = 'delete_task'")
        )

    await harness.press(f"undo:{log_id}")

    assert (await load_task(session_factory, task_id)).archived_at is None


async def test_reject_drops_pending_in_database(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    task_id = await make_task(session_factory, "Оставить")
    user_id = await owner_id(session_factory)
    async with UnitOfWork(session_factory, user_id) as uow:
        pending = await delete_task(uow, task_id)
        await uow.commit()
    harness = Harness(session_factory)

    await harness.press(f"reject:{pending.id}")

    async with session_factory() as session:
        remaining = await session.scalar(text("SELECT count(*) FROM pending_actions"))
    assert remaining == 0
    assert (await load_task(session_factory, task_id)).archived_at is None
