"""Inline keyboards. Callback prefixes are listed in docs/API.md."""

from uuid import UUID

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.bot import texts


def task_card_keyboard(*, task_id: int, action_log_id: int | None) -> InlineKeyboardMarkup:
    """Buttons under a task card: "Отменить" (if there is something to undo) and "Изменить"."""
    row: list[InlineKeyboardButton] = []
    if action_log_id is not None:
        row.append(
            InlineKeyboardButton(text=texts.BUTTON_UNDO, callback_data=f"undo:{action_log_id}")
        )
    row.append(InlineKeyboardButton(text=texts.BUTTON_EDIT, callback_data=f"edit:{task_id}"))
    return InlineKeyboardMarkup(inline_keyboard=[row])


def confirm_keyboard(pending_id: UUID) -> InlineKeyboardMarkup:
    """Buttons under a pending action: confirm or reject it."""
    confirm = InlineKeyboardButton(text=texts.BUTTON_CONFIRM, callback_data=f"confirm:{pending_id}")
    reject = InlineKeyboardButton(text=texts.BUTTON_REJECT, callback_data=f"reject:{pending_id}")
    return InlineKeyboardMarkup(inline_keyboard=[[confirm, reject]])
