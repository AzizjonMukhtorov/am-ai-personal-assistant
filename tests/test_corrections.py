"""The owner changes their mind («в 10… нет, в 12»), and the bot never claims what it did not do.

The last value wins: that is the model's job, so the prompt says it and the phrases of
`tests/fixtures/corrections.yaml` check it on the real model (`pytest -m live`). A reply
like «Готово!» without a single tool call is not shown: the model is asked once more,
then the owner is told that nothing was saved.
"""

import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import AIClient, AIReply
from app.ai.prompts import SYSTEM_PROMPT, build_messages
from app.bot import texts
from app.db.models import DialogMessage
from app.services.context import AIContext, AwaitingDue, HistoryMessage
from app.services.tools import tool_definitions
from tests.phrases import PhraseCase, context_for, load_cases, match_case, render_report
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    FakeAI,
    Harness,
    all_tasks,
    calls_reply,
    create,
    migrated,
    session_factory,
)

Factory = async_sessionmaker[AsyncSession]
CORRECTIONS = Path(__file__).resolve().parent / "fixtures" / "corrections.yaml"


class ScriptedAI(FakeAI):
    """Gives the prepared replies one by one."""

    def __init__(self, *replies: AIReply) -> None:
        super().__init__(replies[0])
        self.replies = list(replies)

    async def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> AIReply:
        self.requests.append((messages, tools))
        return self.replies.pop(0)


def said(text: str) -> AIReply:
    return AIReply(ok=True, provider="groq", text=text)


async def dialog(factory: Factory) -> list[str]:
    async with factory() as session:
        rows = await session.scalars(select(DialogMessage).order_by(DialogMessage.id))
        return [row.content for row in rows]


# --- a claim without a call -------------------------------------------------------------------

CLAIMS = [
    "Готово! Сделал так: задача до 10:00 сегодня.",
    "Перенёс задачу на 12:00.",
    "Задача создана.",
    "Хорошо, напомню в 12:00.",
]


@pytest.mark.parametrize("claim", CLAIMS)
async def test_claim_without_a_call_is_asked_again(
    session_factory: Factory,  # noqa: F811
    claim: str,
) -> None:
    ai = ScriptedAI(said(claim), calls_reply(create("Проверить домашнее задание")))
    harness = Harness(session_factory, ai)

    await harness.say("проверить домашнее задание")

    assert [task.title for task in await all_tasks(session_factory)] == [
        "Проверить домашнее задание"
    ]
    assert len(ai.requests) == 2
    first, second = (messages for messages, _ in ai.requests)
    assert second[: len(first)] == first and len(second) > len(first)
    assert all(claim not in message.text for message in harness.sent())
    assert claim not in await dialog(session_factory)


@pytest.mark.parametrize(
    "again", [said("Готово, записал!"), AIReply(ok=False, error="модель недоступна")]
)
async def test_second_claim_is_replaced_with_the_truth(
    session_factory: Factory,  # noqa: F811
    again: AIReply,
) -> None:
    ai = ScriptedAI(said("Готово!"), again)
    harness = Harness(session_factory, ai)

    await harness.say("нужно до 10, нет, до 12")

    assert [message.text for message in harness.sent()] == [texts.NOTHING_SAVED]
    assert await all_tasks(session_factory) == []
    assert await dialog(session_factory) == ["нужно до 10, нет, до 12", texts.NOTHING_SAVED]


async def test_honest_second_answer_is_shown(session_factory: Factory) -> None:  # noqa: F811
    ai = ScriptedAI(said("Готово!"), said("Какую задачу перенести?"))
    harness = Harness(session_factory, ai)

    await harness.say("лучше в 12")

    assert [message.text for message in harness.sent()] == ["Какую задачу перенести?"]


@pytest.mark.parametrize(
    "answer",
    [
        "Привет! Помогаю вести задачи: напишите, что нужно сделать.",
        "Пожалуйста! Если появится дело — напишите.",
        "Я пока ничего не создал. Уточните, пожалуйста, задачу.",
        "Чтобы закрыть задачу, напишите: «купил хлеб, готово».",
    ],
)
async def test_plain_answer_is_not_asked_again(
    session_factory: Factory,  # noqa: F811
    answer: str,
) -> None:
    ai = ScriptedAI(said(answer))
    harness = Harness(session_factory, ai)

    await harness.say("привет")

    assert len(ai.requests) == 1
    assert [message.text for message in harness.sent()] == [answer]


# --- the prompt and the phrases ---------------------------------------------------------------


def test_prompt_tells_that_the_last_value_wins() -> None:
    assert "передумал" in SYSTEM_PROMPT
    assert "напомни" in SYSTEM_PROMPT.casefold()


def correction_context(case: PhraseCase) -> AIContext:
    """The case's context; two cases follow the creation of task #4."""
    context = context_for(case, CORRECTIONS)
    title = "Проверить домашнее задание"
    if case.id == "next_message_corrects":
        history = (
            HistoryMessage(role="user", content="добавь напоминание в 10 проверить домашку"),
            HistoryMessage(
                role="tool", content=f"create_task: Задача создана; задачи: #4 «{title}»"
            ),
        )
        return replace(context, history=history)
    if case.id == "due_answer_corrected":
        return replace(context, awaiting_due=AwaitingDue(task_id=4, title=title))
    return context


def test_corrections_load() -> None:
    cases = load_cases(CORRECTIONS)

    assert len({case.id for case in cases}) == len(cases) == 8
    assert all(correction_context(case).now == case.now for case in cases)


@pytest.mark.live
async def test_live_corrections() -> None:
    """Asks the real model every phrase and prints the report; fails only if it is unavailable."""
    from app.config import Settings

    try:
        settings = Settings()  # type: ignore[call-arg]
    except Exception:  # noqa: BLE001 - no .env: nothing to run against
        pytest.skip("no settings for the AI providers")
    results = []
    async with httpx.AsyncClient(timeout=60) as http:
        ai = AIClient(
            groq_api_key=settings.groq_api_keys,
            gemini_api_key=settings.gemini_api_keys,
            llm_model=os.environ.get("LIVE_LLM_MODEL", settings.llm_model),
            fallback_model=settings.fallback_model,
            http=http,
        )
        for case in load_cases(CORRECTIONS):
            reply = await ai.complete(
                build_messages(correction_context(case), case.text), tool_definitions()
            )
            assert reply.ok, f"{case.id}: {reply.error}"
            print(case.id, reply.provider)
            results.append(match_case(case, reply.tool_calls))
    print("\n" + render_report(results))
