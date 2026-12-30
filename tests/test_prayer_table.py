"""F-60: the official prayer timetable — loading, the Tajik cities, last year's stand-in."""

import asyncio
import calendar
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import main
from app.db.session import create_engine, create_session_factory
from app.prayer.shuroiulamo import URL, TableError, parse_month
from app.services.clock import FixedClock
from app.services.prayer.loader import PrayerTableLoader
from app.services.prayer.places import PLACES
from app.services.prayer.times import PrayerDay, prayer_day
from app.services.uow import UnitOfWork
from app.services.users import get_or_create_user

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = (ROOT / "tests" / "fixtures" / "namaz_2026_12.html").read_text(encoding="utf-8")
# 30 December 2026, noon in Dushanbe.
NOW = datetime(2026, 12, 30, 7, 0, tzinfo=UTC)
TIMES = (
    "fajr",
    "sunrise",
    "zuhr",
    "asr",
    "makruh",
    "sunset",
    "maghrib",
    "maghrib_end",
    "isha",
)

Factory = async_sessionmaker[AsyncSession]
Month = tuple[int, int]


def alembic_config(database_url: str) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url)
    return config


@pytest.fixture
def migrated(database_url: str) -> Iterator[str]:
    command.upgrade(alembic_config(database_url), "head")
    yield database_url


@pytest.fixture
async def session_factory(migrated: str) -> AsyncIterator[Factory]:
    engine = create_engine(migrated)
    truncate = text("TRUNCATE users, prayer_times RESTART IDENTITY CASCADE")
    try:
        async with engine.begin() as connection:
            await connection.execute(truncate)
        yield create_session_factory(engine)
        async with engine.begin() as connection:
            await connection.execute(truncate)
    finally:
        await engine.dispose()


def row(day: str, fajr: str = "05:50", **times: str) -> str:
    """One day in the markup of the site."""
    t = {
        "sunrise": "07:20",
        "zuhr": "12:40",
        "asr": "15:20",
        "makruh": "16:55",
        "sunset": "17:15",
        "maghrib": "17:16",
        "maghrib_end": "17:56",
        "isha": "18:46",
    } | times
    cells = [
        "Ҷумъа",
        day,
        "20.06.1448",
        f"{fajr} - {t['sunrise']}",
        f"{t['zuhr']} - 15:19",
        f"{t['asr']} - 16:54",
        f"{t['makruh']} - {t['sunset']}",
        f"{t['maghrib']} - {t['maghrib_end']}",
        f"{t['isha']} - 05:50",
    ]
    inner = "".join(f"\n\t\t\t\t<td>{cell}</td>" for cell in cells)
    return f'\t\t\t<tr class="passed">{inner}\n\t\t\t</tr>\n'


def month_html(year: int, month: int, fajr: str = "05:50") -> str:
    days = calendar.monthrange(year, month)[1]
    return "".join(row(f"{day:02d}.{month:02d}.{year}", fajr) for day in range(1, days + 1))


class Site:
    """The site: publishes the months it was given and notes every request."""

    def __init__(self, months: dict[Month, str] | None = None) -> None:
        self.months = dict(months or {})
        self.requests: list[httpx.Request] = []
        self.fail: Callable[[httpx.Request], httpx.Response] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail is not None:
            return self.fail(request)
        form = parse_qs(request.content.decode())
        key = (int(form["fyear"][0]), int(form["fmonth"][0]))
        return httpx.Response(
            200,
            text=self.months.get(key, "no"),
            headers={"set-cookie": "ci_session=abc; path=/"},
        )

    def asked(self) -> list[Month]:
        forms = [parse_qs(r.content.decode()) for r in self.requests]
        return [(int(f["fyear"][0]), int(f["fmonth"][0])) for f in forms]


async def no_sleep(_: float) -> None:
    return None


def loader(factory: Factory, site: Site, at: datetime = NOW) -> PrayerTableLoader:
    return PrayerTableLoader(
        factory, transport=httpx.MockTransport(site), clock=FixedClock(at), sleep=no_sleep
    )


