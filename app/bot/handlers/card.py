"""Buttons of a task card: `edit:`, `card:<id>:<action>[:<value>]`, `move:<id>:pick`, `task:`.

«Изменить» replaces the card's buttons with a menu; a choice in it calls one service and
redraws the card. The menu's «Назад» carries the ID of the action «Отменить» reverts,
so a look into the menu does not lose it.
"""

import logging
import re
from dataclasses import dataclass
from datetime import date, timedelta
from html import escape
from typing import Any

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot import texts
from app.bot.clean_chat import press_failed
from app.bot.handlers.buttons import answer_button, send_to_chat
from app.bot.handlers.messages import Answer, outcome_answers
from app.bot.keyboards import (
    calendar_keyboard,
    category_keyboard,
    confirm_keyboard,
    due_keyboard,
    edit_menu_keyboard,
    is_card,
    priority_keyboard,
    project_keyboard,
    undo_id_of,
    without_task,
)
from app.db.models import Task, TaskKind, TaskPriority, User
from app.services.assistant import CallOutcome
from app.services.dates import user_timezone
from app.services.errors import NotFound, ServiceError
from app.services.projects.service import active_projects, toggle_project
from app.services.results import Result
from app.services.tasks.service import (
    complete_task,
    delete_task,
    get_task,
    move_to_day,
    set_category,
    set_priority,
)
from app.services.uow import UnitOfWork

logger = logging.getLogger(__name__)

# Action -> pattern of its value. An empty pattern: the action has no value.
VALUES = {
    "back": r"[0-9]{1,19}",
    "done": "",
    "del": "",
    "nop": "",
    "due": "none|" + "|".join(str(days) for days in texts.DUE_SHORTCUTS),
    "cal": r"[0-9]{4}-(0[1-9]|1[0-2])",
    "day": r"[0-9]{4}-[0-9]{2}-[0-9]{2}",
    "prio": "|".join(TaskPriority),
    "cat": r"[0-9]{1,9}",
    "proj": r"[0-9]{1,19}",
}


@dataclass(frozen=True)
class View:
    """What a press shows: a toast, new buttons, a new text of the card or a new message."""

    toast: str | None = None
    text: str | None = None
    markup: InlineKeyboardMarkup | None = None
    new_message: bool = False


def create_router() -> Router:
    router = Router(name="card")
    router.callback_query.register(
        on_card_button, F.data.regexp(r"^(edit:|task:|card:|move:\d+:pick$)")
    )
    return router


