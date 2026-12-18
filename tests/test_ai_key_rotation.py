"""F-20a: several Groq and Gemini keys; a rejected key is replaced by the next one."""

from datetime import UTC, datetime

import httpx
import pytest
from pydantic import ValidationError

from app.ai.client import GEMINI_URL, GROQ_URL, AIClient
from app.config import Settings
from app.log import secrets_from_settings
from app.services.clock import FixedClock

GROQ_KEYS = ["gsk_test_groq_key_one_0123456789", "gsk_test_groq_key_two_0123456789"]
GEMINI_KEYS = ["test_gemini_key_one_0123456789", "test_gemini_key_two_0123456789"]

MESSAGES = [{"role": "user", "content": "Напомни купить хлеб завтра"}]
TOOLS: list[dict[str, object]] = []

DB_URL = "postgresql+asyncpg://assistant:test@db:5432/assistant"  # pragma: allowlist secret

OK = {"choices": [{"message": {"role": "assistant", "content": "готово"}}]}


class Provider:
    """Fake of both providers: answers per key, records which key each request used."""

    def __init__(self) -> None:
        self.status: dict[str, int] = {}
        self.timeout_urls: set[str] = set()
        self.calls: list[tuple[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        key = request.headers["authorization"].removeprefix("Bearer ")
        self.calls.append((url, key))
        if url in self.timeout_urls:
            raise httpx.ReadTimeout("timed out")
        code = self.status.get(key, 200)
        if code != 200:
            return httpx.Response(code, json={"error": {"message": "nope"}})
        return httpx.Response(200, json=OK)

    def keys(self, url: str) -> list[str]:
        return [key for u, key in self.calls if u == url]


@pytest.fixture
def provider() -> Provider:
    return Provider()


def make_client(
    provider: Provider,
    groq: str | list[str] = GROQ_KEYS,
    gemini: str | list[str] = GEMINI_KEYS,
) -> AIClient:
    return AIClient(
        groq_api_key=groq,
        gemini_api_key=gemini,
        llm_model="groq-test-model",
        fallback_model="gemini-test-model",
        http=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
        clock=FixedClock(datetime(2026, 12, 18, 12, 0, tzinfo=UTC)),
    )


async def test_first_key_is_used_while_it_works(provider: Provider) -> None:
    client = make_client(provider)

    await client.complete(MESSAGES, TOOLS)
    await client.complete(MESSAGES, TOOLS)

    assert provider.keys(GROQ_URL) == [GROQ_KEYS[0], GROQ_KEYS[0]]
    assert provider.keys(GEMINI_URL) == []


@pytest.mark.parametrize("code", [401, 403, 429])
async def test_rejected_key_switches_to_next_key_of_same_provider(
    provider: Provider, code: int
) -> None:
    provider.status[GROQ_KEYS[0]] = code
    client = make_client(provider)

    reply = await client.complete(MESSAGES, TOOLS)

    assert reply.ok
    assert reply.provider == "groq"
    assert provider.keys(GROQ_URL) == [GROQ_KEYS[0], GROQ_KEYS[1]]
    assert provider.keys(GEMINI_URL) == []


async def test_after_switch_next_request_starts_with_working_key(provider: Provider) -> None:
    provider.status[GROQ_KEYS[0]] = 401
    client = make_client(provider)

    await client.complete(MESSAGES, TOOLS)
    provider.calls.clear()
    await client.complete(MESSAGES, TOOLS)

    assert provider.keys(GROQ_URL) == [GROQ_KEYS[1]]


async def test_all_groq_keys_rejected_falls_back_to_gemini_keys(provider: Provider) -> None:
    for key in [*GROQ_KEYS, GEMINI_KEYS[0]]:
        provider.status[key] = 429
    client = make_client(provider)

    reply = await client.complete(MESSAGES, TOOLS)

    assert reply.ok
    assert reply.provider == "gemini"
    assert provider.keys(GROQ_URL) == GROQ_KEYS
    assert provider.keys(GEMINI_URL) == GEMINI_KEYS


async def test_every_key_rejected_gives_unavailable_without_leaking_keys(
    provider: Provider,
) -> None:
    for key in [*GROQ_KEYS, *GEMINI_KEYS]:
        provider.status[key] = 401
    client = make_client(provider)

    reply = await client.complete(MESSAGES, TOOLS)

    assert not reply.ok
    assert reply.error
    for key in [*GROQ_KEYS, *GEMINI_KEYS]:
        assert key not in reply.error
    assert len(provider.calls) == 4


async def test_timeout_goes_to_gemini_without_trying_other_groq_keys(
    provider: Provider,
) -> None:
    provider.timeout_urls.add(GROQ_URL)
    client = make_client(provider)

    reply = await client.complete(MESSAGES, TOOLS)

    assert reply.provider == "gemini"
    assert provider.keys(GROQ_URL) == [GROQ_KEYS[0]]


async def test_server_error_goes_to_gemini_without_trying_other_groq_keys(
    provider: Provider,
) -> None:
    provider.status[GROQ_KEYS[0]] = 503
    client = make_client(provider)

    reply = await client.complete(MESSAGES, TOOLS)

    assert reply.provider == "gemini"
    assert provider.keys(GROQ_URL) == [GROQ_KEYS[0]]


async def test_comma_separated_string_is_split_into_keys(provider: Provider) -> None:
    provider.status[GROQ_KEYS[0]] = 401
    client = make_client(provider, groq=f" {GROQ_KEYS[0]} , {GROQ_KEYS[1]} ,")

    reply = await client.complete(MESSAGES, TOOLS)

    assert reply.provider == "groq"
    assert provider.keys(GROQ_URL) == GROQ_KEYS


def settings(groq: str, gemini: str) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        telegram_bot_token="123456:test-bot-token",
        telegram_webhook_secret="test-webhook-secret-value",  # pragma: allowlist secret
        owner_telegram_id=1,
        groq_api_key=groq,
        gemini_api_key=gemini,
        postgres_user="assistant",
        postgres_password="test-postgres-password",  # pragma: allowlist secret
        postgres_db="assistant",
        database_url=DB_URL,
    )


def test_settings_split_comma_separated_keys() -> None:
    s = settings(",".join(GROQ_KEYS), f"{GEMINI_KEYS[0]}, {GEMINI_KEYS[1]}")

    assert s.groq_api_keys == GROQ_KEYS
    assert s.gemini_api_keys == GEMINI_KEYS


def test_settings_single_key_is_a_list_of_one() -> None:
    s = settings(GROQ_KEYS[0], GEMINI_KEYS[0])

    assert s.groq_api_keys == [GROQ_KEYS[0]]
    assert s.gemini_api_keys == [GEMINI_KEYS[0]]


@pytest.mark.parametrize("value", [",", " , ,"])
def test_settings_reject_list_without_keys(value: str) -> None:
    with pytest.raises(ValidationError) as exc:
        settings(value, GEMINI_KEYS[0])
    assert "groq_api_key" in str(exc.value)


def test_each_key_is_masked_in_logs_on_its_own() -> None:
    s = settings(",".join(GROQ_KEYS), ",".join(GEMINI_KEYS))

    secrets = set(secrets_from_settings(s))

    assert {*GROQ_KEYS, *GEMINI_KEYS} <= secrets
