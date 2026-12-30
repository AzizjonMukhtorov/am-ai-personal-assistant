"""The stored timetable. It is shared by everyone, so the rows have no user."""

from collections.abc import Sequence
from dataclasses import asdict
from datetime import date

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PrayerTime
from app.prayer.shuroiulamo import TableDay


class PrayerTableRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, day: date) -> PrayerTime | None:
        return await self.session.scalar(
            select(PrayerTime).where(PrayerTime.day == day, PrayerTime.user_id.is_(None))
        )

    async def months(self) -> set[tuple[int, int]]:
        """(year, month) of every stored month; months are stored whole."""
        days = await self.session.scalars(
            select(PrayerTime.day).where(PrayerTime.user_id.is_(None))
        )
        return {(day.year, day.month) for day in days}

    async def replace(self, days: Sequence[TableDay]) -> None:
        """Store the days in place of what was stored for them."""
        await self.session.execute(
            delete(PrayerTime).where(
                PrayerTime.day.in_([day.day for day in days]), PrayerTime.user_id.is_(None)
            )
        )
        self.session.add_all(PrayerTime(**asdict(day)) for day in days)
        await self.session.flush()
