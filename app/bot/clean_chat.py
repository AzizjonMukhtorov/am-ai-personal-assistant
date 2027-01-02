"""The clean chat (F-38e, ADR-053): a new message takes the place of the previous ones.

`install` puts one object on both sides of the bot. It sees every message the bot sends, from
the handlers and the jobs alike, and every update of the owner. Handling one update is a turn:
its answers stay together, and when it ends, the messages of the earlier turns are deleted.
A message sent outside of a turn (a briefing, a reminder) is a turn of its own.

Messages sent outside of a turn that come together, e.g. both messages of the evening, stay
together: the second must not take away the first before it is read.

Messages are deleted only after the new one is in the chat. The ones marked with `waiting` stay
till a button under them is pressed. The keyboard under the chat lives on a short message of its
own, as Telegram clients take the keyboard away together with its message. Every turn that says
something brings it anew: the bot is not told when the owner clears the chat or folds the
keyboard.

A failure here is only logged: keeping the chat clean must not cost the owner an answer.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic
from typing import Any, cast
from uuid import uuid4

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.client.session.middlewares.base import (
    BaseRequestMiddleware,
    NextRequestMiddlewareType,
)
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.methods import (
    EditMessageReplyMarkup,
    EditMessageText,
    Response,
    SendMessage,
    TelegramMethod,
)
from aiogram.methods.base import TelegramType
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    TelegramObject,
    Update,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot import texts
from app.bot.handlers.buttons import answer_button
from app.bot.keyboards import menu_keyboard
from app.db.models import ChatMessageKind
from app.services.chat.service import (
    note_message,
    outdated_messages,
    parts_of,
    release_message,
)
from app.services.uow import UnitOfWork
from app.services.users import find_user_id

logger = logging.getLogger(__name__)

# Telegram's limit for one deleteMessages.
DELETE_MAX = 100
# A job notes what it sent only after the old messages are deleted. Telegram is waited for no
# longer than this, or a stop of the bot meanwhile would bring the same reminder again.
DELETE_TIMEOUT_S = 5
# Messages of the jobs sent within this time of each other are shown together.
TOGETHER_S = 5 * 60
HIDE = "hide:"


@dataclass(frozen=True)
class Mark:
    """What is special about the messages being sent."""

    passing: bool = False
    subject: str | None = None
    replaces: str | None = None
    close: bool = False


@dataclass
class Turn:
    """The handling of one update, or one message sent by a job."""

    user_id: int
    id: str = field(default_factory=lambda: uuid4().hex)
    # Of this turn, but not needed once there is an answer.
    passing: list[int] = field(default_factory=list)
    request: int | None = None
    keep_request: bool = False
    pressed: int | None = None
    # The press came to nothing: the message goes on waiting for it.
    press_failed: bool = False
    # The press took an earlier one back: the message waits as before it.
    wait_again: bool = False
    # The pressed message has lost its buttons: nothing more can be done with it.
    used_up: bool = False
    answered: bool = False
    menu_sent: bool = False
    over: bool = False


_turn: ContextVar[Turn | None] = ContextVar("turn", default=None)
_mark: ContextVar[Mark] = ContextVar("mark", default=Mark())  # noqa: B039 - frozen


@contextmanager
def waiting(subject: str, *, replaces: str | None = None, close: bool = False) -> Iterator[None]:
    """Messages sent inside stay till a button under one of them is pressed.

    `subject` is common to the parts of one thing. `replaces` names what they come instead of.
    `close` adds the button «Убрать», for a message whose own buttons do not reach the bot.
    """
    with _marked(Mark(subject=subject, replaces=replaces, close=close)):
        yield


@contextmanager
def passing() -> Iterator[None]:
    """Messages sent inside go as soon as the answer is there."""
    with _marked(Mark(passing=True)):
        yield


@contextmanager
def _marked(mark: Mark) -> Iterator[None]:
    token = _mark.set(mark)
    try:
        yield
    finally:
        _mark.reset(token)


def keep_request() -> None:
    """The owner's message was not dealt with: it stays next to the answer, to be used again."""
    turn = _turn.get()
    if turn is not None:
        turn.keep_request = True


def press_failed() -> None:
    """What was pressed for is not done and may be tried again: the message still waits."""
    turn = _turn.get()
    if turn is not None:
        turn.press_failed = True


def wait_again() -> None:
    """The press undid what was done under the message: it waits for a press once more."""
    turn = _turn.get()
    if turn is not None:
        turn.wait_again = True


@contextmanager
def _quietly(what: str) -> Iterator[None]:
    try:
        yield
    except Exception as exc:  # noqa: BLE001 - see the module: the answer comes first
        logger.warning("%s: %s", what, type(exc).__name__, extra={"action": "clean_chat"})


