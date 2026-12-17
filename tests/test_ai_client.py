"""F-20: AI client — Groq first, Gemini as fallback, 30 requests per minute."""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from app.ai.client import GEMINI_URL, GROQ_URL, RATE_LIMIT_PER_MINUTE, AIClient
from app.services.clock import FixedClock

GROQ_KEY = "gsk_test_groq_key_value_0123456789"
GEMINI_KEY = "test_gemini_key_value_0123456789"
GROQ_MODEL = "groq-test-model"
GEMINI_MODEL = "gemini-test-model"

MESSAGES = [
    {"role": "system", "content": "Ты помощник."},
    {"role": "user", "content": "Напомни купить хлеб завтра"},
]
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "create_task",
            "description": "Create a task",
            "parameters": {"type": "object", "properties": {"title": {"type": "string"}}},
        },
    }
]


def tool_reply(title: str = "Купить хлеб") -> dict[str, Any]:
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "create_task",
                                "arguments": json.dumps({"title": title}, ensure_ascii=False),
                            },
                        }
                    ],
                }
            }
        ]
    }


def text_reply(text: str) -> dict[str, Any]:
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


class Provider:
    """Scripted fake of both providers; records every request it receives."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.groq: Callable[[httpx.Request], httpx.Response] = lambda _r: httpx.Response(
            200, json=tool_reply()
        )
        self.gemini: Callable[[httpx.Request], httpx.Response] = lambda _r: httpx.Response(
            200, json=tool_reply("Из Gemini")
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if str(request.url) == GROQ_URL:
            return self.groq(request)
        if str(request.url) == GEMINI_URL:
            return self.gemini(request)
        raise AssertionError(f"unexpected URL {request.url}")

    def to(self, url: str) -> list[httpx.Request]:
        return [r for r in self.requests if str(r.url) == url]


def status(code: int) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _r: httpx.Response(code, json={"error": {"message": "nope"}})


def timeout(_request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("timed out")


@pytest.fixture
def provider() -> Provider:
    return Provider()


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock(datetime(2026, 12, 17, 12, 0, tzinfo=UTC))


@pytest.fixture
def client(provider: Provider, clock: FixedClock) -> AIClient:
    return AIClient(
        groq_api_key=GROQ_KEY,
        gemini_api_key=GEMINI_KEY,
        llm_model=GROQ_MODEL,
        fallback_model=GEMINI_MODEL,
        http=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
        clock=clock,
    )


async def test_groq_answer_is_returned_without_touching_gemini(
    client: AIClient, provider: Provider
) -> None:
    reply = await client.complete(MESSAGES, TOOLS)

    assert reply.ok
    assert reply.provider == "groq"
    assert [(c.name, c.arguments) for c in reply.tool_calls] == [
        ("create_task", {"title": "Купить хлеб"})
    ]
    assert len(provider.to(GROQ_URL)) == 1
    assert provider.to(GEMINI_URL) == []


async def test_request_carries_model_key_messages_and_tools(
    client: AIClient, provider: Provider
) -> None:
    await client.complete(MESSAGES, TOOLS)

    request = provider.to(GROQ_URL)[0]
    body = json.loads(request.content)
    assert request.headers["authorization"] == f"Bearer {GROQ_KEY}"
    assert body["model"] == GROQ_MODEL
    assert body["messages"] == MESSAGES
    assert body["tools"] == TOOLS


async def test_plain_text_answer(client: AIClient, provider: Provider) -> None:
    provider.groq = lambda _r: httpx.Response(200, json=text_reply("Какой срок?"))

    reply = await client.complete(MESSAGES, TOOLS)

    assert reply.ok
    assert reply.text == "Какой срок?"
    assert reply.tool_calls == []


@pytest.mark.parametrize("code", [429, 500, 503])
async def test_groq_http_error_falls_back_to_gemini(
    client: AIClient, provider: Provider, code: int
) -> None:
    provider.groq = status(code)

    reply = await client.complete(MESSAGES, TOOLS)

    assert reply.ok
    assert reply.provider == "gemini"
    assert reply.tool_calls[0].arguments == {"title": "Из Gemini"}


async def test_groq_timeout_falls_back_to_gemini(client: AIClient, provider: Provider) -> None:
    provider.groq = timeout

    reply = await client.complete(MESSAGES, TOOLS)

    assert reply.ok
    assert reply.provider == "gemini"


async def test_groq_connection_error_falls_back_to_gemini(
    client: AIClient, provider: Provider
) -> None:
    def refuse(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    provider.groq = refuse

    reply = await client.complete(MESSAGES, TOOLS)

    assert reply.ok
    assert reply.provider == "gemini"


async def test_malformed_groq_answer_falls_back_to_gemini(
    client: AIClient, provider: Provider
) -> None:
    provider.groq = lambda _r: httpx.Response(200, json={"unexpected": True})

    reply = await client.complete(MESSAGES, TOOLS)

    assert reply.ok
    assert reply.provider == "gemini"


async def test_fallback_sends_same_messages_and_tools(client: AIClient, provider: Provider) -> None:
    provider.groq = status(429)

    await client.complete(MESSAGES, TOOLS)

    request = provider.to(GEMINI_URL)[0]
    body = json.loads(request.content)
    assert request.headers["authorization"] == f"Bearer {GEMINI_KEY}"
    assert body["model"] == GEMINI_MODEL
    assert body["messages"] == MESSAGES
    assert body["tools"] == TOOLS


async def test_both_providers_down_returns_error_not_exception(
    client: AIClient, provider: Provider
) -> None:
    provider.groq = timeout
    provider.gemini = status(500)

    reply = await client.complete(MESSAGES, TOOLS)

    assert not reply.ok
    assert reply.tool_calls == []
    assert reply.error
    assert GROQ_KEY not in reply.error
    assert GEMINI_KEY not in reply.error


async def test_unexpected_exception_from_provider_is_not_raised(
    client: AIClient, provider: Provider
) -> None:
    def boom(_request: httpx.Request) -> httpx.Response:
        raise RuntimeError(f"boom {GROQ_KEY}")

    provider.groq = boom
    provider.gemini = boom

    reply = await client.complete(MESSAGES, TOOLS)

    assert not reply.ok
    assert GROQ_KEY not in (reply.error or "")


async def test_request_over_the_limit_never_reaches_a_provider(
    client: AIClient, provider: Provider
) -> None:
    for _ in range(RATE_LIMIT_PER_MINUTE):
        assert (await client.complete(MESSAGES, TOOLS)).ok
    sent = len(provider.requests)

    reply = await client.complete(MESSAGES, TOOLS)

    assert RATE_LIMIT_PER_MINUTE == 30
    assert not reply.ok
    assert reply.error
    assert len(provider.requests) == sent


async def test_fallback_does_not_count_twice_against_the_limit(
    client: AIClient, provider: Provider
) -> None:
    provider.groq = status(429)

    for _ in range(RATE_LIMIT_PER_MINUTE):
        assert (await client.complete(MESSAGES, TOOLS)).ok


async def test_limit_frees_up_after_a_minute(
    client: AIClient, provider: Provider, clock: FixedClock
) -> None:
    for _ in range(RATE_LIMIT_PER_MINUTE):
        await client.complete(MESSAGES, TOOLS)
    assert not (await client.complete(MESSAGES, TOOLS)).ok

    clock.at += timedelta(seconds=61)

    assert (await client.complete(MESSAGES, TOOLS)).ok
