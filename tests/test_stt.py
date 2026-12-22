"""F-33: speech to text with Groq Whisper.

`SpeechToText.transcribe(duration, download)` checks the length first: a voice
message longer than `VOICE_MAX_SECONDS` is refused before anything is fetched.
Otherwise `download(path)` writes the audio into a temporary file, the file goes
to Groq's transcription endpoint, and the file is removed whatever happens. The
client never raises: it returns a `Transcript` with `ok=False` and a readable
error. Groq keys rotate the same way as for the chat model (ADR-015).
"""

import logging
from pathlib import Path

import httpx
import pytest

from app.ai.stt import (
    NOT_RECOGNIZED_MESSAGE,
    STT_URL,
    TOO_LONG_MESSAGE,
    UNAVAILABLE_MESSAGE,
    VOICE_MAX_SECONDS,
    SpeechToText,
    Transcript,
)

KEYS = ["gsk_test_stt_key_one_0123456789", "gsk_test_stt_key_two_0123456789"]
MODEL = "whisper-test-model"
AUDIO = b"OggS-fake-voice-bytes"


class Whisper:
    """Fake of the transcription endpoint: answers per key, records the requests."""

    def __init__(self, text: str = "купить хлеб завтра") -> None:
        self.text = text
        self.status: dict[str, int] = {}
        self.timeout = False
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        request.read()
        self.requests.append(request)
        if self.timeout:
            raise httpx.ReadTimeout("timed out")
        key = request.headers["authorization"].removeprefix("Bearer ")
        code = self.status.get(key, 200)
        if code != 200:
            return httpx.Response(code, json={"error": {"message": "nope"}})
        return httpx.Response(200, json={"text": self.text})

    def keys(self) -> list[str]:
        return [r.headers["authorization"].removeprefix("Bearer ") for r in self.requests]


