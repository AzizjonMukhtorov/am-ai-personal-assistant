"""Requests to the Notion API: one pinned version, timeouts, retries.

The token is only ever put into the header. Nothing about a request or an answer goes
into errors or logs but the method, the HTTP status and Notion's error code: library
exceptions may quote the header, and Notion's messages name pages and connections.
"""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx
from pydantic import SecretStr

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
    """A request that failed; `status` is None if Notion gave no usable answer."""

    def __init__(self, status: int | None = None) -> None:
        super().__init__(f"Notion request failed: {status or 'no answer'}")
        self.status = status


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
        """The same client that awaits `pace` before every request, repeated ones too."""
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
                    delay = _retry_after(response, delay)
                elif not (reading and status >= 500):
                    raise NotionError(status)
                if last or delay > MAX_RETRY_AFTER_S:
                    raise NotionError(status)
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


def _retry_after(response: httpx.Response, default: float) -> float:
    value = response.headers.get("Retry-After", "")
    return int(value) if value.isascii() and value.isdigit() else default


def _log(method: str, what: str) -> None:
    logger.warning("notion %s failed: %s", method, what, extra={"action": "notion"})
