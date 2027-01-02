"""Text messages: the AI model proposes tool calls, the services run them.

The context is read in one Unit of Work, the model is asked with no transaction
open, and the calls run in a second Unit of Work that is committed once. Every
successful call gets its own answer (a task card, a list of found tasks, a confirm
prompt or a choice between tasks named in words), but several cards are one list;
a created task naming unknown projects gets an offer per name; failed calls are listed in
one message, and the question about a missing due date, if any, comes last.
A message the model answered closes the due date question it was asked with
and is remembered with the results of its calls for the next message.

A reply that claims an action («Готово!») without a tool call is never shown: the model
is asked once more, then the owner is told that nothing was saved. It is also asked once
more when the message names a time or a reminder but no tool was called. An order
(«отметь», «удали») answered without a call or a question goes to the other provider too:
small talk in reply to it is not shown, an honest refusal of either model is.

A broken answer (`app.ai.broken`: an error text, a recipient without a name or without the
@username of the message) is asked for once more, from the other provider first. If it is
broken again, the sound calls run and the owner is told what was not saved.

A prayer said to be read or asked about is answered by the services only: a reply without a
call, with minutes the model made up or praise for a mark nobody made, is not shown.

A forwarded text goes to the model as data with `create_task` as the only tool,
and the services refuse any other call it proposes. The person a message is
forwarded from is added to the recipients before the model is asked, and the owner
is told after the answers.

A drafted message is shown with a link button: the owner sends it, the bot writes to
nobody else. The words of a «дословно» draft are taken from the owner's message.

A voice message is transcribed first; a failed transcript is answered with its
error. Otherwise the owner sees what was heard and the transcript takes the
text's path, forwarded or not, and the services mark created tasks as voice.
Nothing the bot says before that path may stop it: the update does not come again.
"""

import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import replace
from functools import partial
from html import escape
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from aiogram import Bot, F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import (
    InlineKeyboardMarkup,
    Message,
    MessageOriginChannel,
    MessageOriginChat,
    MessageOriginHiddenUser,
    MessageOriginUser,
)
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.broken import broken_calls, is_error_text
from app.ai.client import UNAVAILABLE_MESSAGE, AIClient, AIReply
from app.ai.prayers import leaves_prayer
from app.ai.prompts import (
    build_messages,
    claims_action,
    explains_refusal,
    ignores_command,
    is_small_talk,
    names_time,
    retry_messages,
)
from app.ai.stt import Download, Transcript
from app.bot import texts
from app.bot.clean_chat import keep_request, passing, waiting
from app.bot.keyboards import (
    cancel_send_keyboard,
    confirm_keyboard,
    done_tasks_keyboard,
    draft_keyboard,
    jamaat_prayer_keyboard,
    prayer_said_keyboard,
    prayers_off_keyboard,
    recipient_pick_keyboard,
    settings_keyboard,
    task_card_keyboard,
    task_list_keyboard,
    task_pick_keyboard,
    unknown_project_keyboard,
)
from app.bot.render import (
    format_due,
    prayer_key,
    render_delayed_whom,
    render_done_tasks,
    render_draft,
    render_jamaat_card,
    render_prayer_marked,
    render_prayer_wait,
    render_scheduled,
    render_settings,
    render_task_card,
    render_task_list,
    split_text,
)
from app.bot.schedule import Reschedule, apply_schedule
from app.config import PRAYER_MARK_DAYS, PROJECT_NAME_MAX, TITLE_SHOWN_MAX
from app.db.models import User
from app.services.assistant import (
    CallOutcome,
    Forwarded,
    execute_calls,
    task_brief,
    task_view,
)
from app.services.context import build_ai_context
from app.services.dialog.service import remember_turn
from app.services.due_question import ask_due_question, close_due_question
from app.services.errors import (
    BadUsername,
    DraftTooLong,
    ForwardedOnly,
    JamaatOutOfBounds,
    JumaNotFriday,
    NightEveningTime,
    NoMatch,
    NoPrayerTimes,
    NotFound,
    NotSupported,
    NotVerbatim,
    PrayerNotStarted,
    PrayersDisabled,
    ProjectArchived,
    ProjectExists,
    RecipientExists,
    ServiceError,
    TaskClosed,
    TooOldToMark,
    UnknownProject,
    UnknownRecipient,
)
from app.services.messages.service import add_forwarded_sender
from app.services.prayer.marks import MarkResult
from app.services.prayer.preferences import JamaatSaved
from app.services.prayer.wait import PrayerWait
from app.services.projects.service import can_create, offer_project
from app.services.results import (
    Ambiguous,
    Draft,
    ForwardedSender,
    PendingAction,
    RecipientChoice,
    Result,
    Scheduled,
    SenderStatus,
    TaskList,
)
from app.services.settings.service import settings_view
from app.services.tasks.repository import OPEN_STATUSES
from app.services.tools import UnknownTool, tool_definitions
from app.services.uow import UnitOfWork

