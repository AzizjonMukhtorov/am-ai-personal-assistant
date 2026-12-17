"""F-07: only the owner gets through; strangers are told the bot is closed."""

from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from aiogram import Bot, Router
from aiogram.client.session.base import BaseSession
from aiogram.methods import AnswerCallbackQuery, SendMessage, TelegramMethod
from aiogram.types import CallbackQuery, Chat, Message
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot.dispatcher import create_dispatcher
from app.db.models import User
from app.db.session import create_engine, create_session_factory

ROOT = Path(__file__).resolve().parent.parent
OWNER_ID = 424242
STRANGER_ID = 999999


class FakeTelegram(BaseSession):
    """Records Bot API calls instead of sending them."""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[TelegramMethod[Any]] = []

    async def make_request(
        self, bot: Bot, method: TelegramMethod[Any], timeout: int | None = None
    ) -> Any:
        self.requests.append(method)
        if isinstance(method, SendMessage):
            return Message(
                message_id=100,
                date=datetime.now(UTC),
                chat=Chat(id=int(method.chat_id), type="private"),
                text=method.text,
            )
        return True

    async def stream_content(
        self,
        url: str,
        headers: dict[str, Any] | None = None,
        timeout: int = 30,
        chunk_size: int = 65536,
        raise_for_status: bool = True,
    ) -> AsyncGenerator[bytes, None]:
        yield b""

    async def close(self) -> None:
        pass


def message_update(user_id: int, update_id: int = 1) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": 1,
            "date": 1_700_000_000,
            "chat": {"id": user_id, "type": "private"},
            "from": {"id": user_id, "is_bot": False, "first_name": "Test"},
            "text": "завтра позвонить",
        },
    }


def callback_update(user_id: int, update_id: int = 2) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": "cb-1",
            "from": {"id": user_id, "is_bot": False, "first_name": "Test"},
            "chat_instance": "ci-1",
            "data": "done:1",
            "message": message_update(user_id)["message"],
        },
    }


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
    finally:
        await engine.dispose()


class Harness:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.telegram = FakeTelegram()
        self.bot = Bot(token="123456:AAH-test-token-for-whitelist", session=self.telegram)
        self.dispatcher = create_dispatcher(
            owner_telegram_id=OWNER_ID, session_factory=session_factory
        )
        self.handled: list[Any] = []
        self.users: list[User] = []
        router = Router()

        @router.message()
        async def on_message(message: Message, user: User) -> None:
            self.handled.append(message)
            self.users.append(user)

        @router.callback_query()
        async def on_callback(callback: CallbackQuery, user: User) -> None:
            self.handled.append(callback)
            self.users.append(user)

        self.dispatcher.include_router(router)

    async def feed(self, update: dict[str, Any]) -> None:
        await self.dispatcher.feed_raw_update(self.bot, update)

    def sent_texts(self) -> list[str]:
        return [
            request.text
            for request in self.telegram.requests
            if isinstance(request, SendMessage | AnswerCallbackQuery) and request.text
        ]


async def count_users(session_factory: async_sessionmaker[AsyncSession]) -> int:
    async with session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(User)) or 0)


async def test_owner_message_reaches_handler_with_user(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    harness = Harness(session_factory)
    await harness.feed(message_update(OWNER_ID))

    assert len(harness.handled) == 1
    assert harness.users[0].telegram_id == OWNER_ID
    assert await count_users(session_factory) == 1


async def test_owner_callback_reaches_handler(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    harness = Harness(session_factory)
    await harness.feed(callback_update(OWNER_ID))

    assert len(harness.handled) == 1
    assert isinstance(harness.handled[0], CallbackQuery)


async def test_stranger_message_is_rejected(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    harness = Harness(session_factory)
    await harness.feed(message_update(STRANGER_ID))

    assert harness.handled == []
    assert any("бот закрыт" in sent.lower() for sent in harness.sent_texts())
    sent_to = [r.chat_id for r in harness.telegram.requests if isinstance(r, SendMessage)]
    assert sent_to == [STRANGER_ID]
    assert await count_users(session_factory) == 0


async def test_stranger_callback_is_rejected(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    harness = Harness(session_factory)
    await harness.feed(callback_update(STRANGER_ID))

    assert harness.handled == []
    answers = [r for r in harness.telegram.requests if isinstance(r, AnswerCallbackQuery)]
    assert len(answers) == 1
    assert "бот закрыт" in (answers[0].text or "").lower()
    assert await count_users(session_factory) == 0


async def test_update_without_sender_is_ignored(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    harness = Harness(session_factory)
    await harness.feed(
        {
            "update_id": 3,
            "channel_post": {
                "message_id": 1,
                "date": 1_700_000_000,
                "chat": {"id": -100123, "type": "channel", "title": "Channel"},
                "text": "post",
            },
        }
    )

    assert harness.handled == []
    assert harness.telegram.requests == []
    assert await count_users(session_factory) == 0
