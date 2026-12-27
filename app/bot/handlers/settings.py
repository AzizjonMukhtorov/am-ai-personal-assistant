"""`/settings` and its `set:` buttons: the settings changed without the model.

The buttons keep their state in the callback data:
`set:home`, `set:on:<message>:<0|1>`, `set:times:<message>`, `set:at:<message>:<HHMM>`,
`set:tz`, `set:zone:<IANA name>`, `set:notion`, `set:rebase[:<pending>]`.
"""

import logging
from collections.abc import Sequence
from datetime import time
from typing import Any
from uuid import UUID

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot import texts
from app.bot.handlers.buttons import answer_button, send_to_chat
from app.bot.handlers.card import redraw
from app.bot.keyboards import (
    SETTINGS_FIELDS,
    recreate_keyboard,
    settings_keyboard,
    settings_times_keyboard,
    settings_zones_keyboard,
)
from app.bot.render import render_paused_check, render_settings
from app.bot.schedule import Reschedule, apply_schedule
from app.db.models import User
from app.notion.connect import NotionSetup
from app.services.errors import NightEveningTime, NotFound, PendingExpired, ServiceError
from app.services.notion.service import (
    connect_notion,
    offer_recreation,
    open_question,
    recreate_notion,
)
from app.services.results import NotionConnection, NotionField, NotionProblem, SettingsView
from app.services.settings.service import UpdateSettingsData, settings_view, update_settings
from app.services.uow import UnitOfWork

logger = logging.getLogger(__name__)


def create_router() -> Router:
    """A fresh router per call: aiogram lets a router join only one parent."""
    router = Router(name="settings")
    router.message.register(on_settings, ~F.forward_origin, Command("settings", ignore_case=True))
    router.callback_query.register(on_settings_button, F.data.startswith("set:"))
    return router


async def on_settings(
    message: Message,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
    notion: NotionSetup | None = None,
) -> None:
    async with UnitOfWork(session_factory, user.id) as uow:
        view = await settings_view(uow)
    await message.answer(
        render_settings(view, notion_configured=notion is not None),
        reply_markup=_main_keyboard(view, user, notion),
        parse_mode=ParseMode.HTML,
    )


async def on_settings_button(
    callback: CallbackQuery,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
    reschedule: Reschedule | None = None,
    notion: NotionSetup | None = None,
) -> None:
    if callback.data == "set:notion":
        await _connect(callback, user, session_factory, notion)
        return
    if callback.data == "set:rebase":
        await _offer_new_bases(callback, user, session_factory, notion)
        return
    if (callback.data or "").startswith("set:rebase:"):
        await _make_new_bases(callback, user, session_factory, notion)
        return
    action, _, argument = (callback.data or "").removeprefix("set:").partition(":")
    data: UpdateSettingsData | None = None
    if action in ("on", "at", "zone"):
        data = _change(action, argument)
    if not _is_known(action, argument, data):
        await answer_button(callback, texts.BUTTON_BAD_DATA)
        return
    try:
        async with UnitOfWork(session_factory, user.id) as uow:
            if data is not None:
                await update_settings(uow, data)
            view = await settings_view(uow)
            await uow.commit()
    except NightEveningTime:
        reason = texts.NIGHT_EVENING
        await answer_button(callback, reason[0].upper() + reason[1:], show_alert=True)
        return
    except ServiceError as exc:
        logger.info(
            "button set: rejected: %s", type(exc).__name__, extra={"action": "button_rejected"}
        )
        await answer_button(callback, texts.BUTTON_FAILED)
        return
    applied = data is None or await apply_schedule(reschedule)
    if applied:
        await answer_button(callback)
    else:
        await answer_button(callback, texts.SCHEDULE_FAILED, show_alert=True)
    text = render_settings(view, notion_configured=notion is not None)
    keyboard = _keyboard(action, argument, view) or _main_keyboard(view, user, notion)
    await redraw(callback, keyboard, text)


async def _connect(
    callback: CallbackQuery,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
    notion: NotionSetup | None,
) -> None:
    """Create the databases; the only thing that writes to Notion on its own button."""
    if notion is None:
        await answer_button(callback, texts.NOTION_NOT_CONFIGURED, show_alert=True)
        return
    # Notion may take longer than Telegram waits for the answer to a button.
    await answer_button(callback, texts.NOTION_CONNECTING)
    async with UnitOfWork(session_factory, user.id) as uow:
        was_connected = (await settings_view(uow)).notion_connected
        outcome = await connect_notion(uow, notion)
        view = await settings_view(uow)
        await uow.commit()
    await send_to_chat(callback, _connection_text(outcome, was_connected, view.notion_broken))
    await redraw(
        callback,
        _main_keyboard(view, user, notion),
        render_settings(view, notion_configured=True),
    )


