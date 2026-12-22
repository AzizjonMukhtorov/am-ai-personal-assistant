"""Speech to text: Groq Whisper, keys rotated like the chat model's (ADR-015).

The length is checked before anything is fetched: a voice message longer than
`VOICE_MAX_SECONDS` is refused. Otherwise the caller's `download` writes the
audio into a temporary file, the file goes to Groq's transcription endpoint and
is removed whatever happens. The client knows nothing about Telegram and never
raises for download or provider problems: it returns a `Transcript` with
`ok=False` and a readable error. Neither keys nor transcripts are logged.
"""

import logging
import os
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import httpx

from app.config import split_keys

STT_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
STT_LANGUAGE = "ru"
REQUEST_TIMEOUT_SECONDS = 60.0

# Longer voice messages are refused with a request to split them.
VOICE_MAX_SECONDS = 5 * 60

# The provider rejected this key: invalid, revoked or out of quota.
KEY_REJECTED_STATUSES = frozenset({401, 403, 429})

TOO_LONG_MESSAGE = "Голосовое длиннее 5 минут — разбейте, пожалуйста, на части."
DOWNLOAD_FAILED_MESSAGE = "Голосовое получить не удалось, попробуйте отправить ещё раз."
UNAVAILABLE_MESSAGE = "Распознавание голоса сейчас недоступно, попробуйте позже."
NOT_RECOGNIZED_MESSAGE = "Речь разобрать не удалось, попробуйте ещё раз или напишите текстом."

# Writes the audio into the given path.
Download = Callable[[Path], Awaitable[None]]

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Transcript:
    ok: bool
    text: str | None = None
    error: str | None = None


class _ProviderError(Exception):
    """The transcription failed; no other key will help."""


class _KeyRejected(_ProviderError):
    """The provider refused this key; another key may work."""


class SpeechToText:
    def __init__(
        self,
        *,
        groq_api_key: str | Sequence[str],
        model: str,
        http: httpx.AsyncClient,
        tmp_dir: Path | None = None,
    ) -> None:
        self._keys = (
            split_keys(groq_api_key) if isinstance(groq_api_key, str) else list(groq_api_key)
        )
        self._model = model
        self._http = http
        self._tmp_dir = tmp_dir
        self._current = 0

    async def transcribe(self, duration: int, download: Download) -> Transcript:
        if duration > VOICE_MAX_SECONDS:
            return Transcript(ok=False, error=TOO_LONG_MESSAGE)
        handle, name = tempfile.mkstemp(prefix="voice-", suffix=".ogg", dir=self._tmp_dir)
        os.close(handle)
        path = Path(name)
        try:
            try:
                await download(path)
            except Exception as exc:  # noqa: BLE001 - a failed download is an answer, not a crash
                logger.warning("Voice download failed: %s", type(exc).__name__)
                return Transcript(ok=False, error=DOWNLOAD_FAILED_MESSAGE)
            text = await self._recognize(path.read_bytes())
        finally:
            path.unlink(missing_ok=True)
        if text is None:
            return Transcript(ok=False, error=UNAVAILABLE_MESSAGE)
        if not text.strip():
            return Transcript(ok=False, error=NOT_RECOGNIZED_MESSAGE)
        return Transcript(ok=True, text=text.strip())

    async def _recognize(self, audio: bytes) -> str | None:
        """The transcript, or None when every key failed or the provider is down."""
        count = len(self._keys)
        for step in range(count):
            index = (self._current + step) % count
            try:
                text = await self._ask(self._keys[index], audio)
            except _KeyRejected as exc:
                logger.warning("STT key #%d rejected: %s", index + 1, exc)
                continue
            except _ProviderError as exc:
                logger.warning("STT failed: %s", exc)
                return None
            except Exception as exc:  # noqa: BLE001 - nothing from the provider may escape
                logger.warning("STT failed unexpectedly: %s", type(exc).__name__)
                return None
            self._current = index
            return text
        return None

    async def _ask(self, key: str, audio: bytes) -> str:
        try:
            response = await self._http.post(
                STT_URL,
                data={"model": self._model, "language": STT_LANGUAGE, "response_format": "json"},
                files={"file": ("voice.ogg", audio, "audio/ogg")},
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
            text = response.json()["text"]
        except (KeyError, TypeError, ValueError):
            raise _ProviderError("malformed answer") from None
        if not isinstance(text, str):
            raise _ProviderError("malformed answer")
        return text
