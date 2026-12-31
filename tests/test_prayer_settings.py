"""F-62: the settings of the prayers — switching on, place, jamaat, corrections, reminders, pause.

The service is tested with a fixed clock: 30 December 2026, a Wednesday, noon in Dushanbe.
The handlers use the real clock, so their timetable rows are made around today.
"""

import asyncio
import io
import logging
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from aiogram.methods import AnswerCallbackQuery, EditMessageText
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

from app.ai.client import AIReply
from app.bot.handlers import prayer as prayer_handlers
from app.bot.handlers import settings as settings_handlers
from app.db.models import DialogMessage, UserSettings
from app.db.session import create_engine, create_session_factory
from app.log import JsonFormatter
from app.main import build, close
from app.prayer.shuroiulamo import TableDay
from app.services.clock import FixedClock
from app.services.context import build_ai_context
from app.services.errors import InvalidInput, JamaatOutOfBounds, NoPrayerTimes, NotFound
from app.services.prayer import preferences
from app.services.uow import UnitOfWork
from app.services.users import get_or_create_user
from tests.test_main import settings
from tests.test_prayer_table import Factory, alembic_config
from tests.test_settings import press, requests
from tests.test_text_message import STRANGER_ID, FakeAI, Harness, callback_data
from tests.test_whitelist import OWNER_ID

DUSHANBE = ZoneInfo("Asia/Dushanbe")
NOW = datetime(2026, 12, 30, 7, 0, tzinfo=UTC)
TODAY = date(2026, 12, 30)
FRIDAY = date(2027, 1, 1)
# Distinctive, so that a leak is seen in any text.
LATITUDE, LONGITUDE = 41.71234, 44.79321
SECRET_PARTS = ("41.71", "44.79")


@pytest.fixture
def migrated(database_url: str) -> Iterator[str]:
    config: Config = alembic_config(database_url)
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


def table_day(day: date, fajr: time = time(6, 6)) -> TableDay:
    return TableDay(
        day=day,
        fajr=fajr,
        sunrise=time(7, 40),
        zuhr=time(12, 31),
        asr=time(15, 23),
        makruh=time(16, 45),
        sunset=time(17, 15),
        maghrib=time(17, 20),
        maghrib_end=time(18, 5),
        isha=time(18, 50),
    )


async def seed(factory: Factory, first: date, days: int = 12) -> None:
    """Rows of the timetable; Fajr of the second and every later even day is a minute later."""
    user_id = await owner(factory)
    async with UnitOfWork(factory, user_id) as uow:
        await uow.prayer_table.replace(
            [table_day(first + timedelta(days=n), time(6, 6 + n % 2)) for n in range(days)]
        )
        await uow.commit()


async def owner(factory: Factory, telegram_id: int = OWNER_ID) -> int:
    async with factory() as session:
        return (await get_or_create_user(session, telegram_id=telegram_id)).id


def uow_of(factory: Factory, user_id: int, at: datetime = NOW) -> UnitOfWork:
    return UnitOfWork(factory, user_id, clock=FixedClock(at))


async def call(factory: Factory, function: Any, *args: Any, at: datetime = NOW) -> Any:
    async with uow_of(factory, await owner(factory), at) as uow:
        result = await function(uow, *args)
        await uow.commit()
    return result


async def view(factory: Factory, at: datetime = NOW) -> preferences.PrayerView:
    return await call(factory, preferences.prayer_view, at=at)


async def times(factory: Factory, on: date = TODAY) -> dict[str, str | None]:
    """The jamaat of a day on the clocks of Dushanbe."""
    moments = await call(factory, preferences.jamaat_times, on)
    return {key: local(moment) for key, moment in moments.items()}


def local(moment: datetime | None, zone: ZoneInfo = DUSHANBE) -> str | None:
    return None if moment is None else f"{moment.astimezone(zone):%H:%M}"


async def stored(factory: Factory, user_id: int | None = None) -> UserSettings:
    user_id = user_id or await owner(factory)
    async with factory() as session:
        found = await session.scalar(select(UserSettings).where(UserSettings.user_id == user_id))
    assert found is not None
    return found


# --- switching on -----------------------------------------------------------------------------


