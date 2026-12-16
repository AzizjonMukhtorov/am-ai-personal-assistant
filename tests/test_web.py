"""F-06: /health and the Telegram webhook guarded by the secret header."""

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx
import pytest

from app.db.session import create_engine
from app.web import SECRET_HEADER, create_app, ping_database

SECRET = "test-webhook-secret-value-0123456789"
UPDATE = {"update_id": 1, "message": {"message_id": 1, "text": "привет"}}


class Recorder:
    def __init__(self) -> None:
        self.updates: list[dict[str, Any]] = []

    async def __call__(self, update: dict[str, Any]) -> None:
        self.updates.append(update)


def database_up() -> Callable[[], Awaitable[bool]]:
    async def check() -> bool:
        return True

    return check


def database_down() -> Callable[[], Awaitable[bool]]:
    async def check() -> bool:
        return False

    return check


@pytest.fixture
def recorder() -> Recorder:
    return Recorder()


@pytest.fixture
async def client(recorder: Recorder) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(webhook_secret=SECRET, handle_update=recorder, check_database=database_up())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def test_health_ok(client: httpx.AsyncClient) -> None:
    response = await client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body == {"status": "ok", "database": "ok"}


async def test_health_reports_database_down(recorder: Recorder) -> None:
    app = create_app(
        webhook_secret=SECRET, handle_update=recorder, check_database=database_down()
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/health")
    assert response.status_code == 503
    assert response.json() == {"status": "error", "database": "error"}


async def test_webhook_without_secret_is_forbidden(
    client: httpx.AsyncClient, recorder: Recorder
) -> None:
    response = await client.post("/telegram/webhook", json=UPDATE)
    assert response.status_code == 403
    assert recorder.updates == []


async def test_webhook_with_wrong_secret_is_forbidden(
    client: httpx.AsyncClient, recorder: Recorder
) -> None:
    response = await client.post(
        "/telegram/webhook", json=UPDATE, headers={SECRET_HEADER: "wrong-secret"}
    )
    assert response.status_code == 403
    assert recorder.updates == []
    assert SECRET not in response.text


async def test_webhook_with_secret_passes_update(
    client: httpx.AsyncClient, recorder: Recorder
) -> None:
    response = await client.post("/telegram/webhook", json=UPDATE, headers={SECRET_HEADER: SECRET})
    assert response.status_code == 200
    assert recorder.updates == [UPDATE]


async def test_webhook_rejects_non_json(client: httpx.AsyncClient, recorder: Recorder) -> None:
    response = await client.post(
        "/telegram/webhook",
        content=b"not json",
        headers={SECRET_HEADER: SECRET, "content-type": "application/json"},
    )
    assert response.status_code == 400
    assert recorder.updates == []


def test_secret_header_name() -> None:
    assert SECRET_HEADER == "X-Telegram-Bot-Api-Secret-Token"


async def test_ping_database_real(database_url: str) -> None:
    engine = create_engine(database_url)
    try:
        assert await ping_database(engine) is True
    finally:
        await engine.dispose()


async def test_ping_database_unreachable() -> None:
    engine = create_engine("postgresql+asyncpg://nobody:nothing@127.0.0.1:1/none")
    try:
        assert await ping_database(engine) is False
    finally:
        await engine.dispose()