# Tools whose result is one task worth showing as a card.
CARD_TOOLS = frozenset({"create_task", "update_task", "complete_task"})

# Telegram's limit for a message text.
TELEGRAM_TEXT_MAX = 4096

# Tasks in one message about several: titles of any length fit it.
LISTED_MAX = 15

# Longest reference to the origin of a forwarded text.
SOURCE_REF_MAX = 300

# Telegram's own account: login codes and service notices come from it.
TELEGRAM_SERVICE_ID = 777000

logger = logging.getLogger(__name__)

Answer = tuple[str, InlineKeyboardMarkup | None]


class Transcriber(Protocol):
    """The speech to text client as the handler uses it."""

    async def transcribe(self, duration: int, download: Download) -> Transcript: ...


def create_router() -> Router:
    """A fresh router per call: aiogram lets a router join only one parent."""
    router = Router(name="messages")
    # Forwarded first: a forwarded text starting with "/" is still data, not a command.
    router.message.register(on_forwarded, F.text, F.forward_origin)
    router.message.register(on_voice, F.voice)
    router.message.register(on_text, F.text, ~F.text.startswith("/"))
    return router


async def on_text(
    message: Message,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
    ai: AIClient,
    reschedule: Reschedule | None = None,
) -> None:
    text = message.text or ""
    await _handle(message, user, session_factory, ai, None, text, reschedule=reschedule)


async def on_forwarded(
    message: Message,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
    ai: AIClient,
) -> None:
    forwarded = Forwarded(source_ref=_source_ref(message))
    notice = await _remember_sender(message, user, session_factory)
    await _handle(message, user, session_factory, ai, forwarded, message.text or "")
    if notice:
        await message.answer(notice, parse_mode=None)


async def on_voice(
    message: Message,
    bot: Bot,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
    ai: AIClient,
    stt: Transcriber,
    reschedule: Reschedule | None = None,
) -> None:
    voice = message.voice
    assert voice is not None  # the F.voice filter

    async def download(path: Path) -> None:
        await bot.download(voice, destination=path)

    notice = await _remember_sender(message, user, session_factory)
    transcript = await stt.transcribe(voice.duration, download)
    if transcript.ok and transcript.text:
        heard = transcript.text
        await _show_heard(message, heard)
        forwarded = Forwarded(source_ref=_source_ref(message)) if message.forward_origin else None
        await _handle(
            message,
            user,
            session_factory,
            ai,
            forwarded,
            heard,
            transcript=heard,
            reschedule=reschedule,
        )
    else:
        keep_request()
        await message.answer(transcript.error or texts.NOTHING_TO_DO, parse_mode=None)
    if notice:
        await message.answer(notice, parse_mode=None)


async def _show_heard(message: Message, heard: str) -> None:
    """Show the transcript; a refusal is only logged, so that the task is still made."""
    try:
        with passing():
            for part in split_text(texts.VOICE_HEARD.format(text=heard), TELEGRAM_TEXT_MAX):
                await message.answer(part, parse_mode=None)
    except TelegramAPIError as exc:
        logger.warning(
            "transcript not shown: %s", type(exc).__name__, extra={"action": "voice_heard"}
        )


