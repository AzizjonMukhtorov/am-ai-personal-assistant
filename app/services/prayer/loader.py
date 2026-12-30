"""Keeps the official timetable in the database, month by month.

The current and next months are asked for once a day: new ones appear and corrections are
taken. A missing month of the past year is asked for too, it stands in for a month that is
not published. A month that cannot be trusted is not stored, what was stored stays (ADR-042).
What failed is tried again the same day, with growing pauses (ADR-044).
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import date
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import (
    PRAYER_LOAD_INTERVAL_S,
    PRAYER_MONTHS_AHEAD,
    PRAYER_MONTHS_BACK,
    PRAYER_REQUEST_PAUSE_S,
    PRAYER_REQUEST_TIMEOUT_S,
    PRAYER_RETRY_PAUSES_S,
    PRAYER_TABLE_TIMEZONE,
)
from app.prayer.shuroiulamo import TableError, fetch_month
from app.services.clock import Clock, SystemClock
from app.services.prayer.repository import PrayerTableRepository

logger = logging.getLogger(__name__)

Sleep = Callable[[float], Awaitable[None]]
Month = tuple[int, int]


def _month(today: date, offset: int) -> Month:
    year, month = divmod(today.year * 12 + today.month - 1 + offset, 12)
    return year, month + 1


class PrayerTableLoader:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._session_factory = session_factory
        self._transport = transport
        self._clock: Clock = clock or SystemClock()
        self._sleep = sleep
        self._waited = 0.0  # what the last load spent on the pauses before trying again

    async def run(self) -> None:
        """Load now and then once a day, until cancelled."""
        while True:
            try:
                await self.load()
            except Exception:  # the next day must still be tried
                logger.exception("prayer timetable not loaded", extra={"action": "prayer_table"})
            await self._sleep(PRAYER_LOAD_INTERVAL_S - self._waited)

    async def load(self) -> int:
        """Store the months that are due; returns how many were stored.

        A month that is not published is not a failure, it is asked for the next day.
        """
        self._waited = 0.0
        loaded = 0
        due: list[Month] | None = None
        for pause in (0.0, *PRAYER_RETRY_PAUSES_S):
            if pause:
                await self._sleep(pause)
                self._waited += pause
            if due is None:
                due = await self._due()
            if due is not None:
                stored, due = await self._load_months(due)
                loaded += stored
                if not due:
                    break
        logger.info("prayer months stored: %d", loaded, extra={"action": "prayer_table"})
        return loaded

    async def _due(self) -> list[Month] | None:
        """The months to ask for; None if the database did not answer."""
        today = self._clock.now().astimezone(ZoneInfo(PRAYER_TABLE_TIMEZONE)).date()
        try:
            async with self._session_factory() as session:
                stored = await PrayerTableRepository(session).months()
        except Exception:  # whatever it was, it is logged and tried again
            logger.exception("prayer months not read", extra={"action": "prayer_table"})
            return None
        months = [
            (offset, _month(today, offset))
            for offset in range(-PRAYER_MONTHS_BACK, PRAYER_MONTHS_AHEAD + 1)
        ]
        return [month for offset, month in months if offset >= 0 or month not in stored]

    async def _load_months(self, due: list[Month]) -> tuple[int, list[Month]]:
        """One pass over the months: how many were stored, and which failed."""
        loaded = 0
        failed = []
        async with httpx.AsyncClient(
            transport=self._transport, timeout=PRAYER_REQUEST_TIMEOUT_S
        ) as http:
            for number, (year, month) in enumerate(due):
                if number:
                    await self._sleep(PRAYER_REQUEST_PAUSE_S)
                try:
                    loaded += await self._load_month(http, year, month)
                except TableError as error:
                    logger.warning(
                        "prayer month %d-%02d not taken: %s",
                        year,
                        month,
                        error,
                        extra={"action": "prayer_table"},
                    )
                    failed.append((year, month))
                except Exception:  # one month must not stop the others
                    logger.exception(
                        "prayer month %d-%02d not stored",
                        year,
                        month,
                        extra={"action": "prayer_table"},
                    )
                    failed.append((year, month))
        return loaded, failed

    async def _load_month(self, http: httpx.AsyncClient, year: int, month: int) -> bool:
        """False if the month is not published yet."""
        days = await fetch_month(http, year, month)
        if days is None:
            return False
        async with self._session_factory() as session:
            await PrayerTableRepository(session).replace(days)
            await session.commit()
        return True
