"""The review of F-65: the second reminder while Telegram hangs, and rules that had no test.

The timetable and the clock are those of `test_prayer_second_reminder`: 30 December 2026 in
Dushanbe, Asr is reminded of at 15:35 and again at 16:15, half an hour before makruh.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import time
from typing import Any

import pytest
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiohttp import web
from aiohttp.test_utils import TestServer

from app.scheduler import jobs
from app.scheduler.jobs import send_prayer_reminders
from app.services.clock import FixedClock
from app.services.prayer import preferences
from app.services.settings.service import UpdateSettingsData, update_settings
from app.services.uow import UnitOfWork
from tests.test_prayer_marks import at, days, factory, mark, migrated, session_factory
from tests.test_prayer_reminders import STRANGER, Chat, publish, set_to
from tests.test_prayer_second_reminder import Telegram, noted, streak_of
from tests.test_prayer_settings import TODAY, owner, table_day
from tests.test_prayer_table import Factory
from tests.test_whitelist import OWNER_ID

__all__ = ["factory", "migrated", "session_factory"]


# --- Telegram hangs while the buttons are taken off -------------------------------------------


class HangingTelegram:
    """A server that takes messages and never answers a removal of buttons."""

    def __init__(self) -> None:
        self.sent = 0
        self.asked = asyncio.Event()  # the removal has come
        self.released = asyncio.Event()

    async def answer(self, request: web.Request) -> web.Response:
        if request.path.endswith("/editMessageReplyMarkup"):
            self.asked.set()
            await self.released.wait()
            return web.json_response({"ok": True, "result": True})
        self.sent += 1
        chat = {"id": OWNER_ID, "type": "private"}
        message = {"message_id": self.sent, "date": 1, "chat": chat}
        return web.json_response({"ok": True, "result": message})

    @asynccontextmanager
    async def bot(self) -> AsyncIterator[Bot]:
        app = web.Application()
        app.router.add_post("/{rest:.*}", self.answer)
        async with TestServer(app) as server:
            api = TelegramAPIServer.from_base(str(server.make_url("/")))
            async with Bot("1:test", session=AiohttpSession(api=api)) as bot:
                try:
                    yield bot
                finally:
                    self.released.set()


async def test_a_hanging_telegram_does_not_hold_marks_and_settings(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both wait for the row that is locked while the buttons are taken off."""
    monkeypatch.setattr(jobs, "TAKE_BUTTONS_OFF_TIMEOUT_S", 0.2, raising=False)
    telegram = HangingTelegram()
    async with telegram.bot() as bot:
        await send_prayer_reminders(bot, factory, clock=FixedClock(at("15:35")))
        run = asyncio.create_task(
            send_prayer_reminders(bot, factory, clock=FixedClock(at("16:15")))
        )
        await asyncio.wait_for(telegram.asked.wait(), 10)

        waiting: list[asyncio.Task[Any]] = [
            asyncio.create_task(mark(factory, "zuhr", at("16:15"))),
            asyncio.create_task(
                set_to(factory, update_settings, UpdateSettingsData(timezone="Europe/Moscow"))
            ),
            run,
        ]
        _, held = await asyncio.wait(waiting, timeout=2)
        telegram.released.set()
        await asyncio.gather(*waiting)

    assert not held
    assert telegram.sent == 2
    assert await noted(factory) == [("asr", 1, True)]


def test_the_limit_of_the_removal_is_short() -> None:
    assert 0 < jobs.TAKE_BUTTONS_OFF_TIMEOUT_S <= 10


# --- Isha is feminine, as Juma is --------------------------------------------------------------


async def test_the_streak_with_isha(factory: Factory) -> None:
    await streak_of(factory, 2)
    chat = Chat(factory)
    await chat.at("18:55")

    message = await chat.of("isha", "20:50")

    assert message is not None and "Серия 2 дня, не отмечена Иша" in message.text


# --- requirements that had no test ------------------------------------------------------------


async def test_the_second_alone_waits_for_the_start_of_the_prayer(factory: Factory) -> None:
    """Asr at 16:00 is moved to 16:30 when its first reminder has come."""
    await set_to(factory, preferences.clear_jamaat, "asr")
    await publish(factory, replace(table_day(TODAY), asr=time(16, 0)))
    chat = Chat(factory)
    assert await chat.of("asr", "16:00") is not None
    await set_to(factory, preferences.set_correction, "asr", 30, clock="16:05")

    for clock in ("16:15", "16:29"):
        assert await chat.of("asr", clock) is None

    message = await chat.of("asr", "16:30")
    assert message is not None and "Начало" not in message.text


async def test_a_second_reminder_sent_to_another_user_does_not_cancel_mine(
    factory: Factory,
) -> None:
    stranger = await owner(factory, STRANGER)
    async with UnitOfWork(factory, stranger, clock=FixedClock(at("10:00"))) as uow:
        await preferences.set_enabled(uow, True)
        await uow.commit()
    telegram = Telegram()
    assert len(await telegram.run(factory, "15:35")) == 2

    messages = await telegram.run(factory, "16:15")

    assert sorted(message.chat_id for message in messages) == sorted([OWNER_ID, STRANGER])
    assert [second for _, _, second in await noted(factory)] == [True, True]


async def test_an_isha_after_half_past_eleven_does_not_name_the_streak(factory: Factory) -> None:
    """It has no second reminder, so its first one does not stand for both."""
    await streak_of(factory, 2)
    await publish(factory, replace(table_day(TODAY), isha=time(23, 40)))

    message = await Chat(factory).of("isha", "23:45")

    assert message is not None and "Начало" in message.text
    assert "Серия" not in message.text and "отмечен" not in message.text
    assert await Chat(factory).of("isha", "01:41", TODAY + days(1)) is None


@pytest.mark.parametrize(("prayer", "clock"), [("zuhr", "14:53"), ("asr", "16:20")])
async def test_one_message_for_both_without_a_streak_has_only_the_times(
    factory: Factory, prayer: str, clock: str
) -> None:
    message = await Chat(factory).of(prayer, clock)

    assert message is not None and "Начало" in message.text and "Джамаат" in message.text
    assert "Серия" not in message.text and "отмечен" not in message.text