async def _offer_new_bases(
    callback: CallbackQuery,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
    notion: NotionSetup | None,
) -> None:
    """Check once more and ask; nothing is made here."""
    if notion is None:
        await answer_button(callback, texts.NOTION_NOT_CONFIGURED, show_alert=True)
        return
    async with UnitOfWork(session_factory, user.id) as uow:
        connected = (await settings_view(uow)).notion_connected
    if not connected:  # an old button: connecting is not what was asked for
        await answer_button(callback, texts.BUTTON_EXPIRED)
        return
    await answer_button(callback, texts.NOTION_CONNECTING)
    async with UnitOfWork(session_factory, user.id) as uow:
        outcome = await connect_notion(uow, notion)
        broken = (await settings_view(uow)).notion_broken
        pending_id = await offer_recreation(uow) if outcome.gone else None
        await uow.commit()
    if pending_id is None:
        await send_to_chat(callback, _connection_text(outcome, True, broken))
        return
    question = texts.NOTION_RECREATE_QUESTION.format(bases=_names(outcome.gone))
    await send_to_chat(callback, question, recreate_keyboard(pending_id))


async def _make_new_bases(
    callback: CallbackQuery,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
    notion: NotionSetup | None,
) -> None:
    try:
        pending_id = UUID(hex=(callback.data or "").removeprefix("set:rebase:"))
    except ValueError:
        await answer_button(callback, texts.BUTTON_BAD_DATA)
        return
    if notion is None:
        await answer_button(callback, texts.NOTION_NOT_CONFIGURED, show_alert=True)
        return
    try:
        # Looked at first: Notion may take longer than Telegram waits for the answer.
        async with UnitOfWork(session_factory, user.id) as uow:
            done = (await open_question(uow, pending_id)).resolved_at is not None
    except NotFound:
        await answer_button(callback, texts.BUTTON_NOT_FOUND)
        return
    except PendingExpired:
        await answer_button(callback, texts.BUTTON_EXPIRED)
        return
    if done:
        await answer_button(callback, texts.ALREADY_DONE)
        await redraw(callback, None)
        return
    await answer_button(callback, texts.NOTION_CONNECTING)
    try:
        async with UnitOfWork(session_factory, user.id) as uow:
            outcome = await recreate_notion(uow, notion, pending_id)
            await uow.commit()
    except (NotFound, PendingExpired):  # another press was faster
        await send_to_chat(callback, texts.BUTTON_EXPIRED)
        return
    if outcome.problem is not None:  # the buttons stay for another try
        await send_to_chat(callback, _connection_text(outcome, was_connected=True))
        return
    await redraw(callback, None)
    if outcome.created:
        text = texts.NOTION_RECREATED.format(bases=_names(outcome.created))
    else:
        text = texts.NOTION_NOTHING_TO_RECREATE
    await send_to_chat(callback, text)


def _names(bases: list[str]) -> str:
    return ", ".join(f"«{title}»" for title in bases)


def _connection_text(
    outcome: NotionConnection, was_connected: bool, broken: Sequence[NotionField] = ()
) -> str:
    if outcome.problem is NotionProblem.BASE_MISSING and outcome.gone:
        return texts.NOTION_GONE.format(bases=_names(outcome.gone))
    if outcome.problem is not None:
        return texts.NOTION_PROBLEMS[outcome.problem].format(base=outcome.base)
    if broken:
        return render_paused_check(broken)
    if outcome.created:
        done = texts.NOTION_CREATED.format(bases=_names(outcome.created))
    elif was_connected:
        return texts.NOTION_ALREADY
    else:
        done = texts.NOTION_FOUND
    return f"{done}\n{texts.NOTION_NOT_SENT_YET}"


def _is_known(action: str, argument: str, data: UpdateSettingsData | None) -> bool:
    if action in ("home", "tz"):
        return not argument
    if action == "times":
        return argument in SETTINGS_FIELDS
    return data is not None


def _change(action: str, argument: str) -> UpdateSettingsData | None:
    """The settings the button sets; None if its data is broken."""
    values: dict[str, Any]
    if action == "zone":
        values = {"timezone": argument}
    else:
        key, _, value = argument.partition(":")
        field = SETTINGS_FIELDS.get(key)
        if field is None:
            return None
        if action == "on" and value in ("0", "1"):
            values = {f"{field}_enabled": value == "1"}
        elif action == "at" and len(value) == 4 and value.isascii() and value.isdigit():
            hour, minute = int(value[:2]), int(value[2:])
            if hour > 23 or minute > 59:
                return None
            values = {f"{field}_time": time(hour, minute)}
        else:
            return None
    return UpdateSettingsData(**values)


def _main_keyboard(
    view: SettingsView, user: User, notion: NotionSetup | None
) -> InlineKeyboardMarkup:
    return settings_keyboard(view, notion_gone=notion is not None and user.id in notion.gone)


def _keyboard(action: str, argument: str, view: SettingsView) -> InlineKeyboardMarkup | None:
    """The keyboard the button opens; None for the main one."""
    if action == "times":
        return settings_times_keyboard(argument)
    if action == "tz":
        return settings_zones_keyboard(view.timezone)
    return None
