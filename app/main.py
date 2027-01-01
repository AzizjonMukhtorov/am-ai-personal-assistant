"""Application entry point: settings → logging → database → AI → aiogram → polling or webhook.

python -m app.main --polling   # local run, no domain or HTTPS needed
python -m app.main             # production: FastAPI webhook behind HTTPS
"""

import argparse
import asyncio
import contextlib
import logging
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any, Literal

import httpx
import uvicorn
from aiogram import Bot, Dispatcher
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.ai.client import AIClient
from app.ai.stt import SpeechToText
from app.bot.clean_chat import install as install_clean_chat
from app.bot.commands import set_command_menu
from app.bot.dispatcher import create_dispatcher
from app.bot.handlers import callbacks, commands, messages, prayer
from app.bot.handlers import settings as settings_handlers
from app.bot.notices import ask_deletion, tell_refusals, warn_schema
from app.config import Settings, get_settings
from app.db.session import create_engine, create_session_factory
from app.log import configure_logging, secrets_from_settings
from app.notion.client import NotionClient, Pacer
from app.notion.connect import NotionSetup
from app.scheduler.jobs import (
    JobContext,
    configure,
    reschedule,
    schedule_briefings,
    schedule_delayed,
    schedule_evening_briefings,
    schedule_monthly_reports,
    schedule_prayers,
    schedule_reminders,
    schedule_user_jobs,
    schedule_weekly_reports,
)
from app.scheduler.service import create_scheduler
from app.services.notion.sync import NotionSync
from app.services.prayer.loader import PrayerTableLoader
from app.services.users import get_or_create_user
from app.web import create_app, ping_database

Mode = Literal["polling", "webhook"]

# Inside the container; the reverse proxy is the public edge.
WEB_HOST = "0.0.0.0"
WEB_PORT = 8000

logger = logging.getLogger(__name__)


class MissingWebhookUrl(ValueError):
    """Webhook mode was started without a public URL to register."""


@dataclass
class Components:
    bot: Bot
    dispatcher: Dispatcher
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    http: httpx.AsyncClient
    ai: AIClient
    scheduler: AsyncIOScheduler | None = None
    # The queue of outgoing changes to Notion (F-50); None without the token.
    sync: NotionSync | None = None
    sync_task: asyncio.Task[None] | None = None
    # Loads the prayer timetable once a day (F-60).
    prayer: PrayerTableLoader | None = None
    prayer_task: asyncio.Task[None] | None = None


def parse_mode(argv: Sequence[str]) -> Mode:
    parser = argparse.ArgumentParser(prog="python -m app.main")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--polling", action="store_true", help="long polling (local run)")
    group.add_argument("--webhook", action="store_true", help="webhook (default)")
    args = parser.parse_args(list(argv))
    return "polling" if args.polling else "webhook"


def build(settings: Settings) -> Components:
    engine = create_engine(settings.database_url.get_secret_value())
    session_factory = create_session_factory(engine)
    http = httpx.AsyncClient()
    ai = AIClient(
        groq_api_key=settings.groq_api_keys,
        gemini_api_key=settings.gemini_api_keys,
        llm_model=settings.llm_model,
        fallback_model=settings.fallback_model,
        http=http,
    )
    bot = Bot(settings.telegram_bot_token.get_secret_value())
    dispatcher = create_dispatcher(
        owner_telegram_id=settings.owner_telegram_id,
        session_factory=session_factory,
        default_timezone=settings.default_timezone,
    )
    dispatcher.workflow_data["ai"] = ai
    dispatcher.workflow_data["stt"] = SpeechToText(
        groq_api_key=settings.groq_api_keys, model=settings.stt_model, http=http
    )
    dispatcher.include_router(callbacks.create_router())
    command_router = commands.create_router()
    command_router.include_router(settings_handlers.create_router())
    command_router.include_router(prayer.create_router())
    dispatcher.include_router(command_router)
    dispatcher.include_router(messages.create_router())
    dispatcher.include_router(commands.create_fallback_router())
    install_clean_chat(
        bot, dispatcher, session_factory, owner_telegram_id=settings.owner_telegram_id
    )
    token = settings.notion_token
    # One pace for the queue and the button: the limit of requests is one, too.
    notion = None if token is None else NotionClient(token, http, pace=Pacer())
    dispatcher.workflow_data["notion"] = notion_setup(settings, notion)
    scheduler = create_scheduler(settings.database_url.get_secret_value())
    dispatcher.workflow_data["reschedule"] = partial(reschedule, scheduler, session_factory)
    return Components(
        bot=bot,
        dispatcher=dispatcher,
        engine=engine,
        session_factory=session_factory,
        http=http,
        ai=ai,
        scheduler=scheduler,
        prayer=PrayerTableLoader(session_factory),
        sync=None
        if notion is None
        else NotionSync(
            session_factory,
            notion,
            tell=partial(tell_refusals, bot, session_factory),
            ask=partial(ask_deletion, bot, session_factory),
            warn=partial(warn_schema, bot, session_factory),
            parent_page=settings.notion_parent_page_id,
        ),
    )


