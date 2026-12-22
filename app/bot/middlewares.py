"""Update middlewares: owner whitelist, then user lookup."""

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject, Update
from aiogram.types import User as TelegramUser
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot import texts
from app.config import DEFAULT_TIMEZONE
from app.services.users import get_or_create_user

Handler = Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]]

logger = logging.getLogger(__name__)


class OwnerOnlyMiddleware(BaseMiddleware):
    """Lets through only updates from the owner; strangers get "bot closed"."""

    def __init__(self, owner_telegram_id: int) -> None:
        self.owner_telegram_id = owner_telegram_id

    async def __call__(self, handler: Handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        sender: TelegramUser | None = data.get("event_from_user")
        if sender is None:
            return None
        if sender.id == self.owner_telegram_id:
            return await handler(event, data)

        logger.warning("access denied", extra={"action": "access_denied", "telegram_id": sender.id})
        if isinstance(event, Update):
            if event.message is not None:
                await event.message.answer(texts.BOT_CLOSED)
            elif event.callback_query is not None:
                await event.callback_query.answer(texts.BOT_CLOSED, show_alert=True)
        return None


class UserMiddleware(BaseMiddleware):
    """Puts the database user into handler data as `user`; new users get `default_timezone`."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        default_timezone: str = DEFAULT_TIMEZONE,
    ) -> None:
        self.session_factory = session_factory
        self.default_timezone = default_timezone

    async def __call__(self, handler: Handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        sender: TelegramUser = data["event_from_user"]
        async with self.session_factory() as session:
            data["user"] = await get_or_create_user(
                session, telegram_id=sender.id, timezone=self.default_timezone
            )
        # Who used the bot and how; the message text stays out of the logs.
        logger.info(
            "update received",
            extra={
                "user_id": data["user"].id,
                "telegram_id": sender.id,
                "action": event.event_type if isinstance(event, Update) else "unknown",
            },
        )
        return await handler(event, data)
