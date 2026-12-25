"""Requests to the Notion API: one pinned version, timeouts, retries.

The token is only ever put into the header. Nothing about a request or an answer goes
into errors or logs but the method, the HTTP status and Notion's error code: library
exceptions may quote the header, and Notion's messages name pages and connections.
"""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from typing import Any

import httpx
from pydantic import SecretStr

from app.config import NOTION_REQUEST_INTERVAL_S
from app.services.clock import Clock, SystemClock

BASE_URL = "https://api.notion.com/v1"
# ADR-028. A newer version changes what requests return: check the whole module first.
NOTION_VERSION = "2026-03-11"
TIMEOUT_S = 30.0
ATTEMPTS = 3
# Notion says how long to wait; a longer wait is reported as an outage instead.
MAX_RETRY_AFTER_S = 60
# The request was not carried out, so even a creating one may be repeated.
NOT_PROCESSED = frozenset({429, 529})

# What may stand in a header. Anything else is refused here: `httpcore` would log the header.
TOKEN = re.compile(r"[\x21-\x7e]+")

Sleep = Callable[[float], Awaitable[None]]
Pace = Callable[[], Awaitable[None]]

logger = logging.getLogger(__name__)


class NotionError(Exception):
    """A request that failed; `status` is None if Notion gave no usable answer.

    `retry_after` is how many seconds Notion asked to wait, if it did.
    """

    def __init__(self, status: int | None = None, *, retry_after: float | None = None) -> None:
        super().__init__(f"Notion request failed: {status or 'no answer'}")
        self.status = status
        self.retry_after = retry_after


class Pacer:
    """Keeps requests at least `NOTION_REQUEST_INTERVAL_S` apart; one for all who send them."""

    def __init__(self, *, clock: Clock | None = None, sleep: Sleep = asyncio.sleep) -> None:
        self._clock: Clock = clock or SystemClock()
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._requested_at: datetime | None = None

    async def __call__(self) -> None:
        async with self._lock:
            if self._requested_at is not None:
                passed = (self._clock.now() - self._requested_at).total_seconds()
                wait = min(NOTION_REQUEST_INTERVAL_S - passed, NOTION_REQUEST_INTERVAL_S)
                if wait > 0:
                    await self._sleep(wait)
            self._requested_at = self._clock.now()


class NotionClient:
    def __init__(
        self,
        token: SecretStr,
        http: httpx.AsyncClient,
        *,
        sleep: Sleep = asyncio.sleep,
        pace: Pace | None = None,
    ) -> None:
        self._token = token
        self._http = http
        self._sleep = sleep
        self._pace = pace

    def paced(self, pace: Pace) -> "NotionClient":
        """The client that awaits `pace` before every request, repeated ones too.

        One that has a pace keeps it: the limit is shared by all who use the client.
        """
        if self._pace is not None:
            return self
        return NotionClient(self._token, self._http, sleep=self._sleep, pace=pace)

    async def request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
        params: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """The JSON object Notion answered with.

        After 429 and 529 any request is repeated. After an outage only reading is:
        a change may have been carried out although its answer was lost.
        """
        token = self._token.get_secret_value()
        if not TOKEN.fullmatch(token):
            _log(method, "malformed token")
            raise NotionError(401)
        reading = method == "GET"
        for attempt in range(1, ATTEMPTS + 1):
            last = attempt == ATTEMPTS
            delay = float(attempt)
            asked: float | None = None
            if self._pace is not None:
                await self._pace()
            try:
                response = await self._http.request(
                    method,
                    BASE_URL + path,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Notion-Version": NOTION_VERSION,
                    },
                    json=body,
                    params=params,
                    timeout=TIMEOUT_S,
                )
            except (ValueError, httpx.LocalProtocolError) as exc:
                # The token cannot be put into a header.
                _log(method, type(exc).__name__)
                raise NotionError(401) from None
            except httpx.HTTPError as exc:
                _log(method, type(exc).__name__)
                if not reading or last:
                    raise NotionError() from None
            else:
                status = response.status_code
                if status == 200:
                    return _object(response)
                _log(method, f"{status} {_code(response)}")
                if status in NOT_PROCESSED:
                    asked = _retry_after(response)
                    delay = delay if asked is None else asked
                elif not (reading and status >= 500):
                    raise NotionError(status)
                if last or delay > MAX_RETRY_AFTER_S:
                    raise NotionError(status, retry_after=asked)
            await self._sleep(delay)
        raise AssertionError("unreachable")


def _object(response: httpx.Response) -> dict[str, Any]:
    try:
        value = response.json()
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise NotionError()
    return value


def _code(response: httpx.Response) -> str:
    """Notion's short error code, never its message."""
    try:
        return str(response.json()["code"])[:40]
    except (ValueError, KeyError, TypeError):
        return ""


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After", "")
    return float(value) if value.isascii() and value.isdigit() else None


def _log(method: str, what: str) -> None:
    logger.warning("notion %s failed: %s", method, what, extra={"action": "notion"})