async def test_prayers_are_switched_off_by_default(session_factory: Factory) -> None:
    await seed(session_factory, TODAY)

    found = await view(session_factory)

    assert found.enabled is False
    assert found.enabled_at is None
    assert (found.place_key, found.place_name) == ("dushanbe", "Душанбе")
    assert found.muted == ()
    assert found.paused_until is None
    assert found.zone_to_offer is None
    row = await stored(session_factory)
    assert row.prayer_enabled is False


async def test_the_moment_of_switching_on_is_kept(session_factory: Factory) -> None:
    await call(session_factory, preferences.set_enabled, True)
    await call(session_factory, preferences.set_enabled, True, at=NOW + timedelta(days=1))

    assert (await view(session_factory)).enabled_at == NOW

    await call(session_factory, preferences.set_enabled, False)
    assert (await view(session_factory)).enabled is False
    later = NOW + timedelta(days=3)
    await call(session_factory, preferences.set_enabled, True, at=later)
    assert (await view(session_factory)).enabled_at == later


# --- place ------------------------------------------------------------------------------------


async def test_a_city_offers_its_zone_and_does_not_change_it(session_factory: Factory) -> None:
    await call(session_factory, preferences.set_city, "moscow")

    found = await view(session_factory)

    assert found.place_name == "Москва"
    assert found.zone_to_offer == "Europe/Moscow"
    assert (await stored(session_factory)).timezone == "Asia/Dushanbe"


async def test_a_city_of_the_same_zone_offers_nothing(session_factory: Factory) -> None:
    await call(session_factory, preferences.set_city, "khujand")

    assert (await view(session_factory)).zone_to_offer is None


async def test_unknown_city_is_refused(session_factory: Factory) -> None:
    with pytest.raises(InvalidInput):
        await call(session_factory, preferences.set_city, "atlantis")


async def test_a_geolocation_is_calculated_and_has_no_zone_until_it_is_chosen(
    session_factory: Factory,
) -> None:
    await call(session_factory, preferences.set_location, LATITUDE, LONGITUDE)

    found = await view(session_factory)

    assert found.place_name == "Своя точка"
    assert found.place_timezone is None
    assert found.zone_to_offer is None
    assert found.day is not None and found.day.preliminary is False
    assert (await stored(session_factory)).timezone == "Asia/Dushanbe"


async def test_the_chosen_zone_is_of_the_point_and_of_the_owner(session_factory: Factory) -> None:
    place_id = await call(session_factory, preferences.set_location, LATITUDE, LONGITUDE)

    await call(session_factory, preferences.set_place_zone, place_id, "Europe/Istanbul")

    found = await view(session_factory)
    assert found.place_timezone == "Europe/Istanbul"
    assert found.user_timezone == "Europe/Istanbul"
    assert found.zone_to_offer is None

    await call(session_factory, preferences.set_city, "dushanbe")
    await call(session_factory, preferences.set_location, LATITUDE, LONGITUDE)
    # The owner's zone stays; the zone of the point is remembered and offered.
    assert (await view(session_factory)).place_timezone == "Europe/Istanbul"


async def test_unknown_zone_of_a_point_is_refused(session_factory: Factory) -> None:
    place_id = await call(session_factory, preferences.set_location, LATITUDE, LONGITUDE)

    with pytest.raises(InvalidInput):
        await call(session_factory, preferences.set_place_zone, place_id, "Mars/X")

    assert (await view(session_factory)).place_timezone is None


@pytest.mark.parametrize("point", [(91.0, 0.0), (0.0, 181.0), (float("nan"), 0.0)])
async def test_impossible_coordinates_are_refused(
    session_factory: Factory, point: tuple[float, float]
) -> None:
    with pytest.raises(InvalidInput):
        await call(session_factory, preferences.set_location, *point)


async def test_a_point_of_another_user_is_not_found(session_factory: Factory) -> None:
    place_id = await call(session_factory, preferences.set_location, LATITUDE, LONGITUDE)
    stranger = await owner(session_factory, STRANGER_ID)

    with pytest.raises(NotFound):
        async with uow_of(session_factory, stranger) as uow:
            await preferences.set_place_zone(uow, place_id, "Europe/Istanbul")


