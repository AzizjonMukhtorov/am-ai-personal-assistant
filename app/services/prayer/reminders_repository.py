"""Sent reminders of the prayers, always limited to one user."""

from datetime import date, datetime

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PrayerReminder


class PrayerReminderRepository:
    def __init__(self, session: AsyncSession, user_id: int) -> None:
        self._session = session
        self._user_id = user_id

    async def sent(self, first: date, last: date) -> set[tuple[date, str]]:
        """(day, prayer) of the reminders sent for the days from `first` to `last`."""
        found = await self._session.execute(
            select(PrayerReminder.day, PrayerReminder.prayer).where(
                PrayerReminder.user_id == self._user_id, PrayerReminder.day.between(first, last)
            )
        )
        return {(day, prayer) for day, prayer in found}

    async def claim(self, day: date, prayer: str, at: datetime) -> bool:
        """Note the reminder as sent; False if it is already.

        Another run that claims it at the same moment waits for this transaction to end.
        """
        added = await self._session.scalar(
            insert(PrayerReminder)
            .values(user_id=self._user_id, day=day, prayer=prayer, sent_at=at)
            .on_conflict_do_nothing()
            .returning(PrayerReminder.prayer)
        )
        return added is not None

    async def set_message(self, day: date, prayer: str, message_id: int) -> None:
        await self._session.execute(
            update(PrayerReminder)
            .where(
                PrayerReminder.user_id == self._user_id,
                PrayerReminder.day == day,
                PrayerReminder.prayer == prayer,
            )
            .values(message_id=message_id)
        )
