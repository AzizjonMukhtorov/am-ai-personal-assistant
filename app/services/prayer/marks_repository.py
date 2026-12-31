"""Marks of the prayers, always limited to one user."""

from collections.abc import Sequence
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PrayerMark


class PrayerMarkRepository:
    def __init__(self, session: AsyncSession, user_id: int) -> None:
        self._session = session
        self._user_id = user_id

    async def get(self, day: date, prayer: str) -> PrayerMark | None:
        return await self._session.get(PrayerMark, (self._user_id, day, prayer))

    async def between(self, first: date, last: date) -> Sequence[PrayerMark]:
        """The marks of the days from `first` to `last`, both included."""
        found = await self._session.scalars(
            select(PrayerMark).where(
                PrayerMark.user_id == self._user_id, PrayerMark.day.between(first, last)
            )
        )
        return found.all()

    async def days_with(self, number: int, first: date, last: date) -> set[date]:
        """The days between the two that have this many prayers marked."""
        found = await self._session.scalars(
            select(PrayerMark.day)
            .where(PrayerMark.user_id == self._user_id, PrayerMark.day.between(first, last))
            .group_by(PrayerMark.day)
            .having(func.count() == number)
        )
        return set(found.all())

    async def add(self, mark: PrayerMark) -> None:
        mark.user_id = self._user_id
        self._session.add(mark)
        await self._session.flush()

    async def delete(self, mark: PrayerMark) -> None:
        await self._session.delete(mark)
        await self._session.flush()