async def test_settings_of_one_user_do_not_touch_another(session_factory: Factory) -> None:
    stranger = await owner(session_factory, STRANGER_ID)
    await seed(session_factory, TODAY)

    await call(session_factory, preferences.set_enabled, True)
    await call(session_factory, preferences.set_city, "moscow")
    await call(session_factory, preferences.set_prayer_reminder, "asr", False)
    await call(session_factory, preferences.pause_prayers, 3)

    async with uow_of(session_factory, stranger) as uow:
        theirs = await preferences.prayer_view(uow)
    assert (theirs.enabled, theirs.place_key, theirs.muted, theirs.paused_until) == (
        False,
        "dushanbe",
        (),
        None,
    )


# --- jamaat -----------------------------------------------------------------------------------


async def test_the_jamaat_of_dushanbe_moves_with_the_table(session_factory: Factory) -> None:
    await seed(session_factory, TODAY)

    assert await times(session_factory) == {
        "fajr": "06:30",
        "zuhr": "13:00",
        "juma": "13:00",
        "asr": "15:40",
        "maghrib": "17:20",
        "isha": "19:00",
    }
    tomorrow = await times(session_factory, TODAY + timedelta(days=1))
    assert (tomorrow["fajr"], tomorrow["zuhr"]) == ("06:31", "13:00")


async def test_an_entered_time_becomes_the_offset(session_factory: Factory) -> None:
    await seed(session_factory, TODAY)

    await call(session_factory, preferences.set_jamaat, "fajr", time(6, 40))
    await call(session_factory, preferences.set_jamaat, "zuhr", time(13, 15))

    assert (await times(session_factory))["fajr"] == "06:40"
    tomorrow = await times(session_factory, TODAY + timedelta(days=1))
    # Fajr is a minute later then and the jamaat with it; Zuhr is a fixed time.
    assert (tomorrow["fajr"], tomorrow["zuhr"]) == ("06:41", "13:15")


@pytest.mark.parametrize(
    ("prayer", "at"),
    [
        ("fajr", time(6, 5)),
        ("fajr", time(7, 40)),
        ("zuhr", time(12, 30)),
        ("zuhr", time(15, 23)),
        ("asr", time(17, 15)),
        ("maghrib", time(17, 19)),
        ("maghrib", time(18, 50)),
        ("isha", time(18, 49)),
        ("isha", time(6, 7)),
    ],
)
async def test_a_time_outside_the_prayer_is_refused(
    session_factory: Factory, prayer: str, at: time
) -> None:
    await seed(session_factory, TODAY)
    before = await times(session_factory)

    with pytest.raises(JamaatOutOfBounds):
        await call(session_factory, preferences.set_jamaat, prayer, at)

    assert await times(session_factory) == before


async def test_isha_after_midnight_is_still_isha(session_factory: Factory) -> None:
    await seed(session_factory, TODAY)

    await call(session_factory, preferences.set_jamaat, "isha", time(0, 30))

    assert (await times(session_factory))["isha"] == "00:30"


async def test_juma_is_checked_and_shown_by_the_coming_friday(session_factory: Factory) -> None:
    await seed(session_factory, TODAY)

    await call(session_factory, preferences.set_jamaat, "juma", time(12, 45))

    found = await view(session_factory)
    assert local(found.jamaat["juma"]) == "12:45"
    assert found.jamaat["juma"].astimezone(DUSHANBE).date() == FRIDAY  # type: ignore[union-attr]


async def test_without_times_of_the_day_jamaat_cannot_be_set(session_factory: Factory) -> None:
    with pytest.raises(NoPrayerTimes):
        await call(session_factory, preferences.set_jamaat, "fajr", time(6, 40))


async def test_unknown_prayer_is_refused(session_factory: Factory) -> None:
    await seed(session_factory, TODAY)

    with pytest.raises(InvalidInput):
        await call(session_factory, preferences.set_jamaat, "sunrise", time(8, 0))


async def test_a_new_place_has_no_jamaat_and_the_old_one_keeps_it(
    session_factory: Factory,
) -> None:
    await seed(session_factory, TODAY)
    await call(session_factory, preferences.set_jamaat, "fajr", time(6, 40))

    for move in (
        (preferences.set_city, "khujand"),
        (preferences.set_city, "istanbul"),
        (preferences.set_location, LATITUDE, LONGITUDE),
    ):
        await call(session_factory, *move)
        assert set((await times(session_factory)).values()) == {None}

    await call(session_factory, preferences.set_city, "dushanbe")
    assert (await times(session_factory))["fajr"] == "06:40"


