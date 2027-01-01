"""Sent reminders of the prayers, always limited to one user."""

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PrayerReminder


@dataclass(frozen=True)
class SentReminder:
    message_id: int | None  # of the first reminder
    second: bool  # the second is sent too, or the one message stood for both


class PrayerReminderRepository:
    def __init__(self, session: AsyncSession, user_id: int) -> None:
        self._session = session
        self._user_id = user_id

    async def sent(self, first: date, last: date) -> dict[tuple[date, str], SentReminder]:
        """What was sent for the days from `first` to `last`, by (day, prayer)."""
        found = await self._session.execute(
            select(
                PrayerReminder.day,
                PrayerReminder.prayer,
                PrayerReminder.message_id,
                PrayerReminder.second_sent_at,
            ).where(
                PrayerReminder.user_id == self._user_id, PrayerReminder.day.between(first, last)
            )
        )
        return {
            (day, prayer): SentReminder(message_id, second is not None)
            for day, prayer, message_id, second in found
        }

    async def claim(self, day: date, prayer: str, at: datetime, *, both: bool = False) -> bool:
        """Note the first reminder as sent; False if it is already.

        `both`: the message stands for the second one too. Another run that claims it at the
        same moment waits for this transaction to end.
        """
        added = await self._session.scalar(
            insert(PrayerReminder)
            .values(
                user_id=self._user_id,
                day=day,
                prayer=prayer,
                sent_at=at,
                second_sent_at=at if both else None,
            )
            .on_conflict_do_nothing()
            .returning(PrayerReminder.prayer)
        )
        return added is not None

    async def claim_second(self, day: date, prayer: str, at: datetime) -> bool:
        """Note the second reminder as sent; False if it is already, as in `claim`."""
        noted = await self._session.scalar(
            update(PrayerReminder)
            .where(
                PrayerReminder.user_id == self._user_id,
                PrayerReminder.day == day,
                PrayerReminder.prayer == prayer,
                PrayerReminder.second_sent_at.is_(None),
            )
            .values(second_sent_at=at)
            .returning(PrayerReminder.prayer)
        )
        return noted is not None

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