class CleanChat(BaseRequestMiddleware):
    def __init__(
        self, bot: Bot, session_factory: async_sessionmaker[AsyncSession], owner_telegram_id: int
    ) -> None:
        self._bot = bot
        self._session_factory = session_factory
        self._owner = owner_telegram_id
        # Turns that are not over: a message of another update must not take their messages away.
        self._active: set[str] = set()
        self._sweeping = asyncio.Lock()
        # The turn shared by the messages of the jobs that come together.
        self._jobs_turn = ""
        self._jobs_at = float("-inf")

    # --- what the bot sends ---

    async def __call__(
        self,
        make_request: NextRequestMiddlewareType[TelegramType],
        bot: Bot,
        method: TelegramMethod[TelegramType],
    ) -> Response[TelegramType]:
        if isinstance(method, SendMessage) and method.chat_id == self._owner:
            sent: Any = await self._send(make_request, bot, method)
            return cast(Response[TelegramType], sent)
        result = await make_request(bot, method)
        if (
            isinstance(method, EditMessageReplyMarkup | EditMessageText)
            and method.chat_id == self._owner
            and method.message_id is not None
            and method.reply_markup is None
        ):
            await self._buttons_gone(method.message_id)
        return result

    async def _send(self, make_request: Any, bot: Bot, method: SendMessage) -> Any:
        # Any: aiogram types the request by its method, which is replaced here.
        turn, mark = _turn.get(), _mark.get()
        alone = turn is None or turn.over
        if alone:
            user_id = None
            with _quietly("user not found"):
                user_id = await self._user_id()
            if user_id is None:
                return await make_request(bot, method)
            turn = Turn(user_id, id=self._together())
        assert turn is not None
        with _quietly("menu not sent"):
            await self._bring_menu(turn, renew=alone)
            if isinstance(method.reply_markup, ReplyKeyboardMarkup):
                method = method.model_copy(update={"reply_markup": None})
        if mark.close:
            method = method.model_copy(update={"reply_markup": _with_close(method.reply_markup)})

        message = await make_request(bot, method)
        if alone:
            self._jobs_at = monotonic()
        with _quietly("message not noted"):
            await self._note(turn, message.message_id, mark, method)
            if alone:
                await self._sweep(turn)
        return message

    def _together(self) -> str:
        """The turn of a message sent by a job: the one of the last such message, if recent."""
        now = monotonic()
        if now - self._jobs_at > TOGETHER_S:
            self._jobs_turn, self._jobs_at = uuid4().hex, now
        return self._jobs_turn

    async def _note(self, turn: Turn, message_id: int, mark: Mark, method: SendMessage) -> None:
        kind = ChatMessageKind.SHOWN
        if isinstance(method.reply_markup, ReplyKeyboardMarkup):
            kind = ChatMessageKind.MENU
        elif mark.subject is not None:
            kind = ChatMessageKind.WAITING
        if mark.passing:
            turn.passing.append(message_id)
        else:
            turn.answered = True
        async with self._uow(turn.user_id) as uow:
            await note_message(
                uow,
                message_id,
                kind=kind,
                turn=turn.id,
                subject=mark.subject,
                replaces=mark.replaces,
            )
            await uow.commit()

    async def _bring_menu(self, turn: Turn, *, renew: bool) -> None:
        """A new message that holds the keyboard, once a turn; the old one goes at its end.

        With `renew` only if there was one before: the first comes with an answer to the owner.
        """
        if turn.menu_sent:
            return
        async with self._uow(turn.user_id) as uow:
            # Messages of the jobs that come together are one turn, but not one `Turn`.
            last = await uow.chat.menu_turn()
        if last == turn.id or (renew and last is None):
            return
        session = self._bot.session
        method = SendMessage(
            chat_id=self._owner,
            text=texts.MENU_ANCHOR,
            reply_markup=menu_keyboard(),
            disable_notification=True,
        )
        # Past this middleware, which would take it for an answer.
        message = await session.make_request(self._bot, method)
        turn.menu_sent = True
        async with self._uow(turn.user_id) as uow:
            await note_message(uow, message.message_id, kind=ChatMessageKind.MENU, turn=turn.id)
            await uow.commit()

    async def _buttons_gone(self, message_id: int) -> None:
        turn = _turn.get()
        if turn is not None and turn.pressed == message_id:
            turn.used_up = True
        with _quietly("message not released"):
            user_id = await self._user_id() if turn is None else turn.user_id
            if user_id is not None:
                # Alone: a newer message about the same may still wait for a press.
                async with self._uow(user_id) as uow:
                    await uow.chat.release(message_id)
                    await uow.commit()

    # --- what the owner does ---

    async def begin(self, user_id: int, update: Update) -> Turn:
        turn = Turn(user_id)
        self._active.add(turn.id)
        query = update.callback_query
        if query is not None and query.message is not None:
            turn.pressed = query.message.message_id
        if update.message is not None:
            turn.request = update.message.message_id
            with _quietly("request not noted"):
                async with self._uow(user_id) as uow:
                    await note_message(uow, turn.request, kind=ChatMessageKind.SHOWN, turn=turn.id)
                    await uow.commit()
        return turn

    async def end(self, turn: Turn, *, handled: bool) -> None:
        turn.over = True
        self._active.discard(turn.id)
        if not handled:  # what came before stays: the owner may need it to try again
            return
        with _quietly("chat not cleaned"):
            if turn.pressed is not None and turn.wait_again:
                async with self._uow(turn.user_id) as uow:
                    await uow.chat.hold(turn.pressed)
                    await uow.commit()
            elif turn.pressed is not None and not turn.press_failed:
                await self._release(turn.user_id, turn.pressed, turn)
            if turn.answered:
                await self._sweep(turn)

    async def hide(self, callback: CallbackQuery, user_id: int) -> bool:
        """Delete the pressed message with its other parts; whether Telegram did it."""
        if callback.message is None:
            return False
        pressed = callback.message.message_id
        async with self._uow(user_id) as uow:
            parts = await parts_of(uow, pressed)
        return pressed in await self._delete(user_id, parts)

    # --- cleaning ---

    async def _sweep(self, turn: Turn) -> None:
        """Delete what the messages of this turn came instead of."""
        async with self._sweeping:
            async with self._uow(turn.user_id) as uow:
                old = await outdated_messages(uow, {turn.id, *self._active})
                await uow.commit()
            if turn.pressed is not None and not turn.used_up:
                # A list goes on with its other tasks, a card waits for the answer.
                old = [message_id for message_id in old if message_id != turn.pressed]
            old += turn.passing
            if turn.request is not None and not turn.keep_request:
                old.append(turn.request)
            await self._delete(turn.user_id, old)

    async def _delete(self, user_id: int, message_ids: list[int]) -> set[int]:
        """Delete and forget the messages; the deleted ones.

        What a passing error kept in the chat is remembered, and tried again with the next
        message. What Telegram refuses to delete is forgotten. All of it takes no longer than
        `DELETE_TIMEOUT_S`.
        """
        deleted: set[int] = set()
        refused: set[int] = set()
        try:
            async with asyncio.timeout(DELETE_TIMEOUT_S):
                for start in range(0, len(message_ids), DELETE_MAX):
                    chunk = message_ids[start : start + DELETE_MAX]
                    try:
                        await self._bot.delete_messages(self._owner, chunk)
                        deleted.update(chunk)
                    except TelegramBadRequest:
                        for message_id in chunk:
                            try:
                                await self._bot.delete_message(self._owner, message_id)
                                deleted.add(message_id)
                            except TelegramBadRequest:
                                refused.add(message_id)
        except (TelegramAPIError, TimeoutError) as exc:
            logger.warning(
                "messages not deleted: %s", type(exc).__name__, extra={"action": "clean_chat"}
            )
        if deleted or refused:
            async with self._uow(user_id) as uow:
                await uow.chat.forget(deleted | refused)
                await uow.commit()
        return deleted

    async def _release(self, user_id: int, message_id: int, turn: Turn | None) -> None:
        async with self._uow(user_id) as uow:
            await release_message(uow, message_id, but_turn="" if turn is None else turn.id)
            await uow.commit()

    async def _user_id(self) -> int | None:
        async with self._session_factory() as session:
            return await find_user_id(session, self._owner)

    def _uow(self, user_id: int) -> UnitOfWork:
        return UnitOfWork(self._session_factory, user_id)