async def test_the_same_point_keeps_its_jamaat_and_a_far_one_has_none(
    session_factory: Factory,
) -> None:
    await call(session_factory, preferences.set_location, LATITUDE, LONGITUDE)
    await call(session_factory, preferences.shift_jamaat, "maghrib", 5)
    mine = (await view(session_factory)).jamaat["maghrib"]
    assert mine is not None

    # A few hundred metres away, as a second fix of the same place would be.
    await call(session_factory, preferences.set_location, LATITUDE + 0.003, LONGITUDE)
    assert (await view(session_factory)).jamaat["maghrib"] is not None

    await call(session_factory, preferences.set_location, LATITUDE + 1, LONGITUDE)
    assert set((await view(session_factory)).jamaat.values()) == {None}


async def test_jamaat_is_shifted_by_minutes_and_removed(session_factory: Factory) -> None:
    await seed(session_factory, TODAY)

    await call(session_factory, preferences.shift_jamaat, "asr", -5)
    assert (await times(session_factory))["asr"] == "15:35"
    with pytest.raises(JamaatOutOfBounds):
        await call(session_factory, preferences.shift_jamaat, "maghrib", -1)

    await call(session_factory, preferences.clear_jamaat, "asr")
    assert (await times(session_factory))["asr"] is None
    # From no jamaat the minutes are counted from the start of the prayer.
    await call(session_factory, preferences.shift_jamaat, "asr", 15)
    assert (await times(session_factory))["asr"] == "15:38"


# --- corrections ------------------------------------------------------------------------------


async def test_a_correction_moves_the_start_and_the_jamaat(session_factory: Factory) -> None:
    await seed(session_factory, TODAY)

    await call(session_factory, preferences.set_correction, "fajr", 3)
    await call(session_factory, preferences.set_correction, "maghrib", -2)

    day = (await view(session_factory)).day
    assert day is not None
    assert (local(day.fajr), local(day.maghrib), local(day.maghrib_end)) == (
        "06:09",
        "17:18",
        "18:03",
    )
    assert local(day.sunrise) == "07:40"
    assert (await times(session_factory))["fajr"] == "06:33"


async def test_corrections_belong_to_the_place(session_factory: Factory) -> None:
    await seed(session_factory, TODAY)
    await call(session_factory, preferences.set_correction, "fajr", 3)

    await call(session_factory, preferences.set_city, "khujand")
    assert (await view(session_factory)).corrections["fajr"] == 0

    await call(session_factory, preferences.set_city, "dushanbe")
    assert (await view(session_factory)).corrections["fajr"] == 3


@pytest.mark.parametrize(("prayer", "minutes"), [("fajr", 31), ("fajr", -31), ("juma", 1)])
async def test_too_large_or_unknown_correction_is_refused(
    session_factory: Factory, prayer: str, minutes: int
) -> None:
    with pytest.raises(InvalidInput):
        await call(session_factory, preferences.set_correction, prayer, minutes)


# --- reminders and pause ----------------------------------------------------------------------


async def test_reminders_are_switched_off_prayer_by_prayer(session_factory: Factory) -> None:
    for prayer in ("asr", "fajr", "asr"):
        await call(session_factory, preferences.set_prayer_reminder, prayer, False)
    assert (await view(session_factory)).muted == ("fajr", "asr")

    await call(session_factory, preferences.set_prayer_reminder, "fajr", True)
    assert (await view(session_factory)).muted == ("asr",)
    with pytest.raises(InvalidInput):
        await call(session_factory, preferences.set_prayer_reminder, "juma", False)


async def paused(factory: Factory) -> list[date]:
    days = await call(
        factory, preferences.paused_days, TODAY - timedelta(days=5), TODAY + timedelta(days=20)
    )
    return sorted(days)


def days_from(first: date, count: int) -> list[date]:
    return [first + timedelta(days=n) for n in range(count)]


