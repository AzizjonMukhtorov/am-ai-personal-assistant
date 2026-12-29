"""AI client: Groq first, Gemini as the fallback, 30 requests per minute.

Each provider may have several keys. A key the provider rejects (401, 403, 429)
is replaced by the next key of the same provider, and the client keeps using the
new key until it is rejected too. Timeouts and server errors are not a key
problem, so they go straight to the next provider.

Both providers speak the OpenAI-compatible chat completions protocol, so the same
messages and tool definitions go to either of them. The client never raises for
provider problems: it returns an `AIReply` with `ok=False` and a readable error.
The model only proposes tool calls; executing them is the services' job.
"""

import json
import logging
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import httpx

from app.config import split_keys
from app.services.clock import Clock, SystemClock

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"

# One user request counts once, even when it falls back to the second provider.
RATE_LIMIT_PER_MINUTE = 30
RATE_WINDOW = timedelta(minutes=1)
REQUEST_TIMEOUT_SECONDS = 20.0

# The provider rejected this key: invalid, revoked or out of quota.
KEY_REJECTED_STATUSES = frozenset({401, 403, 429})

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


class _KeyRejected(_ProviderError):
    """The provider refused this key; another key of the same provider may work."""


class _Provider:
    def __init__(self, name: str, url: str, keys: str | Sequence[str], model: str) -> None:
        self.name = name
        self.url = url
        self.keys = split_keys(keys) if isinstance(keys, str) else list(keys)
        self.model = model
        self.current = 0

    def keys_in_order(self) -> list[tuple[int, str]]:
        """Every key, starting from the one that worked last."""
        count = len(self.keys)
        return [
            ((self.current + i) % count, self.keys[(self.current + i) % count])
            for i in range(count)
        ]


class AIClient:
    def __init__(
        self,
        *,
        groq_api_key: str | Sequence[str],
        gemini_api_key: str | Sequence[str],
        llm_model: str,
        fallback_model: str,
        http: httpx.AsyncClient,
        clock: Clock | None = None,
    ) -> None:
        self._providers = (
            _Provider("groq", GROQ_URL, groq_api_key, llm_model),
            _Provider("gemini", GEMINI_URL, gemini_api_key, fallback_model),
        )
        self._http = http
        self._clock = clock or SystemClock()
        self._sent: deque[Any] = deque()

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        avoid: str | None = None,
    ) -> AIReply:
        """The first provider's answer; the one named in `avoid` is asked last."""
        if not self._take_slot():
            return AIReply(ok=False, error=RATE_LIMITED_MESSAGE)

        for provider in sorted(self._providers, key=lambda provider: provider.name == avoid):
            reply = await self._ask_provider(provider, messages, tools)
            if reply is not None:
                return reply
        return AIReply(ok=False, error=UNAVAILABLE_MESSAGE)

    async def _ask_provider(
        self, provider: _Provider, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> AIReply | None:
        """The provider's answer, or None when the next provider should be tried."""
        for index, key in provider.keys_in_order():
            try:
                reply = await self._ask(provider, key, messages, tools)
            except _KeyRejected as exc:
                logger.warning("AI provider %s key #%d rejected: %s", provider.name, index + 1, exc)
                continue
            except _ProviderError as exc:
                logger.warning("AI provider %s failed: %s", provider.name, exc)
                return None
            except Exception as exc:  # noqa: BLE001 - nothing from a provider may escape
                logger.warning(
                    "AI provider %s failed unexpectedly: %s", provider.name, type(exc).__name__
                )
                return None
            provider.current = index
            return reply
        return None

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
        provider: _Provider,
        key: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> AIReply:
        payload: dict[str, Any] = {"model": provider.model, "messages": messages}
        if tools:  # providers refuse an empty list
            payload["tools"] = tools
        try:
            response = await self._http.post(
                provider.url,
                json=payload,
                headers={"Authorization": f"Bearer {key}"},
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            raise _ProviderError(type(exc).__name__) from None
        if response.status_code in KEY_REJECTED_STATUSES:
            raise _KeyRejected(f"HTTP {response.status_code}")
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
        return AIReply(ok=True, provider=provider.name, text=text or None, tool_calls=calls)


def _parse_arguments(raw: Any) -> dict[str, Any]:
    if raw in (None, ""):
        return {}
    parsed = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(parsed, dict):
        raise ValueError("tool arguments must be an object")
    return parsed