async def _remember_sender(
    message: Message, user: User, session_factory: async_sessionmaker[AsyncSession]
) -> str | None:
    """Add the person the message was forwarded from to the recipients; what to tell.

    Its own transaction, and a failure here does not stop the task being made.
    """
    sender = _sender(message)
    if sender is None:
        return None
    name, username = sender
    try:
        async with UnitOfWork(session_factory, user.id) as uow:
            found = await add_forwarded_sender(uow, name=name, username=username)
            await uow.commit()
    except (SQLAlchemyError, OSError) as exc:
        # Only the type: the text of a database error holds the name.
        logger.error(
            "recipient not saved: %s",
            type(exc).__name__,
            extra={"user_id": user.id, "action": "recipient_failed"},
        )
        return None
    return _sender_notice(found)


def _sender(message: Message) -> tuple[str, str | None] | None:
    """Name and username of the person a message was forwarded from.

    None for the owner, a bot, Telegram itself, a group or a channel. A hidden account
    has only a name.
    """
    origin, owner = message.forward_origin, message.from_user
    assert owner is not None  # the owner middleware lets only the owner through
    if isinstance(origin, MessageOriginUser):
        sender = origin.sender_user
        if sender.is_bot or sender.id in (owner.id, TELEGRAM_SERVICE_ID):
            return None
        return sender.full_name, sender.username
    if isinstance(origin, MessageOriginHiddenUser) and origin.sender_user_name != owner.full_name:
        return origin.sender_user_name, None
    return None


def _sender_notice(sender: ForwardedSender | None) -> str | None:
    if sender is None or sender.status == SenderStatus.KNOWN:
        return None
    if sender.status == SenderStatus.ADDED:
        who = (
            f"{sender.name} (@{sender.username})"
            if sender.username
            else texts.RECIPIENT_NO_USERNAME.format(name=sender.name)
        )
        return texts.RECIPIENT_ADDED.format(who=who)
    known = (
        texts.RECIPIENT_KNOWN_AS.format(username=sender.known_username)
        if sender.known_username
        else texts.RECIPIENT_WITHOUT_USERNAME
    )
    return texts.RECIPIENT_NAME_TAKEN.format(
        name=sender.name, known=known, username=sender.username
    )