@pytest.mark.parametrize("days", [1, 3, 7])
async def test_a_pause_starts_today(session_factory: Factory, days: int) -> None:
    await call(session_factory, preferences.pause_prayers, days)

    assert await paused(session_factory) == days_from(TODAY, days)
    assert (await view(session_factory)).paused_until == TODAY + timedelta(days=days - 1)
    after = NOW + timedelta(days=days)
    assert (await view(session_factory, at=after)).paused_until is None


@pytest.mark.parametrize("days", [0, 2, 30])
async def test_other_pauses_are_refused(session_factory: Factory, days: int) -> None:
    with pytest.raises(InvalidInput):
        await call(session_factory, preferences.pause_prayers, days)


async def test_a_new_pause_replaces_the_rest_of_the_old_one(session_factory: Factory) -> None:
    await call(session_factory, preferences.pause_prayers, 7)

    await call(session_factory, preferences.pause_prayers, 1, at=NOW + timedelta(days=2))

    assert await paused(session_factory) == days_from(TODAY, 3)


async def test_resuming_keeps_the_days_already_paused(session_factory: Factory) -> None:
    await call(session_factory, preferences.pause_prayers, 7)

    await call(session_factory, preferences.resume_prayers, at=NOW + timedelta(days=2))

    assert await paused(session_factory) == days_from(TODAY, 2)
    assert (await view(session_factory, at=NOW + timedelta(days=2))).paused_until is None


async def test_resuming_on_the_first_day_leaves_nothing(session_factory: Factory) -> None:
    await call(session_factory, preferences.pause_prayers, 3)

    await call(session_factory, preferences.resume_prayers)

    assert await paused(session_factory) == []


async def test_a_pause_after_an_old_one_keeps_the_old_one(session_factory: Factory) -> None:
    await call(session_factory, preferences.pause_prayers, 1)

    await call(session_factory, preferences.pause_prayers, 1, at=NOW + timedelta(days=3))

    assert await paused(session_factory) == [TODAY, TODAY + timedelta(days=3)]


# --- the migration ----------------------------------------------------------------------------


async def test_the_migration_is_reversible(database_url: str) -> None:
    config = alembic_config(database_url)
    tables = {"prayer_places", "prayer_jamaat", "prayer_corrections", "prayer_pauses"}

    async def present() -> set[str]:
        engine = create_async_engine(database_url)
        async with engine.connect() as connection:
            names = await connection.run_sync(lambda sync: set(inspect(sync).get_table_names()))
        await engine.dispose()
        return names & tables

    await asyncio.to_thread(command.upgrade, config, "head")
    assert await present() == tables
    await asyncio.to_thread(command.downgrade, config, "0010")
    assert await present() == set()
    await asyncio.to_thread(command.upgrade, config, "head")


# --- the bot ----------------------------------------------------------------------------------


class Owner(Harness):
    """The bot with the settings, as `build` includes them."""

    def __init__(self, factory: Factory) -> None:
        super().__init__(factory, FakeAI(AIReply(ok=False, error="модель недоступна")))
        self.dispatcher.include_router(settings_handlers.create_router())
        self.dispatcher.include_router(prayer_handlers.create_router())

    async def send(self, *, sender: int = OWNER_ID, **content: Any) -> None:
        self._update_id += 1
        await self.dispatcher.feed_raw_update(
            self.bot,
            {
                "update_id": self._update_id,
                "message": {
                    "message_id": self._update_id,
                    "date": 1_700_000_000,
                    "chat": {"id": sender, "type": "private"},
                    "from": {"id": sender, "is_bot": False, "first_name": "Test"},
                    **content,
                },
            },
        )

    async def share(self, **content: Any) -> None:
        await self.send(location={"latitude": LATITUDE, "longitude": LONGITUDE}, **content)


def buttons(markup: Any) -> list[str]:
    return [b.callback_data or "" for row in markup.inline_keyboard for b in row]


def last_edit(harness: Harness) -> Any:
    return requests(harness, EditMessageText)[-1]


async def seed_today(factory: Factory) -> None:
    await seed(factory, datetime.now(DUSHANBE).date() - timedelta(days=1))


async def real_view(factory: Factory) -> preferences.PrayerView:
    async with UnitOfWork(factory, await owner(factory)) as uow:
        return await preferences.prayer_view(uow)


