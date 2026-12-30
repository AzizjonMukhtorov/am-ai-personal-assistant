"""The timetable of the Islamic centre of Tajikistan, https://shuroiulamo.tj/tj/namaz.

The page shows one month, filled by `POST /tj/namaz/ntime`: table rows, or `no` for a month
that is not published. This is no documented API, so an answer is taken only whole: every
day of the month, the times in order and within the limits of Dushanbe (ADR-042). Only the
month and the year are sent.
"""

import calendar
import re
from dataclasses import dataclass
from datetime import date, time
from html.parser import HTMLParser

import httpx

from app.config import PRAYER_ANSWER_MAX_BYTES

URL = "https://shuroiulamo.tj/tj/namaz/ntime"
NOT_PUBLISHED = "no"
# Weekday, date, hijri date, then six intervals "HH:MM - HH:MM".
COLUMNS = 9
INTERVAL = re.compile(r"(\d\d):(\d\d)\s*-\s*(\d\d):(\d\d)")

# Earliest and latest a time can be in Dushanbe, with room to spare.
LIMITS = {
    "fajr": (time(2, 30), time(6, 40)),
    "sunrise": (time(4, 0), time(8, 15)),
    "zuhr": (time(11, 30), time(13, 30)),
    "asr": (time(14, 0), time(19, 0)),
    "makruh": (time(15, 30), time(20, 30)),
    "sunset": (time(16, 0), time(21, 0)),
    "maghrib": (time(16, 0), time(21, 0)),
    "maghrib_end": (time(16, 30), time(21, 30)),
    "isha": (time(17, 30), time(22, 30)),
}


class TableError(Exception):
    """The site gave no month that can be trusted."""


@dataclass(frozen=True)
class TableDay:
    """One day of the table, as clocks in Dushanbe show it."""

    day: date
    fajr: time
    sunrise: time
    zuhr: time
    asr: time
    makruh: time
    sunset: time
    maghrib: time
    maghrib_end: time
    isha: time


class _Rows(HTMLParser):
    """The texts of the cells, row by row. Nothing else of the answer is looked at."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self.rows.append([])
        elif tag == "td" and self.rows:
            self._cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "td" and self._cell is not None:
            self.rows[-1].append("".join(self._cell).strip())
            self._cell = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)


def _interval(cell: str) -> tuple[time, time]:
    match = INTERVAL.fullmatch(cell)
    if match is None:
        raise TableError("a cell is not an interval of time")
    hour, minute, end_hour, end_minute = map(int, match.groups())
    try:
        return time(hour, minute), time(end_hour, end_minute)
    except ValueError:
        raise TableError("no such time") from None


def _day(cells: list[str], day: date) -> TableDay:
    if len(cells) != COLUMNS or cells[1] != f"{day:%d.%m.%Y}":
        raise TableError("a row is not the next day of the month")
    night, noon, afternoon, disliked, evening, late = map(_interval, cells[3:])
    row = TableDay(
        day=day,
        fajr=night[0],
        sunrise=night[1],
        zuhr=noon[0],
        asr=afternoon[0],
        makruh=disliked[0],
        sunset=disliked[1],
        maghrib=evening[0],
        maghrib_end=evening[1],
        isha=late[0],
    )
    for name, (earliest, latest) in LIMITS.items():
        if not earliest <= getattr(row, name) <= latest:
            raise TableError(f"{name} is out of limits")
    # Maghrib is not compared with sunset: the official table has them a minute apart either way.
    if not (
        row.fajr < row.sunrise < row.zuhr < row.asr <= row.makruh < row.sunset
        and row.makruh < row.maghrib < row.maghrib_end < row.isha
    ):
        raise TableError("the times are out of order")
    return row


def parse_month(html: str, year: int, month: int) -> list[TableDay]:
    """All days of the month, or `TableError`."""
    parser = _Rows()
    parser.feed(html)
    parser.close()
    length = calendar.monthrange(year, month)[1]
    if len(parser.rows) != length:
        raise TableError("not every day of the month is there")
    return [_day(cells, date(year, month, n)) for n, cells in enumerate(parser.rows, start=1)]


async def fetch_month(http: httpx.AsyncClient, year: int, month: int) -> list[TableDay] | None:
    """The month from the site; None if it is not published yet."""
    http.cookies.clear()  # the site sets session cookies, they are not sent back
    form = {"fmonth": f"{month:02d}", "fyear": str(year), "fday": "0"}
    body = bytearray()
    try:
        async with http.stream("POST", URL, data=form) as response:
            if response.status_code != httpx.codes.OK:
                raise TableError(f"HTTP {response.status_code}")
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > PRAYER_ANSWER_MAX_BYTES:
                    raise TableError("the answer is too large")
    except httpx.HTTPError as error:
        raise TableError(f"no answer: {type(error).__name__}") from None
    text = body.decode("utf-8", errors="replace")
    if text.strip() == NOT_PUBLISHED:
        return None
    return parse_month(text, year, month)