async def _handle(
    message: Message,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
    ai: AIClient,
    forwarded: Forwarded | None,
    text: str,
    *,
    transcript: str | None = None,
    reschedule: Reschedule | None = None,
) -> None:
    async with UnitOfWork(session_factory, user.id) as uow:
        context = await build_ai_context(uow)
    tools = tool_definitions()
    if forwarded is not None:
        tools = [tool for tool in tools if tool["function"]["name"] == "create_task"]
    prompt = build_messages(context, text, forwarded=forwarded is not None)
    reply = await ai.complete(prompt, tools)
    if not reply.ok:
        keep_request()
        await message.answer(reply.error or UNAVAILABLE_MESSAGE)
        return
    if _is_broken(reply, text):
        logger.warning(
            "broken answer of %s", reply.provider, extra={"user_id": user.id, "action": "ai_broken"}
        )
        again = await ai.complete(prompt, tools, avoid=reply.provider)
        reply = again if again.ok else reply
    elif (
        not reply.tool_calls
        and forwarded is None  # an order in a forwarded text is not the owner's
        and ignores_command(text, reply.text or "")
    ):
        reply = await _insist(ai, prompt, tools, text, reply, user)
    elif not reply.tool_calls and (
        claims_action(reply.text or "")
        or names_time(text)
        or (forwarded is None and leaves_prayer(text, reply.text or ""))
    ):
        again = await ai.complete(retry_messages(prompt, reply.text or ""), tools)
        reply = again if again.ok else reply
    reply, recipient_lost = _sound(reply, text)
    awaiting = context.awaiting_due
    if not reply.tool_calls:
        answer = _shorten((reply.text or "").strip() or texts.NOTHING_TO_DO, TELEGRAM_TEXT_MAX)
        if forwarded is None and leaves_prayer(text, answer):
            answer = texts.PRAYER_NOT_UNDERSTOOD
        async with UnitOfWork(session_factory, user.id) as uow:
            if awaiting is not None:
                await close_due_question(uow, awaiting.task_id)
            await remember_turn(uow, text, reply=answer, forwarded=forwarded is not None)
            await uow.commit()
        if answer in (texts.NOTHING_SAVED, texts.NOTHING_TO_DO, texts.PRAYER_NOT_UNDERSTOOD):
            keep_request()
        # The model's text is shown as it is: no HTML parsing, no buttons.
        await message.answer(answer, parse_mode=None)
        return

    async with UnitOfWork(session_factory, user.id) as uow:
        outcomes = await execute_calls(
            uow, reply.tool_calls, forwarded=forwarded, transcript=transcript, said=text
        )
        answers = await _all_answers(uow, [o for o in outcomes if o.error is None])
        if awaiting is not None:
            await close_due_question(uow, awaiting.task_id)
        asked = await ask_due_question(uow, outcomes)
        await remember_turn(
            uow, text, outcomes=outcomes, reply=reply.text, forwarded=forwarded is not None
        )
        await uow.commit()

    # Only now: the schedule follows what is stored.
    changed = any(o.tool == "update_settings" and o.error is None for o in outcomes)
    applied = not changed or await apply_schedule(reschedule)

    for result, parts in answers:
        await send_answers(partial(_send_answer, message), result, parts)
    failed = [outcome for outcome in outcomes if outcome.error is not None]
    if failed or recipient_lost:
        keep_request()
    if any(isinstance(outcome.error, PrayersDisabled) for outcome in failed):
        failed = [o for o in failed if not isinstance(o.error, PrayersDisabled)]
        await message.answer(
            texts.PRAYER_OFF_OFFER, reply_markup=prayers_off_keyboard(), parse_mode=None
        )
    if failed:
        await message.answer(_failures(failed))
    if recipient_lost:
        await message.answer(texts.RECIPIENT_NOT_UNDERSTOOD, parse_mode=None)
    if not applied:
        await message.answer(texts.SCHEDULE_FAILED)
    if asked is not None:
        await message.answer(
            texts.ASK_DUE.format(title=escape(_shorten(asked.title, TITLE_SHOWN_MAX))),
            parse_mode=ParseMode.HTML,
        )


async def _insist(
    ai: AIClient,
    prompt: list[dict[str, str]],
    tools: list[dict[str, Any]],
    said: str,
    reply: AIReply,
    user: User,
) -> AIReply:
    """Ask again for an order that `reply` ignored; the reply to act on or to show."""
    replies = [reply]
    if names_time(said):
        # A note is often enough here (ADR-024); the other provider is asked if it is not.
        reply = await ai.complete(retry_messages(prompt, reply.text or ""), tools)
        replies.append(reply)
    if reply.ok and not reply.tool_calls and ignores_command(said, reply.text or ""):
        logger.warning(
            "command ignored by %s",
            reply.provider,
            extra={"user_id": user.id, "action": "ai_ignored"},
        )
        # Without the replies: small talk repeated to a model invites more.
        reply = await ai.complete(prompt, tools, avoid=reply.provider)
        replies.append(reply)
    text = reply.text or ""
    if reply.ok and (reply.tool_calls or not (is_small_talk(text) or claims_action(text))):
        return reply
    # The last model did not help: an honest «Такой задачи нет» of an earlier one is the answer.
    for earlier in reversed(replies[:-1]):
        if earlier.ok and explains_refusal(earlier.text or ""):
            return earlier
    return AIReply(ok=True, text=texts.NOTHING_SAVED)


def _is_broken(reply: AIReply, said: str) -> bool:
    if reply.tool_calls:
        return bool(broken_calls(reply.tool_calls, said))
    return is_error_text(reply.text)