async def test_settings_lead_to_the_prayers(session_factory: Factory) -> None:
    harness = Owner(session_factory)

    await harness.say("/settings")
    [message] = harness.sent()
    assert "Намаз: выключен" in message.text
    assert "nmz:home" in callback_data(message)

    await press(harness, "nmz:home")
    edit = last_edit(harness)
    assert "выключен" in edit.text and "Душанбе" in edit.text
    data = buttons(edit.reply_markup)
    for expected in ("nmz:on:1", "nmz:places", "nmz:jamaat", "nmz:fix", "nmz:rem", "nmz:pause"):
        assert expected in data
    assert "set:home" in data


async def test_every_screen_opens_and_changes_nothing(session_factory: Factory) -> None:
    await seed_today(session_factory)
    harness = Owner(session_factory)

    for data in (
        "nmz:places",
        "nmz:jamaat",
        "nmz:j:dushanbe:fajr",
        "nmz:fix",
        "nmz:rem",
        "nmz:pause",
    ):
        await press(harness, data)
        assert last_edit(harness).reply_markup is not None

    found = await real_view(session_factory)
    assert (found.enabled, found.muted, found.paused_until) == (False, (), None)


async def test_buttons_change_the_prayer_settings(session_factory: Factory) -> None:
    await seed_today(session_factory)
    harness = Owner(session_factory)

    for data in (
        "nmz:on:1",
        "nmz:j:dushanbe:fajr:+5",
        "nmz:c:dushanbe:asr:+1",
        "nmz:rem:isha:0",
        "nmz:pause:3",
    ):
        await press(harness, data)

    found = await real_view(session_factory)
    assert found.enabled is True
    assert found.corrections["asr"] == 1
    assert found.muted == ("isha",)
    assert found.paused_until == datetime.now(DUSHANBE).date() + timedelta(days=2)
    fajr, start = found.jamaat["fajr"], found.starts["fajr"]
    assert fajr is not None and start is not None
    assert fajr - start == timedelta(minutes=29)

    await press(harness, "nmz:pause:0")
    await press(harness, "nmz:j:dushanbe:fajr:off")
    found = await real_view(session_factory)
    assert (found.paused_until, found.jamaat["fajr"]) == (None, None)


async def test_a_city_is_chosen_and_its_zone_offered_by_a_button(
    session_factory: Factory,
) -> None:
    harness = Owner(session_factory)

    await press(harness, "nmz:city:moscow")

    assert (await stored(session_factory)).timezone == "Asia/Dushanbe"
    edit = last_edit(harness)
    assert "Москва" in edit.text
    assert "nmz:tz:Europe/Moscow" in buttons(edit.reply_markup)

    await press(harness, "nmz:tz:Europe/Moscow")

    assert (await stored(session_factory)).timezone == "Europe/Moscow"
    assert "nmz:tz:Europe/Moscow" not in buttons(last_edit(harness).reply_markup)


async def test_a_refused_jamaat_time_is_explained(session_factory: Factory) -> None:
    await seed_today(session_factory)
    harness = Owner(session_factory)

    await press(harness, "nmz:j:dushanbe:maghrib:-1")

    [answer] = requests(harness, AnswerCallbackQuery)
    assert answer.show_alert and "вне" in answer.text
    found = await real_view(session_factory)
    assert found.jamaat["maghrib"] == found.starts["maghrib"]


async def test_a_button_of_another_place_changes_nothing(session_factory: Factory) -> None:
    await seed_today(session_factory)
    harness = Owner(session_factory)

    await press(harness, "nmz:j:moscow:fajr:+5")
    await press(harness, "nmz:c:moscow:fajr:+1")

    found = await real_view(session_factory)
    assert found.corrections["fajr"] == 0
    assert found.jamaat["fajr"] - found.starts["fajr"] == timedelta(minutes=24)  # type: ignore[operator]


