"""The places whose times come from the official table. Other places are calculated (F-61)."""

from dataclasses import dataclass

from app.config import PRAYER_TABLE_TIMEZONE


@dataclass(frozen=True)
class Place:
    key: str
    name: str
    timezone: str
    # Minutes added to the times of Dushanbe, as the page of the timetable names them.
    table_shift_minutes: int


PLACES = {
    place.key: place
    for place in (
        Place("dushanbe", "Душанбе", PRAYER_TABLE_TIMEZONE, 0),
        Place("khujand", "Худжанд", PRAYER_TABLE_TIMEZONE, -3),
        Place("bokhtar", "Бохтар", PRAYER_TABLE_TIMEZONE, 4),
        Place("kulob", "Куляб", PRAYER_TABLE_TIMEZONE, -4),
        Place("khorugh", "Хорог", PRAYER_TABLE_TIMEZONE, -11),  # noqa: RUF001
    )
}
