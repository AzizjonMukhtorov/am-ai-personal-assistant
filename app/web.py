"""HTTP layer: Telegram webhook and health check. No business logic here."""

import asyncio
import hmac
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"  # pragma: allowlist secret (header name)
DATABASE_PING_TIMEOUT_S = 3.0

UpdateHandler = Callable[[dict[str, Any]], Awaitable[None]]
HealthCheck = Callable[[], Awaitable[bool]]

logger = logging.getLogger(__name__)


async def ping_database(engine: AsyncEngine) -> bool:
    try:
        async with asyncio.timeout(DATABASE_PING_TIMEOUT_S), engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
    except Exception:
        logger.warning("database ping failed", exc_info=True, extra={"action": "health"})
        return False
    return True


def create_app(
    *, webhook_secret: str, handle_update: UpdateHandler, check_database: HealthCheck
) -> FastAPI:
    if not webhook_secret:
        # An empty secret would match a request without the header.
        raise ValueError("webhook_secret must not be empty")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    async def health() -> JSONResponse:
        database_ok = await check_database()
        status = "ok" if database_ok else "error"
        return JSONResponse(
            {"status": status, "database": status}, status_code=200 if database_ok else 503
        )

    @app.post("/telegram/webhook")
    async def telegram_webhook(request: Request) -> Response:
        received = request.headers.get(SECRET_HEADER, "")
        if not hmac.compare_digest(received.encode(), webhook_secret.encode()):
            return Response(status_code=403)
        try:
            update = json.loads(await request.body())
        except ValueError:
            return Response(status_code=400)
        if not isinstance(update, dict):
            return Response(status_code=400)
        await handle_update(update)
        return Response(status_code=200)

    return app
