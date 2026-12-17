"""aiogram dispatcher with the middleware chain."""

from aiogram import Dispatcher
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot.middlewares import OwnerOnlyMiddleware, UserMiddleware


def create_dispatcher(
    *, owner_telegram_id: int, session_factory: async_sessionmaker[AsyncSession]
) -> Dispatcher:
    dispatcher = Dispatcher()
    # Order matters: strangers are stopped before anything touches the database.
    dispatcher.update.outer_middleware(OwnerOnlyMiddleware(owner_telegram_id))
    dispatcher.update.outer_middleware(UserMiddleware(session_factory))
    return dispatcher
