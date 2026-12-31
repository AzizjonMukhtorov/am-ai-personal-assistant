"""The places of the specification, 3.12.

The times of the cities of Tajikistan come from the official table, the times of every other
place are calculated from the sun.
"""

from dataclasses import dataclass, field
from typing import Literal

from app.config import PRAYER_TABLE_TIMEZONE

Method = Literal["mwl", "umm_al_qura"]
# The key of a point of the owner is this and its ID.
GEO_PREFIX = "geo"


@dataclass(frozen=True)
class Place:
    key: str
    name: str
    timezone: str
    # Minutes added to the times of Dushanbe, as the page of the timetable names them.
    # None: the place is not in the table and its times are calculated.
    table_shift_minutes: int | None = None
    # Degrees, north and east are positive. Not shown: a geolocation must not be logged.
    latitude: float | None = field(default=None, repr=False, kw_only=True)
    longitude: float | None = field(default=None, repr=False, kw_only=True)
    method: Method = field(default="mwl", kw_only=True)


def _city(
    key: str,
    name: str,
    timezone: str,
    latitude: float,
    longitude: float,
    method: Method = "mwl",
) -> Place:
    return Place(key, name, timezone, latitude=latitude, longitude=longitude, method=method)


PLACES = {
    place.key: place
    for place in (
        Place("dushanbe", "Душанбе", PRAYER_TABLE_TIMEZONE, 0),
        Place("khujand", "Худжанд", PRAYER_TABLE_TIMEZONE, -3),
        Place("bokhtar", "Бохтар", PRAYER_TABLE_TIMEZONE, 4),
        Place("kulob", "Куляб", PRAYER_TABLE_TIMEZONE, -4),
        Place("khorugh", "Хорог", PRAYER_TABLE_TIMEZONE, -11),  # noqa: RUF001
        _city("tashkent", "Ташкент", "Asia/Tashkent", 41.2995, 69.2401),
        _city("almaty", "Алматы", "Asia/Almaty", 43.2389, 76.8897),
        _city("dubai", "Дубай", "Asia/Dubai", 25.2048, 55.2708),
        _city("istanbul", "Стамбул", "Europe/Istanbul", 41.0082, 28.9784),
        _city("moscow", "Москва", "Europe/Moscow", 55.7558, 37.6173),
        _city("mecca", "Мекка", "Asia/Riyadh", 21.4225, 39.8262, "umm_al_qura"),
        _city("medina", "Медина", "Asia/Riyadh", 24.4672, 39.6112, "umm_al_qura"),
    )
}
