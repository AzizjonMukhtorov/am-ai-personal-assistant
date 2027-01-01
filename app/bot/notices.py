"""Messages the bot sends by itself, outside of the schedule."""

import logging

from aiogram import Bot
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot.clean_chat import waiting
from app.bot.keyboards import confirm_keyboard
from app.bot.render import render_deletion, render_refusals, render_schema_break
from app.services.results import NotionDeletion, NotionRefusal, NotionSchemaBreak
from app.services.users import get_user

logger = logging.getLogger(__name__)


async def tell_refusals(
    bot: Bot,
    session_factory: async_sessionmaker[AsyncSession],
    user_id: int,
    refusals: list[NotionRefusal],
) -> None:
    """One message about all of them; raises if Telegram does not take it."""
    async with session_factory() as session:
        user = await get_user(session, user_id)
    if user is None:
        return
    # Titles are shown as they are: no HTML parsing.
    await bot.send_message(user.telegram_id, render_refusals(refusals), parse_mode=None)
    logger.info("notion refusals told", extra={"user_id": user_id, "action": "notion"})


async def warn_schema(
    bot: Bot,
    session_factory: async_sessionmaker[AsyncSession],
    user_id: int,
    found: NotionSchemaBreak,
) -> None:
    """Why the sync with Notion is paused; raises if Telegram does not take it."""
    async with session_factory() as session:
        user = await get_user(session, user_id)
    if user is None:
        return
    # Names of fields are shown as the owner wrote them: no HTML parsing.
    await bot.send_message(user.telegram_id, render_schema_break(found), parse_mode=None)
    logger.info("notion pause told", extra={"user_id": user_id, "action": "notion"})


async def ask_deletion(
    bot: Bot,
    session_factory: async_sessionmaker[AsyncSession],
    user_id: int,
    question: NotionDeletion,
) -> None:
    """Whether to delete the tasks, with buttons; raises if Telegram does not take it."""
    async with session_factory() as session:
        user = await get_user(session, user_id)
    if user is None:
        return
    with waiting(f"question:{question.pending_id}"):
        await bot.send_message(
            user.telegram_id,
            render_deletion(question),
            parse_mode=None,
            reply_markup=confirm_keyboard(question.pending_id),
        )
    logger.info("notion deletion asked", extra={"user_id": user_id, "action": "notion"})
