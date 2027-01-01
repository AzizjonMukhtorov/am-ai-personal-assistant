"""The bot's commands and their menu in Telegram."""

import logging

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BotCommand

logger = logging.getLogger(__name__)

# Command -> its description in the menu and in /help, in this order. The task lists and the
# projects are buttons under the chat (F-38d); their commands still work when typed.
COMMANDS = {
    "namaz": "намаз: время, отметки и серия",
    "settings": "настройки",
    "help": "что умеет бот",
    "start": "начать",
}


async def set_command_menu(bot: Bot) -> None:
    """Show the commands in Telegram; without the menu the bot still works."""
    try:
        await bot.set_my_commands(
            [BotCommand(command=name, description=text) for name, text in COMMANDS.items()]
        )
    except TelegramAPIError as exc:
        logger.warning(
            "command menu not set: %s", type(exc).__name__, extra={"action": "command_menu"}
        )