async def times_of(factory: Factory, on: date, place: str = "dushanbe") -> PrayerDay | None:
    async with factory() as session:
        user = await get_or_create_user(session, telegram_id=424242)
        await session.commit()
    async with UnitOfWork(factory, user.id) as uow:
        return await prayer_day(uow, PLACES[place], on)


def local(day: PrayerDay, name: str) -> str:
    """The time as a clock in Tajikistan (UTC+5) shows it."""
    moment: datetime = getattr(day, name)
    assert moment.utcoffset() == timedelta(0)
    shown = moment + timedelta(hours=5)
    assert shown.date() == day.on
    return f"{shown:%H:%M}"


# --- the answer of the site ---------------------------------------------------------------------


def test_real_answer_is_read() -> None:
    days = parse_month(SAMPLE, 2026, 12)

    assert [d.day for d in days] == [date(2026, 12, n) for n in range(1, 32)]
    day = days[29]
    assert {name: f"{getattr(day, name):%H:%M}" for name in TIMES} == {
        "fajr": "06:06",
        "sunrise": "07:40",
        "zuhr": "12:40",
        "asr": "15:23",
        "makruh": "16:59",
        "sunset": "17:19",
        "maghrib": "17:20",
        "maghrib_end": "18:00",
        "isha": "18:50",
    }


def test_a_minute_of_overlap_in_the_official_table_is_accepted() -> None:
    # 28 February 2026 on the site: Maghrib 18:25, the sunset interval ends at 18:26.
    html = month_html(2026, 12).replace("17:16 - 17:56", "17:14 - 17:56")

    assert len(parse_month(html, 2026, 12)) == 31


GOOD = month_html(2026, 12)
FIRST = row("01.12.2026")


@pytest.mark.parametrize(
    "html",
    [
        "",
        "<html><body>Технические работы</body></html>",
        GOOD.replace(FIRST, ""),  # a day is missing
        GOOD + row("31.12.2026"),  # a day too many
        GOOD.replace("05.12.2026", "04.12.2026"),
        month_html(2026, 11),  # another month
        month_html(2025, 12),  # another year
        GOOD.replace(FIRST, row("01.12.2026", sunrise="05:40")),  # order
        GOOD.replace(FIRST, row("01.12.2026", fajr="01:10")),  # limits
        GOOD.replace(FIRST, row("01.12.2026", isha="23:50")),
        GOOD.replace(FIRST, row("01.12.2026", asr="25:00")),
        GOOD.replace(FIRST, row("01.12.2026", maghrib="—")),
        GOOD.replace("<td>Ҷумъа</td>", "", 1),  # a column is missing
    ],
)
def test_bad_markup_is_refused(html: str) -> None:
    with pytest.raises(TableError):
        parse_month(html, 2026, 12)


# --- loading ------------------------------------------------------------------------------------


async def test_month_from_the_site_is_stored(session_factory: Factory) -> None:
    await loader(session_factory, Site({(2026, 12): SAMPLE})).load()

    day = await times_of(session_factory, date(2026, 12, 30))

    assert day is not None
    assert day.on == date(2026, 12, 30)
    assert not day.preliminary
    assert [local(day, name) for name in TIMES] == [
        "06:06",
        "07:40",
        "12:40",
        "15:23",
        "16:59",
        "17:19",
        "17:20",
        "18:00",
        "18:50",
    ]


async def test_only_month_and_year_go_to_the_site(session_factory: Factory) -> None:
    site = Site({(2026, 12): SAMPLE})

    await loader(session_factory, site).load()

    assert site.requests
    for request in site.requests:
        assert (request.method, str(request.url)) == ("POST", URL)
        form = parse_qs(request.content.decode())
        assert set(form) == {"fmonth", "fyear", "fday"}
        assert form["fday"] == ["0"]
        assert len(form["fmonth"][0]) == 2  # the site knows "01", not "1"
        assert "cookie" not in request.headers  # nor what it gave us before
        assert "authorization" not in request.headers


async def test_months_around_today_and_a_year_back_are_asked(session_factory: Factory) -> None:
    site = Site()

    await loader(session_factory, site).load()

    before = [(2025, month) for month in range(11, 13)]
    year = [(2026, month) for month in range(1, 13)]
    ahead = [(2027, 1), (2027, 2)]
    assert sorted(site.asked()) == sorted(before + year + ahead)


