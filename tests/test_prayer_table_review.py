"""Review of F-60: a failure while loading the timetable is made up for on the same day."""

from collections.abc import AsyncIterator, Iterator, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.session import create_engine, create_session_factory
from app.prayer.shuroiulamo import TableDay
from app.services.clock import FixedClock
from app.services.prayer.loader import PrayerTableLoader
from app.services.prayer.repository import PrayerTableRepository

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = (ROOT / "tests" / "fixtures" / "namaz_2026_12.html").read_text(encoding="utf-8")
# 30 December 2026, noon in Dushanbe.
NOW = datetime(2026, 12, 30, 7, 0, tzinfo=UTC)
MINUTE = 60
HOUR = 60 * MINUTE
DAY = 24 * HOUR
# November 2025 to February 2027.
MONTHS_ASKED = 16

Factory = async_sessionmaker[AsyncSession]
Month = tuple[int, int]


@pytest.fixture
def migrated(database_url: str) -> Iterator[str]:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(config, "head")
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


class DayIsOver(Exception):
    pass


class World:
    """The site and the time: a pause passes at once, `trouble` ends after `ends_after` seconds."""

    def __init__(self, trouble: httpx.Response | None = None, ends_after: float = 0) -> None:
        self.trouble = trouble
        self.ends_after = ends_after
        self.pauses: list[float] = []
        self.asked: list[Month] = []

    @property
    def elapsed(self) -> float:
        return sum(self.waits)

    @property
    def waits(self) -> list[float]:
        """The pauses that are not the ones between two requests."""
        return [pause for pause in self.pauses if pause >= MINUTE]

    async def sleep(self, seconds: float) -> None:
        self.pauses.append(seconds)
        if self.elapsed >= DAY:
            raise DayIsOver

    def __call__(self, request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode())
        month = (int(form["fyear"][0]), int(form["fmonth"][0]))
        self.asked.append(month)
        if self.elapsed < self.ends_after:
            if self.trouble is None:
                raise httpx.ConnectError("no route", request=request)
            return httpx.Response(self.trouble.status_code, content=self.trouble.content)
        return httpx.Response(200, text=SAMPLE if month == (2026, 12) else "no")

    def loader(self, factory: Factory, at: datetime = NOW) -> PrayerTableLoader:
        return PrayerTableLoader(
            factory, transport=httpx.MockTransport(self), clock=FixedClock(at), sleep=self.sleep
        )


async def is_stored(factory: Factory, day: date = date(2026, 12, 30)) -> bool:
    async with factory() as session:
        return await PrayerTableRepository(session).get(day) is not None


@pytest.mark.parametrize(
    "trouble",
    [
        None,
        httpx.Response(503, text="unavailable"),
        httpx.Response(200, text="<html><body>Технические работы</body></html>"),
    ],
    ids=["no connection", "503", "maintenance page"],
)
async def test_site_away_at_the_start_is_asked_again_soon(
    session_factory: Factory, trouble: httpx.Response | None
) -> None:
    world = World(trouble, ends_after=5 * MINUTE)

    assert await world.loader(session_factory).load() == 1

    assert await is_stored(session_factory)
    assert 10 * MINUTE <= world.elapsed <= 30 * MINUTE


async def test_outage_of_some_hours_does_not_cost_the_day(session_factory: Factory) -> None:
    world = World(ends_after=5 * HOUR)

    await world.loader(session_factory).load()

    assert await is_stored(session_factory)


async def test_only_what_failed_is_asked_again(session_factory: Factory) -> None:
    world = World()
    normal = world.__call__
    failed: list[Month] = []

    def once(request: httpx.Request) -> httpx.Response:
        answer = normal(request)
        if world.asked[-1] == (2026, 12) and not failed:
            failed.append(world.asked[-1])
            return httpx.Response(500)
        return answer

    loader = PrayerTableLoader(
        session_factory,
        transport=httpx.MockTransport(once),
        clock=FixedClock(NOW),
        sleep=world.sleep,
    )
    await loader.load()

    assert len(world.asked) == MONTHS_ASKED + 1
    assert world.asked[-1] == (2026, 12)
    assert await is_stored(session_factory)


async def test_site_away_all_day_is_asked_a_few_times_and_again_next_day(
    session_factory: Factory,
) -> None:
    world = World(ends_after=10 * DAY)

    with pytest.raises(DayIsOver):
        await world.loader(session_factory).run()

    # The daily check is not put off by the attempts in between, and they are few.
    assert world.elapsed == DAY
    assert max(world.waits) <= 12 * HOUR
    assert 2 * MONTHS_ASKED <= len(world.asked) <= 10 * MONTHS_ASKED


async def test_requests_are_a_second_apart_and_no_is_not_asked_again(
    session_factory: Factory,
) -> None:
    world = World()

    await world.loader(session_factory).load()

    assert len(world.asked) == MONTHS_ASKED
    assert world.pauses == [1.0] * (MONTHS_ASKED - 1)


async def test_month_not_written_does_not_stop_the_others(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    replace = PrayerTableRepository.replace
    asked_at_failure: list[int] = []
    world = World()

    async def failing_once(self: PrayerTableRepository, days: Sequence[TableDay]) -> None:
        if not asked_at_failure:
            asked_at_failure.append(len(world.asked))
            raise ConnectionRefusedError("database is away")
        await replace(self, days)

    monkeypatch.setattr(PrayerTableRepository, "replace", failing_once)

    assert await world.loader(session_factory).load() == 1

    # The rest of the months were asked for in the same pass, the failed one a little later.
    assert asked_at_failure[0] < MONTHS_ASKED
    assert len(set(world.asked[:MONTHS_ASKED])) == MONTHS_ASKED
    assert world.asked[MONTHS_ASKED:] == [(2026, 12)]
    assert await is_stored(session_factory)


async def test_database_away_at_the_start_is_tried_again_soon(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    months = PrayerTableRepository.months
    failures: list[int] = []

    async def failing_once(self: PrayerTableRepository) -> set[Month]:
        if not failures:
            failures.append(1)
            raise ConnectionRefusedError("database is away")
        return await months(self)

    monkeypatch.setattr(PrayerTableRepository, "months", failing_once)
    world = World()

    await world.loader(session_factory).load()

    assert await is_stored(session_factory)
    assert world.elapsed <= 30 * MINUTE


async def test_today_is_the_day_in_dushanbe(session_factory: Factory) -> None:
    world = World()

    # 00:30 on 1 January 2027 in Dushanbe.
    await world.loader(session_factory, at=datetime(2026, 12, 31, 19, 30, tzinfo=UTC)).load()

    assert max(world.asked) == (2027, 3)
    assert min(world.asked) == (2025, 12)