def _sound(reply: AIReply, said: str) -> tuple[AIReply, bool]:
    """The part of the final reply to act on, and whether a recipient was left out of it."""
    broken = broken_calls(reply.tool_calls, said)
    calls = [call for call in reply.tool_calls if call not in broken]
    error = is_error_text(reply.text)
    if not calls and (broken or error or claims_action(reply.text or "")):
        return AIReply(ok=True, text=texts.NOTHING_SAVED), False
    return replace(reply, text=None if error else reply.text, tool_calls=calls), bool(broken)


async def _send_answer(message: Message, text: str, markup: InlineKeyboardMarkup | None) -> None:
    """Send one answer; the text of a draft survives a link Telegram does not take."""
    try:
        await message.answer(text, reply_markup=markup, parse_mode=ParseMode.HTML)
    except TelegramBadRequest:
        if not has_link(markup):
            raise
        logger.warning("link button refused", extra={"action": "draft_link"})
        await message.answer(text, parse_mode=ParseMode.HTML)
        await message.answer(texts.DRAFT_BUTTON_REFUSED, parse_mode=None)


async def send_answers(
    send: Callable[[str, InlineKeyboardMarkup | None], Awaitable[None]],
    result: object,
    answers: list[Answer],
) -> None:
    """Send the answers of one call. A draft and a delayed message stay in the chat.

    A draft is only there, and so are the buttons that choose its recipient and the one that
    cancels a delayed message.
    """
    draft = f"draft:{uuid4().hex}"
    for number, (text, markup) in enumerate(answers, start=1):
        kept: AbstractContextManager[None] = nullcontext()
        if isinstance(result, Draft):
            kept = waiting(draft, close=number == len(answers))
        elif isinstance(result, Scheduled | RecipientChoice) and result.event_id is not None:
            kept = waiting(f"plan:{result.event_id}")
        elif isinstance(result, RecipientChoice):
            kept = waiting(f"whom:{result.pending_id}")
        with kept:
            await send(text, markup)


async def _all_answers(
    uow: UnitOfWork, outcomes: list[CallOutcome]
) -> list[tuple[object, list[Answer]]]:
    """(result, its answers) per call; the cards of several tasks are one list."""
    cards = [outcome for outcome in outcomes if _is_card(outcome)]
    answers: list[tuple[object, list[Answer]]] = []
    for outcome in outcomes:
        found = await outcome_answers(uow, outcome)
        if len(cards) > 1 and _is_card(outcome):
            found = found[1:]  # without the card
            if outcome is cards[0]:
                answers.append((None, await _task_list(uow, cards)))
        answers.append((outcome.result, found))
    return answers


def _is_card(outcome: CallOutcome) -> bool:
    result = outcome.result
    return outcome.tool in CARD_TOOLS and isinstance(result, Result) and bool(result.entity_ids)


async def _task_list(uow: UnitOfWork, cards: list[CallOutcome]) -> list[Answer]:
    items = []
    undo: list[tuple[int, int | None]] = []
    timezone = ""
    for outcome in cards:
        result = outcome.result
        assert isinstance(result, Result)  # see `_is_card`
        view = await task_view(uow, result.entity_ids[0])
        timezone = view.timezone
        items.append((task_brief(uow, view.task), await _card_notes(uow, result, timezone)))
        undo.append((view.task.id, result.action_log_id))
    return [
        (
            render_done_tasks(
                items[start : start + LISTED_MAX], timezone, total=len(items), first=start + 1
            ),
            done_tasks_keyboard(undo[start : start + LISTED_MAX], first=start + 1),
        )
        for start in range(0, len(items), LISTED_MAX)
    ]


async def _card_notes(uow: UnitOfWork, result: Result, timezone: str) -> list[str]:
    """The reminders just set and the next task of a recurring one."""
    notes = []
    if result.remind_at is not None:
        moments = [format_due(at, has_time=True, timezone=timezone) for at in result.remind_at]
        when = "; ".join(moments)
        notes.append(texts.REMIND_AT.format(when=when) if moments else texts.REMINDERS_OFF)
    if result.next_task_id is not None:
        following = (await task_view(uow, result.next_task_id)).task
        assert following.due_at is not None  # a next task always has a date
        due = format_due(following.due_at, has_time=following.due_has_time, timezone=timezone)
        notes.append(texts.NEXT_TASK.format(due=due))
    return notes