@pytest.mark.parametrize(
    "data",
    [
        "nmz:x",
        "nmz:on:2",
        "nmz:city:atlantis",
        "nmz:tz:Mars/X",
        "nmz:gz:abc",
        "nmz:gz:999:Europe/Moscow",
        "nmz:j:dushanbe:sunrise:+5",
        "nmz:j:dushanbe:fajr:999999",
        "nmz:c:dushanbe:fajr:x",
        "nmz:rem:juma:0",
        "nmz:pause:2",
    ],
)
async def test_broken_button_data_changes_nothing(session_factory: Factory, data: str) -> None:
    await seed_today(session_factory)
    harness = Owner(session_factory)

    await press(harness, data)

    assert len(requests(harness, AnswerCallbackQuery)) == 1
    row = await stored(session_factory)
    assert (row.prayer_enabled, row.prayer_place, row.timezone) == (
        False,
        "dushanbe",
        "Asia/Dushanbe",
    )
    assert (await real_view(session_factory)).paused_until is None


async def test_a_geolocation_sets_the_place_and_asks_for_the_zone(
    session_factory: Factory,
) -> None:
    harness = Owner(session_factory)

    await harness.share()

    row = await stored(session_factory)
    assert row.prayer_place.startswith("geo")
    assert row.timezone == "Asia/Dushanbe"
    [message] = harness.sent()
    assert "пояс" in message.text
    zones = [d for d in callback_data(message) if d.startswith("nmz:gz:")]
    chosen = next(d for d in zones if d.endswith("Europe/Istanbul"))

    await press(harness, chosen)

    assert (await stored(session_factory)).timezone == "Europe/Istanbul"
    assert (await real_view(session_factory)).place_timezone == "Europe/Istanbul"
    assert harness.ai.requests == []


@pytest.mark.parametrize(
    "extra",
    [
        {"forward_origin": {"type": "hidden_user", "sender_user_name": "Анвар", "date": 1}},
        {"sender": STRANGER_ID},
        {"venue": {"location": {"latitude": 1, "longitude": 2}, "title": "x", "address": "y"}},
    ],
    ids=["forwarded", "stranger", "venue"],
)
async def test_other_locations_change_nothing(
    session_factory: Factory, extra: dict[str, Any]
) -> None:
    await owner(session_factory)
    harness = Owner(session_factory)

    await harness.share(**extra)

    assert (await stored(session_factory)).prayer_place == "dushanbe"
    async with session_factory() as session:
        count = await session.scalar(text("SELECT count(*) FROM prayer_places"))
    assert count == 0


@pytest.fixture
def journal() -> Iterator[io.StringIO]:
    """Everything that is logged, at any level, formatted as the application writes it."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        yield stream
    finally:
        root.removeHandler(handler)
        root.setLevel(level)


def assert_no_coordinates(written: str) -> None:
    for part in SECRET_PARTS:
        assert part not in written


async def test_coordinates_reach_neither_logs_nor_the_model_nor_the_history(
    session_factory: Factory, journal: io.StringIO
) -> None:
    harness = Owner(session_factory)

    await harness.share()
    for data in ("nmz:home", "nmz:places", "nmz:jamaat", "nmz:fix"):
        await press(harness, data)
    await harness.say("что у меня сегодня")  # noqa: RUF001

    assert "update received" in journal.getvalue()
    assert_no_coordinates(journal.getvalue())
    assert_no_coordinates(str(harness.ai.requests))
    for request in harness.telegram.requests:
        assert_no_coordinates(str(request))
    async with UnitOfWork(session_factory, await owner(session_factory)) as uow:
        assert_no_coordinates(str(await build_ai_context(uow)))
    async with session_factory() as session:
        history = (await session.scalars(select(DialogMessage.content))).all()
        logged = (await session.execute(text("SELECT before, after FROM action_log"))).all()
    assert_no_coordinates(f"{history}{logged}")


async def test_a_failure_to_save_a_point_does_not_log_it(
    session_factory: Factory, journal: io.StringIO, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(uow: UnitOfWork, latitude: float, longitude: float) -> int:
        raise SQLAlchemyError(f"[parameters: ({latitude}, {longitude})]")

    monkeypatch.setattr(prayer_handlers, "set_location", fail)
    harness = Owner(session_factory)

    await harness.share()

    [message] = harness.sent()
    assert "не получилось" in message.text.lower()
    assert "SQLAlchemyError" in journal.getvalue()
    assert_no_coordinates(journal.getvalue())


async def test_application_handles_the_prayers() -> None:
    components = build(settings())
    try:
        [commands] = [r for r in components.dispatcher.sub_routers if r.name == "commands"]
        assert "prayer" in [router.name for router in commands.sub_routers]
    finally:
        await close(components)
