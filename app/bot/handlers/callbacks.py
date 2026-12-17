"""Callback buttons: undo:, confirm:, reject:, done:.

The handler only parses the data, calls a service in one Unit of Work and shows
the result. Other prefixes (edit:, pick:, move:, ...) belong to later features.
"""

import logging
from typing import Any
from uuid import UUID

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot import texts
from app.db.models import User
from app.services.errors import NotFound, PendingExpired
from app.services.pending.service import confirm_pending, reject_pending
from app.services.results import Result
from app.services.tasks.service import complete_task
from app.services.undo.service import undo
from app.services.uow import UnitOfWork

logger = logging.getLogger(__name__)


def create_router() -> Router:
    """A fresh router per call: aiogram lets a router join only one parent."""
    router = Router(name="callbacks")
    router.callback_query.register(on_action_button, F.data.regexp(r"^(undo|done|confirm|reject):"))
    return router


def _parse_id(raw: str) -> int:
    if not raw.isascii() or not raw.isdigit():
        raise ValueError(raw)
    return int(raw)


async def _run(uow: UnitOfWork, prefix: str, raw: str) -> Result:
    # Services are looked up in module globals at call time (tests replace them).
    if prefix == "undo":
        return await undo(uow, _parse_id(raw))
    if prefix == "done":
        return await complete_task(uow, _parse_id(raw))
    if prefix == "confirm":
        return await confirm_pending(uow, UUID(raw))
    return await reject_pending(uow, UUID(raw))


def _is_valid(prefix: str, raw: str) -> bool:
    try:
        if prefix in ("undo", "done"):
            _parse_id(raw)
        else:
            UUID(raw)
    except ValueError:
        return False
    return True


async def on_action_button(
    callback: CallbackQuery,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    prefix, _, raw = (callback.data or "").partition(":")
    if not _is_valid(prefix, raw):
        await callback.answer(texts.BUTTON_BAD_DATA)
        return

    try:
        async with UnitOfWork(session_factory, user.id) as uow:
            result = await _run(uow, prefix, raw)
            await uow.commit()
    except NotFound:
        await callback.answer(texts.BUTTON_NOT_FOUND)
        return
    except PendingExpired:
        await callback.answer(texts.BUTTON_EXPIRED)
        return

    await callback.answer(result.message)
    await _remove_buttons(callback)


async def _remove_buttons(callback: CallbackQuery) -> None:
    """The pressed buttons are used up; leaving them would invite a second press."""
    message: Any = callback.message
    if not isinstance(message, Message):
        return
    try:
        await message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        logger.info("could not remove buttons", extra={"action": "remove_buttons"})