async def test_stored_history_is_not_asked_again(session_factory: Factory) -> None:
    published = {(2025, m): month_html(2025, m) for m in (11, 12)}
    published |= {(2026, m): month_html(2026, m) for m in range(1, 13)}
    await loader(session_factory, Site(published)).load()
    site = Site(published)

    await loader(session_factory, site, at=NOW + timedelta(days=1)).load()

    # The current month may be corrected, the next ones may have appeared.
    assert sorted(site.asked()) == [(2026, 12), (2027, 1), (2027, 2)]


async def test_new_and_corrected_months_are_taken(session_factory: Factory) -> None:
    site = Site({(2026, 12): month_html(2026, 12)})
    await loader(session_factory, site).load()
    site.months[(2026, 12)] = month_html(2026, 12, fajr="05:58")
    site.months[(2027, 1)] = month_html(2027, 1, fajr="05:59")

    await loader(session_factory, site).load()

    corrected = await times_of(session_factory, date(2026, 12, 15))
    new = await times_of(session_factory, date(2027, 1, 15))
    assert corrected is not None and local(corrected, "fajr") == "05:58"
    assert new is not None and local(new, "fajr") == "05:59" and not new.preliminary


def refused(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("no route", request=request)


@pytest.mark.parametrize(
    "answer",
    [
        lambda _: httpx.Response(200, text="no"),
        refused,
        lambda _: httpx.Response(500, text=month_html(2026, 12, fajr="05:30")),
        lambda _: httpx.Response(302, headers={"location": "https://example.com/"}),
        lambda _: httpx.Response(200, text=month_html(2026, 12, fajr="05:30")[:900]),
        lambda _: httpx.Response(200, text="<p>error</p>"),
        lambda _: httpx.Response(200, text=month_html(2026, 12) + " " * 1_000_000),
    ],
    ids=["no", "no connection", "500", "redirect", "cut off", "other page", "huge"],
)
async def test_failure_keeps_what_is_stored(
    session_factory: Factory, answer: Callable[[httpx.Request], httpx.Response]
) -> None:
    await loader(session_factory, Site({(2026, 12): SAMPLE})).load()
    site = Site()
    site.fail = answer

    await loader(session_factory, site).load()

    assert (2026, 12) in site.asked()
    day = await times_of(session_factory, date(2026, 12, 30))
    assert day is not None and local(day, "fajr") == "06:06" and not day.preliminary


async def test_one_bad_month_does_not_stop_the_others(session_factory: Factory) -> None:
    site = Site({(2026, 12): "<p>error</p>", (2027, 1): month_html(2027, 1)})

    await loader(session_factory, site).load()

    assert await times_of(session_factory, date(2027, 1, 15)) is not None
    assert await times_of(session_factory, date(2026, 12, 15)) is None


# --- without the month --------------------------------------------------------------------------


async def test_last_year_stands_in_as_preliminary(session_factory: Factory) -> None:
    site = Site({(2026, 1): month_html(2026, 1, fajr="06:05")})
    await loader(session_factory, site).load()

    day = await times_of(session_factory, date(2027, 1, 15))

    assert day is not None
    assert day.preliminary
    assert day.on == date(2027, 1, 15)
    assert local(day, "fajr") == "06:05"  # on the asked day, not a year ago


async def test_29_february_takes_the_28th(session_factory: Factory) -> None:
    html = month_html(2027, 2).replace(row("28.02.2027"), row("28.02.2027", fajr="05:31"))
    await loader(
        session_factory, Site({(2027, 2): html}), at=datetime(2027, 3, 1, tzinfo=UTC)
    ).load()

    day = await times_of(session_factory, date(2028, 2, 29))

    assert day is not None
    assert (day.on, day.preliminary, local(day, "fajr")) == (date(2028, 2, 29), True, "05:31")


async def test_without_both_years_there_is_no_time(session_factory: Factory) -> None:
    await loader(session_factory, Site({(2026, 12): SAMPLE})).load()

    assert await times_of(session_factory, date(2028, 12, 30)) is None


# --- the Tajik cities ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("place", "name", "fajr", "isha"),
    [
        ("dushanbe", "Душанбе", "06:06", "18:50"),
        ("khorugh", "Хорог", "05:55", "18:39"),  # noqa: RUF001
        ("khujand", "Худжанд", "06:03", "18:47"),
        ("kulob", "Куляб", "06:02", "18:46"),
        ("bokhtar", "Бохтар", "06:10", "18:54"),
    ],
)
async def test_city_shift(
    session_factory: Factory, place: str, name: str, fajr: str, isha: str
) -> None:
    await loader(session_factory, Site({(2026, 12): SAMPLE})).load()

    day = await times_of(session_factory, date(2026, 12, 30), place)

    assert PLACES[place].name == name
    assert day is not None
    assert (local(day, "fajr"), local(day, "isha")) == (fajr, isha)


