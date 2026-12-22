"""Text messages: the AI model proposes tool calls, the services run them.

The context is read in one Unit of Work, the model is asked with no transaction
open, and the calls run in a second Unit of Work that is committed once. Every
successful call gets its own answer (a task card, a confirm prompt or a choice
between tasks named in words), a created task naming unknown projects gets an
offer per name; failed calls are listed in
one message, and the question about a missing due date, if any, comes last.
A message the model answered closes the due date question it was asked with
and is remembered with the results of its calls for the next message.
"""

from html import escape

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.types import InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import UNAVAILABLE_MESSAGE, AIClient
from app.ai.prompts import build_messages
from app.bot import texts
from app.bot.keyboards import (
    confirm_keyboard,
    task_card_keyboard,
    task_pick_keyboard,
    unknown_project_keyboard,
)
from app.bot.render import render_task_card
from app.config import PROJECT_NAME_MAX
from app.db.models import User
from app.services.assistant import CallOutcome, execute_calls, task_view
from app.services.context import build_ai_context
from app.services.dialog.service import remember_turn
from app.services.due_question import ask_due_question, close_due_question
from app.services.errors import NoMatch, NotFound, NotSupported, ServiceError
from app.services.projects.service import can_create, offer_project
from app.services.results import Ambiguous, PendingAction, Result
from app.services.tools import UnknownTool, tool_definitions
from app.services.uow import UnitOfWork

# Tools whose result is one task worth showing as a card.
CARD_TOOLS = frozenset({"create_task", "update_task", "complete_task"})

Answer = tuple[str, InlineKeyboardMarkup | None]


def create_router() -> Router:
    """A fresh router per call: aiogram lets a router join only one parent."""
    router = Router(name="messages")
    router.message.register(on_text, F.text, ~F.text.startswith("/"))
    return router


async def on_text(
    message: Message,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
    ai: AIClient,
) -> None:
    async with UnitOfWork(session_factory, user.id) as uow:
        context = await build_ai_context(uow)
    reply = await ai.complete(build_messages(context, message.text or ""), tool_definitions())
    if not reply.ok:
        await message.answer(reply.error or UNAVAILABLE_MESSAGE)
        return
    awaiting = context.awaiting_due
    text = message.text or ""
    if not reply.tool_calls:
        answer = reply.text or texts.NOTHING_TO_DO
        async with UnitOfWork(session_factory, user.id) as uow:
            if awaiting is not None:
                await close_due_question(uow, awaiting.task_id)
            await remember_turn(uow, text, reply=answer)
            await uow.commit()
        await message.answer(answer)
        return

    async with UnitOfWork(session_factory, user.id) as uow:
        outcomes = await execute_calls(uow, reply.tool_calls)
        answers = []
        for outcome in outcomes:
            if outcome.error is None:
                answers.extend(await outcome_answers(uow, outcome))
        if awaiting is not None:
            await close_due_question(uow, awaiting.task_id)
        asked = await ask_due_question(uow, outcomes)
        await remember_turn(uow, text, outcomes=outcomes, reply=reply.text)
        await uow.commit()

    for text, markup in answers:
        await message.answer(text, reply_markup=markup, parse_mode=ParseMode.HTML)
    failed = [outcome for outcome in outcomes if outcome.error is not None]
    if failed:
        await message.answer(_failures(failed))
    if asked is not None:
        await message.answer(
            texts.ASK_DUE.format(title=escape(asked.title)), parse_mode=ParseMode.HTML
        )


async def outcome_answers(uow: UnitOfWork, outcome: CallOutcome) -> list[Answer]:
    """The call's answer, then an offer per unknown project of a created task."""
    result = outcome.result
    if isinstance(result, PendingAction):
        return [(escape(result.summary), confirm_keyboard(result.id))]
    if isinstance(result, Ambiguous):
        text = texts.AMBIGUOUS_TASK.format(query=escape(_shorten(result.query, PROJECT_NAME_MAX)))
        return [(text, task_pick_keyboard(result.pending_id, result.candidates))]
    assert isinstance(result, Result)
    if outcome.tool not in CARD_TOOLS or not result.entity_ids:
        return [(escape(result.message), None)]
    task_id = result.entity_ids[0]
    view = await task_view(uow, task_id)
    card = render_task_card(
        view.task, category=view.category, projects=view.projects, timezone=view.timezone
    )
    answers: list[Answer] = [
        (card, task_card_keyboard(task_id=task_id, action_log_id=result.action_log_id))
    ]
    for name in outcome.unknown_projects:
        offer = await offer_project(uow, task_id, name)
        text = texts.UNKNOWN_PROJECT.format(name=escape(_shorten(name, PROJECT_NAME_MAX)))
        keyboard = unknown_project_keyboard(offer.id, name, can_create=can_create(name))
        answers.append((text, keyboard))
    return answers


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
    # NoMatch is a NotFound, so it is checked first.
    if isinstance(error, NoMatch):
        return texts.REASON_NO_MATCH
    if isinstance(error, NotFound):
        return texts.REASON_NOT_FOUND
    if error is not None:
        return texts.REASON_INVALID
    return texts.REASON_OTHER
