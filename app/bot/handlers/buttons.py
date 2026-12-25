"""Answers to a pressed button that arrive even if the press or its message is old."""

import logging

from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, InlineKeyboardMarkup

logger = logging.getLogger(__name__)


async def answer_button(
    callback: CallbackQuery, text: str | None = None, *, show_alert: bool | None = None
) -> None:
    """Answer the press; a refusal is only logged, so that the rest of the handler runs.

    Telegram takes no answer to a press that waited too long, e.g. while the bot was off.
    """
    try:
        await callback.answer(text, show_alert=show_alert)
    except TelegramAPIError as exc:
        logger.warning(
            "button not answered: %s", type(exc).__name__, extra={"action": "answer_button"}
        )


async def send_to_chat(
    callback: CallbackQuery,
    text: str,
    markup: InlineKeyboardMarkup | None = None,
    parse_mode: ParseMode | None = None,
) -> None:
    """A new message to the chat of the button; the pressed one may be out of the bot's reach."""
    if callback.bot is None:  # never for an update fed by the dispatcher
        raise RuntimeError("the button has no bot")
    chat_id = callback.from_user.id if callback.message is None else callback.message.chat.id
    await callback.bot.send_message(chat_id, text, reply_markup=markup, parse_mode=parse_mode)
