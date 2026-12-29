"""A broken answer of the model is never carried out, shown or remembered.

Seen on 2026-12-29: «Добавь акаи Начибулло @…» became the recipient «}[(» without a
username, and a voice message was answered with the model's «[error: Unexpected error]».
Such an answer is asked for once more, from the other provider first; if that does not
help, the owner is told that nothing was saved.
"""

from datetime import date
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import GEMINI_URL, GROQ_URL, AIClient, AIReply, ToolCall
from app.bot import texts
from app.services.errors import InvalidInput
from app.services.reports.service import conclusion
from app.services.results import WeeklyReport
from tests.test_ai_client import (  # noqa: F401 - pytest fixtures
    MESSAGES,
    TOOLS,
    Provider,
    client,
    clock,
    provider,
    status,
)
from tests.test_corrections import dialog, said
from tests.test_recipients import add, recipients
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    FakeAI,
    Harness,
    all_tasks,
    call,
    calls_reply,
    create,
    migrated,
    session_factory,
)

Factory = async_sessionmaker[AsyncSession]

ERROR = "[error: Unexpected error]"
HEARD = "Открыв сообщение о КНГ Голосалом."  # noqa: RUF001
ADD = "Добавь акаи Анвар @anvar_test"
GOOD = call("add_recipient", name="Анвар", username="@anvar_test")


class TwoProviders(FakeAI):
    """Prepared replies one by one; records which provider was to be avoided."""

    def __init__(self, *replies: AIReply) -> None:
        super().__init__(replies[0])
        self.replies = list(replies)
        self.avoided: list[str | None] = []

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        avoid: str | None = None,
    ) -> AIReply:
        self.requests.append((messages, tools))
        self.avoided.append(avoid)
        return self.replies.pop(0)


def shown(harness: Harness) -> list[str]:
    return [message.text for message in harness.sent()]


# --- the recipient's name -----------------------------------------------------------------------


@pytest.mark.parametrize("name", ["}[(", "...", "«»", "—", "+"])
async def test_name_without_letters_is_refused(
    session_factory: Factory,  # noqa: F811
    name: str,
) -> None:
    with pytest.raises(InvalidInput):
        await add(session_factory, name=name)
    with pytest.raises(InvalidInput):
        await add(session_factory, name="Анвар", aliases=[name])

    assert await recipients(session_factory) == []


@pytest.mark.parametrize("name", ["Анвар", "J.", "7", "🌹", "SoftClub (группа)"])
async def test_readable_name_is_taken(
    session_factory: Factory,  # noqa: F811
    name: str,
) -> None:
    await add(session_factory, name=name)

    assert [recipient.name for recipient in await recipients(session_factory)] == [name]


# --- a broken call ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "broken",
    [
        call("add_recipient", name="}[("),
        call("add_recipient", name="}[(", username="@anvar_test"),
        call("add_recipient", name="Анвар"),
        call("add_recipient", name="Анвар", username="@anvar_tset"),
    ],
    ids=["name and username", "name", "no username", "other username"],
)
async def test_broken_recipient_is_asked_from_the_other_provider(
    session_factory: Factory,  # noqa: F811
    broken: ToolCall,
) -> None:
    ai = TwoProviders(calls_reply(broken), calls_reply(GOOD))
    harness = Harness(session_factory, ai)

    await harness.say(ADD)

    [recipient] = await recipients(session_factory)
    assert (recipient.name, recipient.username) == ("Анвар", "anvar_test")
    assert ai.avoided == [None, "groq"]
    [answer] = shown(harness)
    assert "Анвар" in answer and "}[(" not in answer


@pytest.mark.parametrize(
    "again",
    [
        calls_reply(call("add_recipient", name="}[(")),
        said(ERROR),
        AIReply(ok=False, error="модель недоступна"),
    ],
    ids=["broken call", "error text", "unavailable"],
)
async def test_twice_broken_recipient_is_not_saved(
    session_factory: Factory,  # noqa: F811
    again: AIReply,
) -> None:
    ai = TwoProviders(calls_reply(call("add_recipient", name="}[(")), again)
    harness = Harness(session_factory, ai)

    await harness.say(ADD)

    assert await recipients(session_factory) == []
    assert shown(harness) == [texts.NOTHING_SAVED]
    assert await dialog(session_factory) == [ADD, texts.NOTHING_SAVED]


async def test_twice_broken_recipient_does_not_cost_the_task(
    session_factory: Factory,  # noqa: F811
) -> None:
    reply = calls_reply(create("Купить хлеб"), call("add_recipient", name="Анвар"))
    harness = Harness(session_factory, TwoProviders(reply, reply))

    await harness.say("Купить хлеб и добавь Анвара @anvar_test")

    assert [task.title for task in await all_tasks(session_factory)] == ["Купить хлеб"]
    assert await recipients(session_factory) == []
    assert len(harness.cards()) == 1
    assert texts.RECIPIENT_NOT_UNDERSTOOD in shown(harness)


