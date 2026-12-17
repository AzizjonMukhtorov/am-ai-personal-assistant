"""AI client: Groq first, Gemini as the fallback, 30 requests per minute.

Both providers speak the OpenAI-compatible chat completions protocol, so the same
messages and tool definitions go to either of them. The client never raises for
provider problems: it returns an `AIReply` with `ok=False` and a readable error.
The model only proposes tool calls; executing them is the services' job.
"""

import json
import logging
from collections import deque
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import httpx

from app.services.clock import Clock, SystemClock

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"

# One user request counts once, even when it falls back to the second provider.
RATE_LIMIT_PER_MINUTE = 30
RATE_WINDOW = timedelta(minutes=1)
REQUEST_TIMEOUT_SECONDS = 20.0

RATE_LIMITED_MESSAGE = "Слишком много запросов к ИИ, попробуйте через минуту."
UNAVAILABLE_MESSAGE = "ИИ сейчас недоступен, попробуйте позже."

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolCall:
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class AIReply:
    ok: bool
    provider: str | None = None
    text: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    error: str | None = None


class _ProviderError(Exception):
    """A provider failed in a way that justifies trying the next one."""


class AIClient:
    def __init__(
        self,
        *,
        groq_api_key: str,
        gemini_api_key: str,
        llm_model: str,
        fallback_model: str,
        http: httpx.AsyncClient,
        clock: Clock | None = None,
    ) -> None:
        self._providers = (
            ("groq", GROQ_URL, groq_api_key, llm_model),
            ("gemini", GEMINI_URL, gemini_api_key, fallback_model),
        )
        self._http = http
        self._clock = clock or SystemClock()
        self._sent: deque[Any] = deque()

    async def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> AIReply:
        if not self._take_slot():
            return AIReply(ok=False, error=RATE_LIMITED_MESSAGE)

        for name, url, key, model in self._providers:
            try:
                return await self._ask(name, url, key, model, messages, tools)
            except _ProviderError as exc:
                logger.warning("AI provider %s failed: %s", name, exc)
            except Exception as exc:  # noqa: BLE001 - nothing from a provider may escape
                logger.warning("AI provider %s failed unexpectedly: %s", name, type(exc).__name__)
        return AIReply(ok=False, error=UNAVAILABLE_MESSAGE)

    def _take_slot(self) -> bool:
        now = self._clock.now()
        while self._sent and now - self._sent[0] >= RATE_WINDOW:
            self._sent.popleft()
        if len(self._sent) >= RATE_LIMIT_PER_MINUTE:
            return False
        self._sent.append(now)
        return True

    async def _ask(
        self,
        name: str,
        url: str,
        key: str,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> AIReply:
        payload = {"model": model, "messages": messages, "tools": tools}
        try:
            response = await self._http.post(
                url,
                json=payload,
                headers={"Authorization": f"Bearer {key}"},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            raise _ProviderError(type(exc).__name__) from None
        if response.status_code != 200:
            raise _ProviderError(f"HTTP {response.status_code}")
        try:
            message = response.json()["choices"][0]["message"]
            calls = [
                ToolCall(
                    name=str(call["function"]["name"]),
                    arguments=_parse_arguments(call["function"].get("arguments")),
                )
                for call in message.get("tool_calls") or []
            ]
            text = message.get("content")
        except (KeyError, IndexError, TypeError, ValueError):
            raise _ProviderError("malformed answer") from None
        return AIReply(ok=True, provider=name, text=text or None, tool_calls=calls)


def _parse_arguments(raw: Any) -> dict[str, Any]:
    if raw in (None, ""):
        return {}
    parsed = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(parsed, dict):
        raise ValueError("tool arguments must be an object")
    return parsed