def has_link(markup: InlineKeyboardMarkup | None) -> bool:
    return markup is not None and any(
        button.url for row in markup.inline_keyboard for button in row
    )


async def outcome_answers(uow: UnitOfWork, outcome: CallOutcome) -> list[Answer]:
    """The call's answer, then an offer per unknown project of a created task."""
    result = outcome.result
    if isinstance(result, PendingAction):
        return [(escape(result.summary), confirm_keyboard(result.id))]
    if isinstance(result, TaskList):
        return [(render_task_list(result), task_list_keyboard(result.tasks))]
    if isinstance(result, Draft):
        parts = render_draft(result, TELEGRAM_TEXT_MAX)
        keyboard = draft_keyboard(result)
        return [(part, None) for part in parts[:-1]] + [(parts[-1], keyboard)]
    if isinstance(result, Scheduled):
        parts = render_scheduled(result, TELEGRAM_TEXT_MAX)
        keyboard = cancel_send_keyboard(result.event_id)
        return [(part, None) for part in parts[:-1]] + [(parts[-1], keyboard)]
    if isinstance(result, RecipientChoice):
        keyboard = recipient_pick_keyboard(
            result.pending_id, result.candidates, event_id=result.event_id
        )
        if result.run_at is not None:
            name = _shorten(result.query, PROJECT_NAME_MAX)
            parts = render_delayed_whom(result, name, TELEGRAM_TEXT_MAX)
            return [(part, None) for part in parts[:-1]] + [(parts[-1], keyboard)]
        query = escape(_shorten(result.query, PROJECT_NAME_MAX))
        question = texts.DRAFT_WHOM.format(query=query)
        if result.has_more:
            question += f"\n{texts.DRAFT_WHOM_MORE}"
        return [(question, keyboard)]
    if isinstance(result, Ambiguous):
        question = texts.SIMILAR_TASK if result.similar else texts.AMBIGUOUS_TASK
        text = question.format(query=escape(_shorten(result.query, PROJECT_NAME_MAX)))
        return [(text, task_pick_keyboard(result.pending_id, result.candidates))]
    if isinstance(result, MarkResult):
        assert result.status is not None  # just marked
        name = texts.PRAYER_NAMES[prayer_key(result)]
        keyboard = prayer_said_keyboard(result.day.on, result.prayer, name, result.status)
        return [(render_prayer_marked(result), keyboard)]
    if isinstance(result, JamaatSaved):
        lines = [texts.PRAYER_JAMAAT_SAVED, "", render_jamaat_card(result.view, result.key)]
        if not result.view.enabled:
            lines.append(texts.PRAYER_SAID_OFF)
        return [("\n".join(lines), jamaat_prayer_keyboard(result.view, result.key))]
    if isinstance(result, PrayerWait):
        return [(render_prayer_wait(result), None)]
    assert isinstance(result, Result)
    if outcome.tool == "update_settings":
        current = await settings_view(uow)
        saved = f"{texts.SETTINGS_SAVED}\n\n{render_settings(current)}"
        return [(saved, settings_keyboard(current))]
    if outcome.tool not in CARD_TOOLS or not result.entity_ids:
        return [(escape(result.message), None)]
    task_id = result.entity_ids[0]
    view = await task_view(uow, task_id)
    card = render_task_card(
        view.task, category=view.category, projects=view.projects, timezone=view.timezone
    )
    card = "\n".join([card, *await _card_notes(uow, result, view.timezone)])
    answers: list[Answer] = [
        (
            card,
            task_card_keyboard(
                task_id=task_id,
                action_log_id=result.action_log_id,
                can_complete=view.task.status in OPEN_STATUSES,
                can_delete=True,
            ),
        )
    ]
    for name in outcome.unknown_projects:
        offer = await offer_project(uow, task_id, name)
        text = texts.UNKNOWN_PROJECT.format(name=escape(_shorten(name, PROJECT_NAME_MAX)))
        keyboard = unknown_project_keyboard(offer.id, name, can_create=can_create(name))
        answers.append((text, keyboard))
    return answers