class Download:
    """Fake of the Telegram download: writes the audio, remembers where."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.paths: list[Path] = []

    async def __call__(self, path: Path) -> None:
        self.paths.append(path)
        path.write_bytes(AUDIO)
        if self.error is not None:
            raise self.error


def make_stt(whisper: Whisper, tmp_path: Path, keys: str | list[str] = KEYS) -> SpeechToText:
    return SpeechToText(
        groq_api_key=keys,
        model=MODEL,
        http=httpx.AsyncClient(transport=httpx.MockTransport(whisper)),
        tmp_dir=tmp_path,
    )


def leftovers(tmp_path: Path) -> list[Path]:
    return list(tmp_path.iterdir())


# --- length -------------------------------------------------------------------------------------


async def test_voice_longer_than_five_minutes_is_refused_without_download(tmp_path: Path) -> None:
    whisper, download = Whisper(), Download()

    result = await make_stt(whisper, tmp_path).transcribe(VOICE_MAX_SECONDS + 1, download)

    assert VOICE_MAX_SECONDS == 5 * 60
    assert result == Transcript(ok=False, error=TOO_LONG_MESSAGE)
    assert download.paths == []
    assert whisper.requests == []
    assert leftovers(tmp_path) == []


async def test_voice_of_exactly_five_minutes_is_accepted(tmp_path: Path) -> None:
    whisper, download = Whisper(), Download()

    result = await make_stt(whisper, tmp_path).transcribe(VOICE_MAX_SECONDS, download)

    assert result.ok
    assert len(download.paths) == 1


def test_too_long_message_asks_to_split() -> None:
    assert "5 минут" in TOO_LONG_MESSAGE
    assert "част" in TOO_LONG_MESSAGE


# --- success ------------------------------------------------------------------------------------


async def test_transcript_is_returned_and_temp_file_removed(tmp_path: Path) -> None:
    whisper, download = Whisper("  купить хлеб завтра \n"), Download()

    result = await make_stt(whisper, tmp_path).transcribe(12, download)

    assert result == Transcript(ok=True, text="купить хлеб завтра")
    [path] = download.paths
    assert path.parent == tmp_path
    assert not path.exists()
    assert leftovers(tmp_path) == []


async def test_request_carries_key_model_language_and_audio(tmp_path: Path) -> None:
    whisper = Whisper()

    await make_stt(whisper, tmp_path).transcribe(12, Download())

    [request] = whisper.requests
    assert str(request.url) == STT_URL
    assert STT_URL == "https://api.groq.com/openai/v1/audio/transcriptions"
    assert request.headers["authorization"] == f"Bearer {KEYS[0]}"
    assert request.headers["content-type"].startswith("multipart/form-data")
    body = request.content
    assert AUDIO in body
    assert MODEL.encode() in body
    assert b'name="language"' in body
    assert b"ru" in body


async def test_temp_files_do_not_collide(tmp_path: Path) -> None:
    download = Download()
    stt = make_stt(Whisper(), tmp_path)

    await stt.transcribe(5, download)
    await stt.transcribe(5, download)

    first, second = download.paths
    assert first != second
    assert leftovers(tmp_path) == []


# --- failures -----------------------------------------------------------------------------------


@pytest.mark.parametrize("code", [400, 500, 503])
async def test_recognition_error_removes_temp_file(tmp_path: Path, code: int) -> None:
    whisper = Whisper()
    whisper.status = {key: code for key in KEYS}
    download = Download()

    result = await make_stt(whisper, tmp_path).transcribe(12, download)

    assert result == Transcript(ok=False, error=UNAVAILABLE_MESSAGE)
    [path] = download.paths
    assert not path.exists()
    assert leftovers(tmp_path) == []


async def test_timeout_removes_temp_file(tmp_path: Path) -> None:
    whisper = Whisper()
    whisper.timeout = True

    result = await make_stt(whisper, tmp_path).transcribe(12, Download())

    assert result == Transcript(ok=False, error=UNAVAILABLE_MESSAGE)
    assert leftovers(tmp_path) == []


@pytest.mark.parametrize("error", [httpx.ConnectError("no network"), RuntimeError("boom")])
async def test_download_error_removes_temp_file_and_skips_recognition(
    tmp_path: Path, error: Exception
) -> None:
    whisper, download = Whisper(), Download(error)

    result = await make_stt(whisper, tmp_path).transcribe(12, download)

    assert not result.ok
    assert result.error
    assert whisper.requests == []
    assert leftovers(tmp_path) == []


async def test_malformed_answer_is_an_error(tmp_path: Path) -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"segments": []})

    stt = SpeechToText(
        groq_api_key=KEYS,
        model=MODEL,
        http=httpx.AsyncClient(transport=httpx.MockTransport(broken)),
        tmp_dir=tmp_path,
    )

    result = await stt.transcribe(12, Download())

    assert result == Transcript(ok=False, error=UNAVAILABLE_MESSAGE)
    assert leftovers(tmp_path) == []


@pytest.mark.parametrize("text", ["", "   ", "\n"])
async def test_empty_transcript_is_not_recognized(tmp_path: Path, text: str) -> None:
    result = await make_stt(Whisper(text), tmp_path).transcribe(3, Download())

    assert result == Transcript(ok=False, error=NOT_RECOGNIZED_MESSAGE)
    assert leftovers(tmp_path) == []


# --- keys ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("code", [401, 403, 429])
async def test_rejected_key_switches_to_next_key(tmp_path: Path, code: int) -> None:
    whisper = Whisper()
    whisper.status[KEYS[0]] = code
    stt = make_stt(whisper, tmp_path)

    first = await stt.transcribe(12, Download())
    second = await stt.transcribe(12, Download())

    assert first.ok and second.ok
    assert whisper.keys() == [KEYS[0], KEYS[1], KEYS[1]]
    assert leftovers(tmp_path) == []


async def test_all_keys_rejected_is_unavailable(tmp_path: Path) -> None:
    whisper = Whisper()
    whisper.status = {key: 429 for key in KEYS}

    result = await make_stt(whisper, tmp_path).transcribe(12, Download())

    assert result == Transcript(ok=False, error=UNAVAILABLE_MESSAGE)
    assert whisper.keys() == KEYS


async def test_comma_separated_keys_are_split(tmp_path: Path) -> None:
    whisper = Whisper()
    whisper.status[KEYS[0]] = 401

    result = await make_stt(whisper, tmp_path, keys=f"{KEYS[0]}, {KEYS[1]}").transcribe(
        12, Download()
    )

    assert result.ok
    assert whisper.keys() == KEYS


async def test_keys_and_transcript_are_not_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    whisper = Whisper("секретный текст")
    whisper.status[KEYS[0]] = 429
    caplog.set_level(logging.DEBUG)

    await make_stt(whisper, tmp_path).transcribe(12, Download())

    for key in KEYS:
        assert key not in caplog.text
    assert "секретный текст" not in caplog.text
