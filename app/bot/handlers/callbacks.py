"""Callback buttons: undo:, confirm:, reject:, done:, move:, proj:, pick:, to:, unsched:.

The handler only parses the data, calls a service in one Unit of Work and shows
the result. Buttons of a task card (edit:, card:, `move:<id>:pick`) are in `card`.
"""

import logging
from functools import partial
from typing import Any
from uuid import UUID

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot import texts
from app.bot.clean_chat import press_failed
from app.bot.handlers import card
from app.bot.handlers.buttons import answer_button, send_to_chat
from app.bot.handlers.card import View, card_after_undo, redraw
from app.bot.handlers.messages import Answer, has_link, outcome_answers, send_answers
from app.bot.keyboards import after_press, project_choice_keyboard
from app.db.models import Project, User
from app.services.assistant import CallOutcome, pick_task
from app.services.dialog.service import remember_results
from app.services.errors import NotFound, PendingExpired, ProjectArchived, ServiceError
from app.services.messages.draft import cancel_message, pick_recipient
from app.services.pending.service import confirm_pending, reject_pending
from app.services.projects.service import (
    choose_project,
    create_offered_project,
    project_choices,
    skip_project,
)
from app.services.results import Result
from app.services.tasks.service import complete_task, move_to_tomorrow
from app.services.undo.service import undo
from app.services.uow import UnitOfWork

logger = logging.getLogger(__name__)

# Telegram's limit for answerCallbackQuery text.
CALLBACK_ANSWER_MAX = 200


def create_router() -> Router:
    """A fresh router per call: aiogram lets a router join only one parent."""
    router = Router(name="callbacks")
    router.callback_query.register(
        on_action_button, F.data.regexp(r"^(undo|done|move(?!:\d+:pick$)|confirm|reject):")
    )
    router.callback_query.register(on_project_button, F.data.startswith("proj:"))
    router.callback_query.register(on_pick_button, F.data.startswith("pick:"))
    router.callback_query.register(on_recipient_button, F.data.startswith("to:"))
    router.callback_query.register(on_cancel_send_button, F.data.startswith("unsched:"))
    router.include_router(card.create_router())
    return router


def _parse_id(raw: str) -> int:
    if not raw.isascii() or not raw.isdigit():
        raise ValueError(raw)
    return int(raw)


def _parse_move(raw: str) -> int:
    """`<task_id>:tomorrow`."""
    task_id, _, when = raw.partition(":")
    if when != "tomorrow":
        raise ValueError(raw)
    return _parse_id(task_id)


async def _run(uow: UnitOfWork, prefix: str, raw: str) -> Result:
    # Services are looked up in module globals at call time (tests replace them).
    if prefix == "undo":
        return await undo(uow, _parse_id(raw))
    if prefix == "done":
        return await complete_task(uow, _parse_id(raw))
    if prefix == "move":
        return await move_to_tomorrow(uow, _parse_move(raw))
    if prefix == "confirm":
        return await confirm_pending(uow, UUID(raw))
    return await reject_pending(uow, UUID(raw))


def _is_valid(prefix: str, raw: str) -> bool:
    try:
        if prefix in ("undo", "done"):
            _parse_id(raw)
        elif prefix == "move":
            _parse_move(raw)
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
        await answer_button(callback, texts.BUTTON_BAD_DATA)
        return

    message: Any = callback.message
    markup = message.reply_markup if isinstance(message, Message) else None
    undone: View | None = None
    try:
        async with UnitOfWork(session_factory, user.id) as uow:
            result = await _run(uow, prefix, raw)
            if prefix == "undo":
                undone = await card_after_undo(uow, markup, result)
            await uow.commit()
    except NotFound:
        await answer_button(callback, texts.BUTTON_NOT_FOUND)
        return
    except PendingExpired:
        await answer_button(callback, texts.BUTTON_EXPIRED)
        return
    except ServiceError as exc:
        _log_failure(prefix, exc)
        press_failed()
        await answer_button(callback, texts.BUTTON_FAILED)
        return

    await answer_button(callback, _toast(result.message))
    if undone is not None:
        await redraw(callback, undone.markup, undone.text)
        return
    # A task list keeps the buttons of its other tasks; everything else has one row.
    undo_id = result.action_log_id if prefix in ("done", "move") else None
    await redraw(callback, after_press(markup, callback.data or "", undo_id))