async def on_card_button(
    callback: CallbackQuery, user: User, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    parsed = _parse(callback.data or "")
    if parsed is None:
        await answer_button(callback, texts.BUTTON_BAD_DATA)
        return
    task_id, action, value = parsed
    if action == "nop":
        await answer_button(callback)
        return

    message: Any = callback.message
    markup = message.reply_markup if isinstance(message, Message) else None
    view: View | None = None
    try:
        async with UnitOfWork(session_factory, user.id) as uow:
            task = await _find(uow, task_id)
            if task is not None:
                view = await _act(uow, task, action, value, undo_id_of(markup))
                await uow.commit()
    except NotFound:
        await answer_button(callback, texts.BUTTON_NOT_FOUND)
        return
    except ServiceError as exc:
        logger.info(
            "button card:%s rejected: %s",
            action,
            type(exc).__name__,
            extra={"action": "button_rejected"},
        )
        press_failed()
        await answer_button(callback, texts.BUTTON_FAILED)
        return

    if view is None:
        await answer_button(callback, texts.TASK_GONE)
        if markup is not None:
            await redraw(callback, without_task(markup, task_id))
        return
    await answer_button(callback, view.toast)
    if view.new_message:
        await send_to_chat(callback, view.text or "", view.markup, ParseMode.HTML)
    elif view.markup is not None:
        await redraw(callback, view.markup, view.text)


async def redraw(
    callback: CallbackQuery, markup: InlineKeyboardMarkup | None, text: str | None = None
) -> None:
    """Replace the buttons of the pressed message, and its text if given."""
    message: Any = callback.message
    if not isinstance(message, Message):
        return
    try:
        if text is None:
            await message.edit_reply_markup(reply_markup=markup)
        else:
            await message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
    except TelegramBadRequest:  # e.g. nothing has changed or the message is too old
        logger.info("could not replace buttons", extra={"action": "replace_buttons"})


async def card_after_undo(
    uow: UnitOfWork, markup: InlineKeyboardMarkup | None, result: Result
) -> View | None:
    """The card «Отменить» was pressed on, as it is now; None if it was no card.

    Undoing a creation archives the task, then the card keeps its text and no buttons.
    """
    if markup is None or not result.entity_ids or not is_card(markup, result.entity_ids[0]):
        return None
    task_id = result.entity_ids[0]
    if await _find(uow, task_id) is None:
        return View()
    text, buttons = await _card(uow, task_id)
    return View(text=text, markup=buttons)


def _parse(data: str) -> tuple[int, str, str | None] | None:
    """Task ID, action and value; None for data no keyboard of the bot makes."""
    prefix, *parts = data.split(":")
    if not parts or not re.fullmatch(r"[0-9]+", parts[0]):
        return None
    task_id = int(parts[0])
    if prefix == "edit":
        return (task_id, "menu", None) if len(parts) == 1 else None
    if prefix == "task":
        return (task_id, "open", None) if len(parts) == 1 else None
    if prefix == "move":
        return task_id, "pick", None
    if len(parts) not in (2, 3) or parts[1] not in VALUES:
        return None
    action, value = parts[1], parts[2] if len(parts) == 3 else None
    if value is None:
        return None if action == "day" else (task_id, action, None)
    if not VALUES[action] or not re.fullmatch(VALUES[action], value):
        return None
    if action in ("cal", "day"):
        try:
            date.fromisoformat(value if action == "day" else f"{value}-01")
        except ValueError:
            return None
    return task_id, action, value


async def _find(uow: UnitOfWork, task_id: int) -> Task | None:
    try:
        return await get_task(uow, task_id)
    except NotFound:
        return None


async def _card(uow: UnitOfWork, task_id: int, undo_id: int | None = None) -> Answer:
    return await _changed_card(
        uow, Result(ok=True, message="", entity_ids=[task_id], action_log_id=undo_id)
    )


async def _changed_card(uow: UnitOfWork, result: Result) -> Answer:
    [card] = await outcome_answers(uow, CallOutcome(tool="update_task", result=result))
    return card


async def _act(
    uow: UnitOfWork, task: Task, action: str, value: str | None, undo_id: int | None
) -> View:
    if action == "del":
        question = await delete_task(uow, task.id)
        return View(
            text=escape(question.summary), markup=confirm_keyboard(question.id), new_message=True
        )
    if action == "back":
        text, markup = await _card(uow, task.id, int(value) if value else None)
        return View(text=text, markup=markup)
    if action == "open":
        # From the list of several tasks, which keeps the buttons of the others.
        text, markup = await _card(uow, task.id)
        return View(text=text, markup=markup, new_message=True)
    if action == "pick":
        # The button stands under a list, which stays as it is.
        text, _ = await _card(uow, task.id)
        return View(text=text, markup=_due_menu(task, None), new_message=True)
    if action == "done" or (value is not None and action != "cal"):
        result = await _change(uow, task.id, action, value or "")
        if result.action_log_id is None:  # nothing changed: «Отменить» stays for the last change
            result = result.model_copy(update={"action_log_id": undo_id})
        text, markup = await _changed_card(uow, result)
        return View(toast=result.message, text=text, markup=markup)
    menu = await _menu(uow, task, action, value, undo_id)
    return View(markup=menu) if menu is not None else View(toast=texts.NO_PROJECTS_YET)


async def _change(uow: UnitOfWork, task_id: int, action: str, value: str) -> Result:
    if action == "done":
        return await complete_task(uow, task_id)
    if action == "due":
        day = None if value == "none" else await _today(uow) + timedelta(days=int(value))
        return await move_to_day(uow, task_id, day)
    if action == "day":
        return await move_to_day(uow, task_id, date.fromisoformat(value))
    if action == "prio":
        return await set_priority(uow, task_id, TaskPriority(value))
    if action == "cat":
        return await set_category(uow, task_id, int(value))
    return await toggle_project(uow, task_id, int(value) or None)  # 0: without projects


async def _menu(
    uow: UnitOfWork, task: Task, action: str, value: str | None, undo_id: int | None
) -> InlineKeyboardMarkup | None:
    """The keyboard the button opens; None when there is no project to choose."""
    if action == "menu":
        return edit_menu_keyboard(task.id, undo_id=undo_id)
    if action == "due":
        return _due_menu(task, undo_id)
    if action == "cal":
        today = await _today(uow)
        month = date.fromisoformat(f"{value}-01") if value else today
        return calendar_keyboard(task.id, month, today, undo_id=undo_id)
    if action == "prio":
        return priority_keyboard(task.id, task.priority, undo_id=undo_id)
    if action == "cat":
        categories = await uow.categories.list_all()
        return category_keyboard(task.id, categories, task.category_id, undo_id=undo_id)
    linked = await uow.tasks.project_ids(task.id)
    projects = await active_projects(uow)
    if not projects and not linked:
        return None
    return project_keyboard(task.id, projects, linked, undo_id=undo_id)


def _due_menu(task: Task, undo_id: int | None) -> InlineKeyboardMarkup:
    can_clear = task.due_at is not None and task.kind != TaskKind.MEETING
    return due_keyboard(task.id, can_clear=can_clear, undo_id=undo_id)


async def _today(uow: UnitOfWork) -> date:
    return uow.clock.now().astimezone(await user_timezone(uow)).date()
