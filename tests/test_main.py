"""F-20b: application assembly — settings to bot, dispatcher, database, AI; polling and webhook."""

from typing import Any

import httpx
import pytest

from app.ai.client import AIClient
from app.config import Settings
from app.main import (
    Components,
    MissingWebhookUrl,
    build,
    close,
    create_web_app,
    parse_mode,
    run_polling,
    start_webhook,
)
from app.web import SECRET_HEADER

BOT_TOKEN = "123456:test-bot-token-value"  # pragma: allowlist secret
WEBHOOK_SECRET = "test-webhook-secret-value"  # pragma: allowlist secret
WEBHOOK_URL = "https://bot.example.test/telegram/webhook"
DB_URL = "postgresql+asyncpg://assistant:test@127.0.0.1:1/assistant"  # pragma: allowlist secret
UPDATE = {"update_id": 7, "message": {"message_id": 1, "text": "привет"}}


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "telegram_bot_token": BOT_TOKEN,
        "telegram_webhook_secret": WEBHOOK_SECRET,
        "owner_telegram_id": 424242,
        "groq_api_key": "gsk_test_one,gsk_test_two",  # pragma: allowlist secret
        "gemini_api_key": "test_gemini_key",  # pragma: allowlist secret
        "postgres_user": "assistant",
        "postgres_password": "test",  # pragma: allowlist secret
        "postgres_db": "assistant",
        "database_url": DB_URL,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


class FakeBot:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def delete_webhook(self, **kwargs: Any) -> bool:
        self.calls.append(("delete_webhook", kwargs))
        return True

    async def set_webhook(self, url: str, **kwargs: Any) -> bool:
        self.calls.append(("set_webhook", {"url": url, **kwargs}))
        return True


class FakeDispatcher:
    def __init__(self) -> None:
        self.polled_with: list[Any] = []
        self.fed: list[tuple[Any, dict[str, Any]]] = []

    async def start_polling(self, bot: Any, **_kwargs: Any) -> None:
        self.polled_with.append(bot)

    async def feed_raw_update(self, bot: Any, update: dict[str, Any], **_kwargs: Any) -> None:
        self.fed.append((bot, update))


def fake_components() -> Components:
    return Components(
        bot=FakeBot(),  # type: ignore[arg-type]
        dispatcher=FakeDispatcher(),  # type: ignore[arg-type]
        engine=None,  # type: ignore[arg-type]
        session_factory=None,  # type: ignore[arg-type]
        http=None,  # type: ignore[arg-type]
        ai=None,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    ("argv", "mode"), [([], "webhook"), (["--polling"], "polling"), (["--webhook"], "webhook")]
)
def test_parse_mode(argv: list[str], mode: str) -> None:
    assert parse_mode(argv) == mode


def test_parse_mode_rejects_unknown_argument() -> None:
    with pytest.raises(SystemExit):
        parse_mode(["--bogus"])


async def test_build_wires_bot_dispatcher_database_and_ai() -> None:
    components = build(settings())
    try:
        assert components.bot.token == BOT_TOKEN
        data = components.dispatcher.workflow_data
        assert data["session_factory"] is components.session_factory
        assert isinstance(components.ai, AIClient)
        assert data["ai"] is components.ai
        assert "callbacks" in [router.name for router in components.dispatcher.sub_routers]
    finally:
        await close(components)


async def test_build_twice_does_not_fail_on_shared_router() -> None:
    first = build(settings())
    second = build(settings())
    await close(first)
    await close(second)


async def test_polling_drops_webhook_then_polls() -> None:
    components = fake_components()

    await run_polling(components)

    bot: Any = components.bot
    dispatcher: Any = components.dispatcher
    assert [name for name, _ in bot.calls] == ["delete_webhook"]
    assert dispatcher.polled_with == [components.bot]


async def test_start_webhook_registers_url_with_secret() -> None:
    components = fake_components()

    await start_webhook(components, settings(telegram_webhook_url=WEBHOOK_URL))

    bot: Any = components.bot
    assert [name for name, _ in bot.calls] == ["set_webhook"]
    call = bot.calls[0][1]
    assert call["url"] == WEBHOOK_URL
    assert call["secret_token"] == WEBHOOK_SECRET


async def test_webhook_mode_without_url_fails_with_clear_error() -> None:
    components = fake_components()

    with pytest.raises(MissingWebhookUrl) as exc:
        await start_webhook(components, settings())

    assert "TELEGRAM_WEBHOOK_URL" in str(exc.value)
    bot: Any = components.bot
    assert bot.calls == []


async def test_web_app_feeds_webhook_updates_to_dispatcher() -> None:
    components = fake_components()
    app = create_web_app(components, settings(telegram_webhook_url=WEBHOOK_URL))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/telegram/webhook", json=UPDATE, headers={SECRET_HEADER: WEBHOOK_SECRET}
        )
        rejected = await client.post("/telegram/webhook", json=UPDATE)

    assert response.status_code == 200
    assert rejected.status_code == 403
    dispatcher: Any = components.dispatcher
    assert dispatcher.fed == [(components.bot, UPDATE)]