def notion_setup(settings: Settings, client: NotionClient | None) -> NotionSetup | None:
    """None without the token or the page: there is nothing to connect."""
    page = settings.notion_parent_page_id
    if client is None or not page:
        return None
    return NotionSetup(client, page)


def start_sync(components: Components) -> None:
    """Send queued changes to Notion in the background."""
    # Tests of the start run the application without the parts they do not need.
    sync = getattr(components, "sync", None)
    if sync is not None:
        components.sync_task = asyncio.create_task(sync.run())


def start_prayer_table(components: Components) -> None:
    """Load the prayer timetable in the background: now and then once a day."""
    loader = getattr(components, "prayer", None)
    if loader is not None:
        components.prayer_task = asyncio.create_task(loader.run())


async def start_scheduler(components: Components, settings: Settings) -> None:
    """Start the stored jobs and make sure the permanent ones are there."""
    if components.scheduler is None:
        return
    configure(
        JobContext(
            bot=components.bot,
            session_factory=components.session_factory,
            # Tests of the other jobs start the scheduler without an AI client.
            ai=getattr(components, "ai", None),
            scheduler=components.scheduler,
        )
    )
    # It logs every run, and reminders are checked every minute.
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    # Paused until the stored jobs are up to date: a run missed while the bot was off is
    # judged by the limit of this version, not of the one that stored the job.
    components.scheduler.start(paused=True)
    schedule_reminders(components.scheduler)
    schedule_delayed(components.scheduler)
    schedule_prayers(components.scheduler)
    # On an empty database the owner is not there yet, and the daily jobs are per user.
    async with components.session_factory() as session:
        await get_or_create_user(session, settings.owner_telegram_id, settings.default_timezone)
    await schedule_user_jobs(components.scheduler, components.session_factory)
    await schedule_briefings(components.scheduler, components.session_factory)
    await schedule_evening_briefings(components.scheduler, components.session_factory)
    await schedule_weekly_reports(components.scheduler, components.session_factory)
    await schedule_monthly_reports(components.scheduler, components.session_factory)
    components.scheduler.resume()
    logger.info("scheduler started", extra={"action": "scheduler"})


async def close(components: Components) -> None:
    if components.scheduler is not None and components.scheduler.running:
        components.scheduler.shutdown(wait=False)
    # Tests of the start close the application without the parts they do not need.
    for task in (components.sync_task, getattr(components, "prayer_task", None)):
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    await components.bot.session.close()
    await components.http.aclose()
    await components.engine.dispose()


async def run_polling(components: Components) -> None:
    # Telegram refuses getUpdates while a webhook is set; queued updates are kept.
    await components.bot.delete_webhook(drop_pending_updates=False)
    logger.info("bot started", extra={"action": "polling"})
    await components.dispatcher.start_polling(components.bot)


async def start_webhook(components: Components, settings: Settings) -> None:
    if not settings.telegram_webhook_url:
        raise MissingWebhookUrl("TELEGRAM_WEBHOOK_URL is not set; use --polling for a local run")
    await components.bot.set_webhook(
        settings.telegram_webhook_url,
        secret_token=settings.telegram_webhook_secret.get_secret_value(),
    )
    logger.info("webhook registered", extra={"action": "webhook"})


def create_web_app(components: Components, settings: Settings) -> FastAPI:
    async def handle_update(update: dict[str, Any]) -> None:
        await components.dispatcher.feed_raw_update(components.bot, update)

    async def check_database() -> bool:
        return await ping_database(components.engine)

    return create_app(
        webhook_secret=settings.telegram_webhook_secret.get_secret_value(),
        handle_update=handle_update,
        check_database=check_database,
    )


async def run(mode: Mode, settings: Settings) -> None:
    components = build(settings)
    try:
        await set_command_menu(components.bot)
        await start_scheduler(components, settings)
        start_sync(components)
        start_prayer_table(components)
        if mode == "polling":
            await run_polling(components)
        else:
            await start_webhook(components, settings)
            config = uvicorn.Config(
                create_web_app(components, settings),
                host=WEB_HOST,
                port=WEB_PORT,
                log_config=None,  # keep the JSON logging set up in main()
            )
            await uvicorn.Server(config).serve()
    finally:
        await close(components)


def main(argv: Sequence[str] | None = None) -> None:
    mode = parse_mode(sys.argv[1:] if argv is None else argv)
    settings = get_settings()
    configure_logging(settings.log_level, secrets_from_settings(settings))
    asyncio.run(run(mode, settings))


if __name__ == "__main__":
    main()