# --- once a day ---------------------------------------------------------------------------------


class Enough(Exception):
    pass


async def test_site_is_checked_once_a_day_and_a_failure_does_not_stop_it(
    session_factory: Factory,
) -> None:
    pauses: list[float] = []
    loads: list[int] = []

    async def sleep(seconds: float) -> None:
        pauses.append(seconds)
        if len(pauses) == 3:
            raise Enough

    class Failing(PrayerTableLoader):
        async def load(self) -> int:
            loads.append(1)
            if len(loads) == 1:
                raise RuntimeError("database is away")
            return 0

    with pytest.raises(Enough):
        await Failing(session_factory, sleep=sleep).run()

    assert len(loads) == 3
    assert pauses == [24 * 60 * 60] * 3


@pytest.mark.parametrize("mode", ["polling", "webhook"])
async def test_application_runs_the_loader(monkeypatch: pytest.MonkeyPatch, mode: Any) -> None:
    started: list[str] = []

    class Loader:
        async def run(self) -> None:
            started.append("loader")
            await asyncio.Event().wait()

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def serve(*_: Any, **__: Any) -> None:
        await asyncio.sleep(0)
        assert started == ["loader"]
        started.append("served")

    async def close(components: Any) -> None:
        components.prayer_task.cancel()

    components = SimpleNamespace(bot=None, prayer=Loader(), prayer_task=None)
    monkeypatch.setattr(main, "build", lambda _: components)
    monkeypatch.setattr(main, "close", close)
    for name in ("set_command_menu", "start_scheduler", "start_webhook"):
        monkeypatch.setattr(main, name, nothing)
    monkeypatch.setattr(main, "create_web_app", lambda *_: None)
    monkeypatch.setattr(main, "run_polling", serve)
    monkeypatch.setattr(main.uvicorn, "Server", lambda _: SimpleNamespace(serve=serve))
    monkeypatch.setattr(main.uvicorn, "Config", lambda *_, **__: None)
    settings: Any = SimpleNamespace(log_level="INFO")

    await main.run(mode, settings)

    assert started == ["loader", "served"]


async def test_close_stops_the_loader() -> None:
    async def forever() -> None:
        await asyncio.Event().wait()

    async def nothing() -> None:
        return None

    task = asyncio.create_task(forever())
    components: Any = SimpleNamespace(
        scheduler=None,
        sync_task=None,
        prayer_task=task,
        bot=SimpleNamespace(session=SimpleNamespace(close=nothing)),
        http=SimpleNamespace(aclose=nothing),
        engine=SimpleNamespace(dispose=nothing),
    )

    await main.close(components)

    assert task.cancelled()


# --- schema -------------------------------------------------------------------------------------


def tables(database_url: str) -> set[str]:
    async def read() -> set[str]:
        engine = create_async_engine(database_url)
        try:
            async with engine.connect() as connection:
                return set(await connection.run_sync(lambda c: inspect(c).get_table_names()))
        finally:
            await engine.dispose()

    return asyncio.run(read())


def test_migration_creates_and_drops_the_timetable(database_url: str) -> None:
    config = alembic_config(database_url)

    command.upgrade(config, "head")
    assert "prayer_times" in tables(database_url)

    command.downgrade(config, "0009")
    assert "prayer_times" not in tables(database_url)

    command.upgrade(config, "head")
    assert "prayer_times" in tables(database_url)