def _source_ref(message: Message) -> str | None:
    """Who or which chat the forwarded text came from, with a link when there is one."""
    origin = message.forward_origin
    ref: str | None = None
    if isinstance(origin, MessageOriginUser):
        sender = origin.sender_user
        ref = sender.full_name + (f" (@{sender.username})" if sender.username else "")
    elif isinstance(origin, MessageOriginHiddenUser):
        ref = origin.sender_user_name
    elif isinstance(origin, MessageOriginChat):
        ref = origin.sender_chat.title or origin.sender_chat.full_name
    elif isinstance(origin, MessageOriginChannel):
        ref = origin.chat.title or origin.chat.full_name
        if origin.chat.username:
            ref += f" — https://t.me/{origin.chat.username}/{origin.message_id}"
    return _shorten(" ".join(ref.split()), SOURCE_REF_MAX) if ref else None


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _failures(outcomes: list[CallOutcome]) -> str:
    lines = [texts.CALLS_FAILED]
    for outcome in outcomes:
        label = texts.TOOL_LABELS.get(outcome.tool, texts.TOOL_UNKNOWN_LABEL)
        lines.append(f"— {label}: {_reason(outcome.error)}")
    return "\n".join(lines)


def _reason(error: ServiceError | None) -> str:
    # UnknownTool is an InvalidInput, so it is checked first.
    if isinstance(error, UnknownTool):
        return texts.REASON_UNKNOWN_TOOL
    if isinstance(error, NotSupported):
        return texts.REASON_NOT_SUPPORTED
    if isinstance(error, ForwardedOnly):
        return texts.REASON_FORWARDED_ONLY
    # The recipient errors are InvalidInput, so they are checked first.
    if isinstance(error, BadUsername):
        return texts.REASON_BAD_USERNAME
    if isinstance(error, RecipientExists):
        return texts.REASON_RECIPIENT_EXISTS
    if isinstance(error, UnknownRecipient):
        return texts.REASON_UNKNOWN_RECIPIENT
    if isinstance(error, DraftTooLong):
        return texts.REASON_DRAFT_TOO_LONG
    if isinstance(error, NotVerbatim):
        return texts.REASON_NOT_VERBATIM
    # NoMatch is a NotFound, so it is checked first.
    if isinstance(error, NoMatch):
        return texts.REASON_NO_MATCH
    if isinstance(error, NotFound):
        return texts.REASON_NOT_FOUND
    # The project errors are InvalidInput, so they are checked first.
    if isinstance(error, ProjectExists):
        return texts.REASON_PROJECT_EXISTS
    if isinstance(error, ProjectArchived):
        return texts.REASON_PROJECT_ARCHIVED
    if isinstance(error, UnknownProject):
        return texts.REASON_UNKNOWN_PROJECT
    if isinstance(error, TaskClosed):
        return texts.REASON_TASK_CLOSED
    if isinstance(error, NightEveningTime):
        return texts.NIGHT_EVENING
    if isinstance(error, PrayerNotStarted):
        return texts.REASON_PRAYER_NOT_STARTED
    if isinstance(error, JumaNotFriday):
        return texts.REASON_JUMA_NOT_FRIDAY
    if isinstance(error, TooOldToMark):
        return texts.REASON_PRAYER_TOO_OLD.format(days=PRAYER_MARK_DAYS)
    if isinstance(error, JamaatOutOfBounds):
        return texts.REASON_JAMAAT_BOUNDS
    if isinstance(error, NoPrayerTimes):
        return texts.REASON_NO_PRAYER_TIMES
    if error is not None:
        return texts.REASON_INVALID
    return texts.REASON_OTHER
