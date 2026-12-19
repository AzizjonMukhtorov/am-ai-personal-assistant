"""aiogram dispatcher with the middleware chain."""

from aiogram import Dispatcher
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot.middlewares import OwnerOnlyMiddleware, UserMiddleware
from app.config import DEFAULT_TIMEZONE


def create_dispatcher(
    *,
    owner_telegram_id: int,
    session_factory: async_sessionmaker[AsyncSession],
    default_timezone: str = DEFAULT_TIMEZONE,
) -> Dispatcher:
    dispatcher = Dispatcher()
    # Handlers receive it as an argument; routers are included by the application assembly.
    dispatcher.workflow_data["session_factory"] = session_factory
    # Order matters: strangers are stopped before anything touches the database.
    dispatcher.update.outer_middleware(OwnerOnlyMiddleware(owner_telegram_id))
    dispatcher.update.outer_middleware(UserMiddleware(session_factory, default_timezone))
    return dispatcher