@pytest.mark.parametrize(
    ("text", "calls"),
    [
        ("Добавь Анвара, @Anvar_Test.", [GOOD]),
        ("Добавь Анвара", [call("add_recipient", name="Анвар")]),
        ("Добавь @anvar_test", [call("add_recipient", name="@anvar_test")]),
        ("Добавь Анвара, почта anvar@example.com", [call("add_recipient", name="Анвар")]),
        (
            "Добавь Мадину и напиши @anvar_test привет",
            [
                call("add_recipient", name="Мадина"),
                call("draft_message", recipient="@anvar_test", intent="Привет"),
            ],
        ),
    ],
)
async def test_sound_recipient_is_asked_once(
    session_factory: Factory,  # noqa: F811
    text: str,
    calls: list[ToolCall],
) -> None:
    ai = TwoProviders(calls_reply(*calls))
    harness = Harness(session_factory, ai)

    await harness.say(text)

    assert len(ai.requests) == 1
    assert len(await recipients(session_factory)) == 1


async def test_username_without_a_recipient_call_is_no_fault(
    session_factory: Factory,  # noqa: F811
) -> None:
    ai = TwoProviders(calls_reply(create("Позвонить Анвару")))
    harness = Harness(session_factory, ai)

    await harness.say("позвонить @anvar_test")

    assert len(ai.requests) == 1
    assert len(await all_tasks(session_factory)) == 1


# --- an error instead of an answer --------------------------------------------------------------

ERRORS = [ERROR, " [Error: timeout] ", "[error]", "Error: Unexpected error", "<error>"]


@pytest.mark.parametrize("error", ERRORS)
async def test_error_text_is_asked_from_the_other_provider(
    session_factory: Factory,  # noqa: F811
    error: str,
) -> None:
    ai = TwoProviders(said(error), said("Уточните, что сделать?"))
    harness = Harness(session_factory, ai)

    await harness.say(HEARD)

    assert shown(harness) == ["Уточните, что сделать?"]
    assert await dialog(session_factory) == [HEARD, "Уточните, что сделать?"]
    assert ai.avoided == [None, "groq"]
    first, second = (messages for messages, _ in ai.requests)
    assert second == first  # the broken answer is not repeated to the model


async def test_second_error_text_is_not_shown_or_remembered(
    session_factory: Factory,  # noqa: F811
) -> None:
    harness = Harness(session_factory, TwoProviders(said(ERROR), said(ERROR)))

    await harness.say(HEARD)

    assert shown(harness) == [texts.NOTHING_SAVED]
    assert await dialog(session_factory) == [HEARD, texts.NOTHING_SAVED]


async def test_claim_after_an_error_text_is_not_believed(
    session_factory: Factory,  # noqa: F811
) -> None:
    harness = Harness(session_factory, TwoProviders(said(ERROR), said("Готово!")))

    await harness.say(HEARD)

    assert shown(harness) == [texts.NOTHING_SAVED]


async def test_error_text_beside_a_call_is_not_remembered(
    session_factory: Factory,  # noqa: F811
) -> None:
    reply = AIReply(ok=True, provider="groq", text=ERROR, tool_calls=[create("Купить хлеб")])
    ai = TwoProviders(reply)
    harness = Harness(session_factory, ai)

    await harness.say("купить хлеб")

    assert len(ai.requests) == 1
    assert len(harness.cards()) == 1
    assert ERROR not in await dialog(session_factory)


async def test_talk_about_an_error_is_an_answer(
    session_factory: Factory,  # noqa: F811
) -> None:
    answer = "Error 404 — это «страница не найдена». Чем помочь с задачами?"  # noqa: RUF001
    ai = TwoProviders(said(answer))
    harness = Harness(session_factory, ai)

    await harness.say("что такое Error 404?")

    assert shown(harness) == [answer]
    assert len(ai.requests) == 1


async def test_error_text_is_no_conclusion_of_a_report() -> None:
    report = WeeklyReport(
        first_day=date(2026, 12, 21),
        last_day=date(2026, 12, 27),
        done=1,
        by_category=[],
        by_project=[],
        overdue=0,
        waiting=[],
    )
    assert await conclusion(FakeAI(said(ERROR)), report) is None  # type: ignore[arg-type]


# --- the client ---------------------------------------------------------------------------------


async def test_avoided_provider_is_asked_last(
    client: AIClient,  # noqa: F811
    provider: Provider,  # noqa: F811
) -> None:
    reply = await client.complete(MESSAGES, TOOLS, avoid="groq")

    assert reply.provider == "gemini"
    assert provider.to(GROQ_URL) == []


async def test_avoided_provider_answers_when_the_other_is_down(
    client: AIClient,  # noqa: F811
    provider: Provider,  # noqa: F811
) -> None:
    provider.gemini = status(503)

    reply = await client.complete(MESSAGES, TOOLS, avoid="groq")

    assert reply.provider == "groq"
    assert [str(request.url) for request in provider.requests] == [GEMINI_URL, GROQ_URL]