async def on_project_button(
    callback: CallbackQuery,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """proj:new:, proj:pick:, proj:none:, proj:set:<pending>:<project> under an offer."""
    parsed = _parse_project_data(callback.data or "")
    if parsed is None:
        await answer_button(callback, texts.BUTTON_BAD_DATA)
        return
    action, pending_id, project_id = parsed
    projects: list[Project] = []
    result: Result | None = None

    try:
        async with UnitOfWork(session_factory, user.id) as uow:
            if action == "pick":
                projects = await project_choices(uow, pending_id)
            elif action == "new":
                result = await create_offered_project(uow, pending_id)
            elif action == "none":
                result = await skip_project(uow, pending_id)
            else:
                assert project_id is not None
                result = await choose_project(uow, pending_id, project_id)
            await uow.commit()
    except NotFound:
        await answer_button(callback, texts.BUTTON_NOT_FOUND)
        return
    except PendingExpired:
        await answer_button(callback, texts.BUTTON_EXPIRED)
        return
    except ProjectArchived:
        await answer_button(callback, texts.PROJECT_ARCHIVED)
        return
    except ServiceError as exc:
        _log_failure(f"proj:{action}", exc)
        await answer_button(callback, texts.BUTTON_FAILED)
        return

    if result is not None:
        await answer_button(callback, _toast(result.message))
        await _remove_buttons(callback)
    elif not projects:
        await answer_button(callback, texts.NO_PROJECTS_TO_PICK)
    else:
        await answer_button(callback)
        await redraw(callback, project_choice_keyboard(pending_id, projects))


async def on_pick_button(
    callback: CallbackQuery,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """pick:<pending>:<task_id>: run the call saved for a task named in words."""
    parsed = _parse_pick_data(callback.data or "")
    if parsed is None:
        await answer_button(callback, texts.BUTTON_BAD_DATA)
        return
    pending_id, task_id = parsed
    answers: list[Answer] = []

    try:
        async with UnitOfWork(session_factory, user.id) as uow:
            outcome = await pick_task(uow, pending_id, task_id)
            if not isinstance(outcome, Result):
                answers = await outcome_answers(uow, outcome)
                await remember_results(uow, [outcome])
            await uow.commit()
    except NotFound:
        await answer_button(callback, texts.BUTTON_NOT_FOUND)
        return
    except PendingExpired:
        await answer_button(callback, texts.BUTTON_EXPIRED)
        return
    except ServiceError as exc:
        _log_failure("pick", exc)
        await answer_button(callback, texts.BUTTON_FAILED)
        return

    await answer_button(callback, _toast(outcome.message) if isinstance(outcome, Result) else None)
    await _remove_buttons(callback)
    send = partial(send_to_chat, callback, parse_mode=ParseMode.HTML)
    await send_answers(send, outcome.result if isinstance(outcome, CallOutcome) else None, answers)


async def on_recipient_button(
    callback: CallbackQuery,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """to:<pending>:<recipient_id>: the draft for the chosen recipient.

    Sent before the commit, unlike other answers: if Telegram does not take it, the choice
    is not made and the same button works again. Until then a second press waits.
    """
    parsed = _parse_pick_data(callback.data or "", "to")
    if parsed is None:
        await answer_button(callback, texts.BUTTON_BAD_DATA)
        return
    pending_id, recipient_id = parsed

    try:
        async with UnitOfWork(session_factory, user.id) as uow:
            drafted = await pick_recipient(uow, pending_id, recipient_id)
            if not isinstance(drafted, Result):
                outcome = CallOutcome(tool="draft_message", result=drafted)
                await remember_results(uow, [outcome])
                answers = await outcome_answers(uow, outcome)
                await send_answers(partial(_send_draft, callback), drafted, answers)
            await uow.commit()
    except NotFound:  # e.g. this recipient: another one may be chosen, or the sending cancelled
        press_failed()
        await answer_button(callback, texts.BUTTON_NOT_FOUND)
        return
    except PendingExpired:
        await answer_button(callback, texts.BUTTON_EXPIRED)
        return
    except ServiceError as exc:
        _log_failure("to", exc)
        press_failed()
        await answer_button(callback, texts.BUTTON_FAILED)
        return
    except TelegramAPIError as exc:
        logger.warning("draft not shown: %s", type(exc).__name__, extra={"action": "draft_failed"})
        press_failed()
        await answer_button(callback, texts.DRAFT_NOT_SHOWN)
        return

    await answer_button(callback, _toast(drafted.message) if isinstance(drafted, Result) else None)
    await _remove_buttons(callback)


async def on_cancel_send_button(
    callback: CallbackQuery,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """unsched:<event_id>: do not send a delayed message."""
    try:
        event_id = _parse_id((callback.data or "").removeprefix("unsched:"))
    except ValueError:
        await answer_button(callback, texts.BUTTON_BAD_DATA)
        return
    try:
        async with UnitOfWork(session_factory, user.id) as uow:
            result = await cancel_message(uow, event_id)
            await uow.commit()
    except NotFound:
        await answer_button(callback, texts.BUTTON_NOT_FOUND)
        return

    await answer_button(callback, _toast(result.message))
    await _remove_buttons(callback)


async def _send_draft(
    callback: CallbackQuery, text: str, markup: InlineKeyboardMarkup | None
) -> None:
    """The text of a draft survives a link Telegram does not take."""
    try:
        await send_to_chat(callback, text, markup, ParseMode.HTML)
    except TelegramBadRequest:
        if not has_link(markup):
            raise
        logger.warning("link button refused", extra={"action": "draft_link"})
        await send_to_chat(callback, text, parse_mode=ParseMode.HTML)
        await send_to_chat(callback, texts.DRAFT_BUTTON_REFUSED)


def _parse_pick_data(data: str, prefix: str = "pick") -> tuple[UUID, int] | None:
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != prefix:
        return None
    try:
        return UUID(hex=parts[1]), _parse_id(parts[2])
    except ValueError:
        return None


def _toast(text: str) -> str:
    """Telegram rejects a callback answer longer than CALLBACK_ANSWER_MAX characters."""
    if len(text) <= CALLBACK_ANSWER_MAX:
        return text
    return text[: CALLBACK_ANSWER_MAX - 1] + "…"


def _log_failure(button: str, exc: ServiceError) -> None:
    logger.info(
        "button %s rejected: %s",
        button,
        type(exc).__name__,
        extra={"action": "button_rejected"},
    )


def _parse_project_data(data: str) -> tuple[str, UUID, int | None] | None:
    parts = data.split(":")
    if len(parts) < 3 or parts[0] != "proj":
        return None
    action, raw = parts[1], parts[2]
    expected = 4 if action == "set" else 3
    if action not in ("new", "pick", "none", "set") or len(parts) != expected:
        return None
    try:
        pending_id = UUID(hex=raw)
        project_id = _parse_id(parts[3]) if action == "set" else None
    except ValueError:
        return None
    return action, pending_id, project_id


async def _remove_buttons(callback: CallbackQuery) -> None:
    """The pressed buttons are used up; leaving them would invite a second press."""
    await redraw(callback, None)