class TurnMiddleware(BaseMiddleware):
    """Makes a turn of every update; goes after the middlewares that find the owner.

    Not of one from a group: the numbers of its messages mean others in the owner's chat.
    """

    def __init__(self, chat: CleanChat, owner_telegram_id: int) -> None:
        self._chat = chat
        self._owner = owner_telegram_id

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        assert isinstance(event, Update)
        place = data.get("event_chat")
        if place is not None and place.id != self._owner:
            return await handler(event, data)
        turn = await self._chat.begin(data["user"].id, event)
        token = _turn.set(turn)
        handled = False
        try:
            result = await handler(event, data)
            handled = True
            return result
        finally:
            _turn.reset(token)
            await self._chat.end(turn, handled=handled)


def install(
    bot: Bot,
    dispatcher: Dispatcher,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    owner_telegram_id: int,
) -> None:
    chat = CleanChat(bot, session_factory, owner_telegram_id)
    bot.session.middleware(chat)
    dispatcher.update.outer_middleware(TurnMiddleware(chat, owner_telegram_id))

    async def on_hide(callback: CallbackQuery, **data: Any) -> None:
        if await chat.hide(callback, data["user"].id):
            await answer_button(callback)
        else:
            await answer_button(callback, texts.HIDE_FAILED, show_alert=True)

    dispatcher.callback_query.register(on_hide, F.data == HIDE)


def _with_close(markup: Any) -> InlineKeyboardMarkup:
    """The keyboard with «Убрать» as its last row."""
    rows = markup.inline_keyboard if isinstance(markup, InlineKeyboardMarkup) else []
    button = InlineKeyboardButton(text=texts.BUTTON_HIDE, callback_data=HIDE)
    return InlineKeyboardMarkup(inline_keyboard=[*rows, [button]])
