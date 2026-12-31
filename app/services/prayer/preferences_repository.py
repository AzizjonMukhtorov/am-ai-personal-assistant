"""Prayer settings queries, always limited to one user."""

from collections.abc import Sequence
from datetime import date, time

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PrayerCorrection, PrayerJamaat, PrayerPause, PrayerPlace


class PrayerSettingsRepository:
    def __init__(self, session: AsyncSession, user_id: int) -> None:
        self._session = session
        self._user_id = user_id

    async def place(self, place_id: int) -> PrayerPlace | None:
        return await self._session.scalar(
            select(PrayerPlace).where(
                PrayerPlace.id == place_id, PrayerPlace.user_id == self._user_id
            )
        )

    async def places(self) -> Sequence[PrayerPlace]:
        found = await self._session.scalars(
            select(PrayerPlace).where(PrayerPlace.user_id == self._user_id)
        )
        return found.all()

    async def add_place(self, latitude: float, longitude: float) -> PrayerPlace:
        place = PrayerPlace(user_id=self._user_id, latitude=latitude, longitude=longitude)
        self._session.add(place)
        await self._session.flush()
        return place

    async def jamaat(self, place: str) -> dict[str, PrayerJamaat]:
        found = await self._session.scalars(
            select(PrayerJamaat).where(
                PrayerJamaat.user_id == self._user_id, PrayerJamaat.place == place
            )
        )
        return {row.prayer: row for row in found}

    async def set_jamaat(
        self, place: str, prayer: str, *, offset: int | None = None, at: time | None = None
    ) -> None:
        await self._session.merge(
            PrayerJamaat(
                user_id=self._user_id,
                place=place,
                prayer=prayer,
                offset_minutes=offset,
                at_time=at,
            )
        )
        await self._session.flush()

    async def corrections(self, place: str) -> dict[str, int]:
        found = await self._session.scalars(
            select(PrayerCorrection).where(
                PrayerCorrection.user_id == self._user_id, PrayerCorrection.place == place
            )
        )
        return {row.prayer: row.minutes for row in found}

    async def set_correction(self, place: str, prayer: str, minutes: int) -> None:
        await self._session.merge(
            PrayerCorrection(user_id=self._user_id, place=place, prayer=prayer, minutes=minutes)
        )
        await self._session.flush()

    async def open_pauses(self, day: date) -> Sequence[PrayerPause]:
        """The pauses not over by the day, the one that ends last first.

        One may begin later: a pause begun after midnight is of tomorrow further west.
        """
        found = await self._session.scalars(
            select(PrayerPause)
            .where(PrayerPause.user_id == self._user_id, PrayerPause.to_day >= day)
            .order_by(PrayerPause.to_day.desc())
        )
        return found.all()

    async def pauses(self, first: date, last: date) -> Sequence[PrayerPause]:
        """The pauses that have a day between the two."""
        found = await self._session.scalars(
            select(PrayerPause).where(
                PrayerPause.user_id == self._user_id,
                PrayerPause.from_day <= last,
                PrayerPause.to_day >= first,
            )
        )
        return found.all()

    async def add_pause(self, first: date, last: date) -> None:
        self._session.add(PrayerPause(user_id=self._user_id, from_day=first, to_day=last))
        await self._session.flush()

    async def delete_pause(self, pause: PrayerPause) -> None:
        await self._session.delete(pause)
        await self._session.flush()
