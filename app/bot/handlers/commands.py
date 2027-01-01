"""Commands and menu buttons: help, task lists, projects; and the answer to anything unknown.

The commands router goes before `messages`, the fallback router after it: it answers
what no other handler took, so the owner's message is never met with silence. A forwarded
command or button label is data and is left to `messages`.
"""

from aiogram import F, Router
from aiogram.enums import ContentType, ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot import texts
from app.bot.clean_chat import keep_request
from app.bot.commands import COMMANDS
from app.bot.keyboards import menu_keyboard, task_list_keyboard
from app.bot.render import render_projects, render_task_list
from app.db.models import User
from app.services.context import list_projects
from app.services.lists import ListName, open_list
from app.services.uow import UnitOfWork

MENU_LISTS = {label: ListName(name) for name, label in texts.MENU_BUTTONS.items()}

# What a person can send besides text and voice; service messages are not answered.
UNSUPPORTED = {
    ContentType.ANIMATION,
    ContentType.AUDIO,
    ContentType.CHECKLIST,
    ContentType.CONTACT,
    ContentType.DICE,
    ContentType.DOCUMENT,
    ContentType.GAME,
    ContentType.LOCATION,
    ContentType.PAID_MEDIA,
    ContentType.PHOTO,
    ContentType.POLL,
    ContentType.STICKER,
    ContentType.STORY,
    ContentType.VENUE,
    ContentType.VIDEO,
    ContentType.VIDEO_NOTE,
}


def create_router() -> Router:
    """A fresh router per call: aiogram lets a router join only one parent."""
    router = Router(name="commands")
    own = ~F.forward_origin
    router.message.register(on_help, own, Command("start", "help", ignore_case=True))
    router.message.register(on_list, own, Command(*ListName, ignore_case=True))
    router.message.register(on_menu_button, own, F.text.in_(MENU_LISTS))
    router.message.register(on_projects, own, Command("projects", ignore_case=True))
    router.message.register(on_projects, own, F.text == texts.MENU_PROJECTS)
    return router


def create_fallback_router() -> Router:
    router = Router(name="fallback")
    router.message.register(on_unknown_command, F.text.startswith("/"))
    router.message.register(on_unsupported, F.content_type.in_(UNSUPPORTED))
    return router


async def on_help(message: Message) -> None:
    lines = [f"/{name} — {text}" for name, text in COMMANDS.items() if name != "start"]
    await message.answer(
        texts.HELP.format(commands="\n".join(lines)),
        reply_markup=menu_keyboard(),
        parse_mode=None,
    )


async def on_list(
    message: Message,
    command: CommandObject,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _send_list(message, ListName(command.command.lower()), user, session_factory)


async def on_menu_button(
    message: Message, user: User, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await _send_list(message, MENU_LISTS[message.text or ""], user, session_factory)


async def _send_list(
    message: Message,
    name: ListName,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with UnitOfWork(session_factory, user.id) as uow:
        found = await open_list(uow, name)
        await uow.commit()
    if not found.tasks:
        await message.answer(texts.LIST_EMPTY[name], parse_mode=None)
        return
    await message.answer(
        f"<b>{texts.LIST_TITLES[name]}</b>\n{render_task_list(found)}",
        reply_markup=task_list_keyboard(found.tasks),
        parse_mode=ParseMode.HTML,
    )


async def on_projects(
    message: Message, user: User, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    async with UnitOfWork(session_factory, user.id) as uow:
        projects = await list_projects(uow)
    await message.answer(render_projects(projects), parse_mode=ParseMode.HTML)


async def on_unknown_command(message: Message) -> None:
    await message.answer(texts.UNKNOWN_COMMAND, parse_mode=None)


async def on_unsupported(message: Message) -> None:
    keep_request()
    await message.answer(texts.UNSUPPORTED_MESSAGE, parse_mode=None)
