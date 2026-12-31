"""F-62 review: a leak of a location, jamaat by the clock, old buttons, pauses, corrections.

The same clock and timetable as in `test_prayer_settings`. The points are centres of cities.
"""

import asyncio
import io
import traceback
from collections.abc import Awaitable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import Message
from alembic import command
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.bot import texts
from app.db.models import PrayerPause, PrayerPlace
from app.services.errors import JamaatOutOfBounds
from app.services.prayer import preferences
from app.services.settings.service import UpdateSettingsData, update_settings
from tests.test_prayer_settings import (  # noqa: F401 - fixtures
    DUSHANBE,
    FRIDAY,
    TODAY,
    Owner,
    buttons,
    call,
    days_from,
    journal,
    last_edit,
    local,
    migrated,
    owner,
    paused,
    seed,
    session_factory,
    stored,
    times,
    uow_of,
    view,
)
from tests.test_prayer_table import Factory, alembic_config
from tests.test_settings import Spy, press, requests
from tests.test_text_message import STRANGER_ID
from tests.test_whitelist import OWNER_ID

ISTANBUL = ZoneInfo("Europe/Istanbul")
TBILISI = (41.7151, 44.8271)
YEREVAN = (40.1776, 44.5126)
# One in the morning of 31 December in Dushanbe, still the 30th in Moscow and Istanbul.
AFTER_MIDNIGHT = datetime(2026, 12, 30, 20, 0, tzinfo=UTC)


async def change_zone(factory: Factory, zone: str) -> None:
    await call(factory, update_settings, UpdateSettingsData(timezone=zone))


# --- a location is not logged -----------------------------------------------------------------


async def test_a_point_is_not_logged_when_the_database_and_telegram_both_fail(
    session_factory: Factory,  # noqa: F811
    journal: io.StringIO,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_network(message: Message, text: str, **_: Any) -> None:
        raise TelegramNetworkError(SendMessage(chat_id=message.chat.id, text=text), "no network")

    async def execute(statement: str) -> None:
        async with session_factory() as session:
            await session.execute(text(statement))
            await session.commit()

    monkeypatch.setattr(Message, "answer", no_network)
    await execute("ALTER TABLE prayer_places ADD CONSTRAINT refuse_all CHECK (latitude > 90)")
    try:
        with pytest.raises(TelegramNetworkError) as caught:
            await Owner(session_factory).send(
                location={"latitude": TBILISI[0], "longitude": TBILISI[1]}
            )
    finally:
        await execute("ALTER TABLE prayer_places DROP CONSTRAINT refuse_all")

    # aiogram logs the error with everything it was raised from.
    written = "".join(traceback.format_exception(caught.value)) + journal.getvalue()
    assert "IntegrityError" in journal.getvalue()
    for part in ("41.71", "44.82"):
        assert part not in written


# --- Zuhr and Juma: never before the prayer begins --------------------------------------------


async def test_zuhr_jamaat_waits_for_the_prayer_that_begins_later(
    session_factory: Factory,  # noqa: F811
) -> None:
    await call(session_factory, preferences.set_city, "istanbul")
    await call(session_factory, preferences.jamaat_at_start, "zuhr")

    async def zuhr(on: date) -> str | None:
        moments = await call(session_factory, preferences.jamaat_times, on)
        return local(moments["zuhr"], ISTANBUL)

    assert await zuhr(TODAY) == "13:07"
    assert await zuhr(date(2027, 1, 8)) == "13:11"
    # Zuhr begins before the stored time again: the stored time is back.
    in_autumn = date(2027, 11, 1)
    day = await call(session_factory, preferences.current_day, in_autumn)
    assert local(day.zuhr, ISTANBUL) < "13:07"  # type: ignore[operator]
    assert await zuhr(in_autumn) == "13:07"


@pytest.mark.parametrize(("key", "on"), [("zuhr", TODAY), ("juma", FRIDAY)])
async def test_a_correction_does_not_leave_the_jamaat_before_the_prayer(
    session_factory: Factory,  # noqa: F811
    key: str,
    on: date,
) -> None:
    await seed(session_factory, TODAY)

    await call(session_factory, preferences.set_correction, "zuhr", 30)
    assert (await times(session_factory, on))[key] == "13:01"
    assert local((await view(session_factory)).jamaat[key]) == "13:01"

    await call(session_factory, preferences.set_correction, "zuhr", 0)
    assert (await times(session_factory, on))[key] == "13:00"
    assert local((await view(session_factory)).jamaat[key]) == "13:00"


async def test_a_step_is_counted_from_the_jamaat_that_is_shown(
    session_factory: Factory,  # noqa: F811
) -> None:
    await seed(session_factory, TODAY)
    await call(session_factory, preferences.set_correction, "zuhr", 30)

    await call(session_factory, preferences.shift_jamaat, "zuhr", 5)

    assert (await times(session_factory))["zuhr"] == "13:06"


# --- Zuhr and Juma of a point and the time zones ----------------------------------------------


async def point_with_jamaat(factory: Factory) -> int:
    place_id: int = await call(factory, preferences.set_location, *TBILISI)
    for key in ("zuhr", "juma", "asr"):
        await call(factory, preferences.shift_jamaat, key, 15)
    return place_id


async def test_choosing_the_zone_of_a_point_keeps_its_jamaat(
    session_factory: Factory,  # noqa: F811
) -> None:
    place_id = await point_with_jamaat(session_factory)
    before = (await view(session_factory)).jamaat
    assert before["zuhr"] is not None and before["juma"] is not None

    # The second choice puts right a zone chosen by mistake.
    for zone in ("Europe/Istanbul", "Asia/Tashkent"):
        await call(session_factory, preferences.set_place_zone, place_id, zone)
        assert (await view(session_factory)).jamaat == before


async def test_the_owners_new_zone_keeps_the_jamaat_of_a_point_without_one(
    session_factory: Factory,  # noqa: F811
) -> None:
    await point_with_jamaat(session_factory)
    before = (await view(session_factory)).jamaat

    await change_zone(session_factory, "Europe/Moscow")

    found = await view(session_factory)
    assert found.place_timezone is None
    assert found.jamaat == before


async def test_the_owners_new_zone_does_not_touch_places_with_their_own(
    session_factory: Factory,  # noqa: F811
) -> None:
    await seed(session_factory, TODAY)
    await call(session_factory, preferences.set_jamaat, "zuhr", time(13, 15))
    place_id = await point_with_jamaat(session_factory)
    await call(session_factory, preferences.set_place_zone, place_id, "Europe/Istanbul")
    before = (await view(session_factory)).jamaat

    await change_zone(session_factory, "Asia/Tashkent")

    assert (await view(session_factory)).jamaat == before
    await call(session_factory, preferences.set_city, "dushanbe")
    assert (await times(session_factory))["zuhr"] == "13:15"


# --- an old button of a zone ------------------------------------------------------------------


async def test_an_old_zone_button_does_nothing_after_the_place_is_changed(
    session_factory: Factory,  # noqa: F811
) -> None:
    harness = Owner(session_factory)
    await press(harness, "nmz:city:moscow")
    assert "nmz:tz:Europe/Moscow" in buttons(last_edit(harness).reply_markup)
    await press(harness, "nmz:city:dushanbe")

    await press(harness, "nmz:tz:Europe/Moscow")

    assert (await stored(session_factory)).timezone == "Asia/Dushanbe"
    assert requests(harness, AnswerCallbackQuery)[-1].text == texts.BUTTON_EXPIRED


# --- a pause that begins tomorrow at the new place --------------------------------------------


async def paused_then_west(factory: Factory) -> None:
    await call(factory, preferences.pause_prayers, 7, at=AFTER_MIDNIGHT)
    await call(factory, preferences.set_city, "moscow", at=AFTER_MIDNIGHT)


async def test_a_pause_of_the_next_day_is_seen_and_taken_off(
    session_factory: Factory,  # noqa: F811
) -> None:
    await paused_then_west(session_factory)

    found = await view(session_factory, at=AFTER_MIDNIGHT)
    assert (found.on, found.paused_until) == (TODAY, TODAY + timedelta(days=7))

    await call(session_factory, preferences.resume_prayers, at=AFTER_MIDNIGHT)
    assert await paused(session_factory) == []
    assert (await view(session_factory, at=AFTER_MIDNIGHT)).paused_until is None


async def test_a_new_pause_replaces_that_of_the_next_day(
    session_factory: Factory,  # noqa: F811
) -> None:
    await paused_then_west(session_factory)

    await call(session_factory, preferences.pause_prayers, 1, at=AFTER_MIDNIGHT)

    assert await paused(session_factory) == [TODAY]


# --- corrections keep the order ---------------------------------------------------------------


async def test_corrected_maghrib_ends_no_later_than_isha_begins(
    session_factory: Factory,  # noqa: F811
) -> None:
    await seed(session_factory, TODAY)

    await call(session_factory, preferences.set_correction, "maghrib", 30)
    await call(session_factory, preferences.set_correction, "isha", -30)

    day = await call(session_factory, preferences.current_day, TODAY)
    assert (local(day.maghrib), local(day.maghrib_end), local(day.isha)) == (
        "17:50",
        "18:20",
        "18:20",
    )


# --- requirements that had no test ------------------------------------------------------------


async def test_jamaat_corrections_points_and_pauses_of_another_user_are_not_seen(
    session_factory: Factory,  # noqa: F811
) -> None:
    await seed(session_factory, TODAY)
    stranger = await owner(session_factory, STRANGER_ID)
    async with uow_of(session_factory, stranger) as uow:
        await preferences.set_jamaat(uow, "fajr", time(6, 50))
        await preferences.set_correction(uow, "asr", 7)
        await preferences.pause_prayers(uow, 7)
        theirs = await preferences.set_location(uow, *TBILISI)
        await preferences.set_city(uow, "dushanbe")
        await uow.commit()

    found = await view(session_factory)
    assert (local(found.jamaat["fajr"]), found.corrections["asr"]) == ("06:30", 0)
    assert found.paused_until is None
    assert await paused(session_factory) == []
    await call(session_factory, preferences.resume_prayers)
    assert await call(session_factory, preferences.set_location, *TBILISI) != theirs

    async with uow_of(session_factory, stranger) as uow:
        kept = await preferences.prayer_view(uow)
        days = await preferences.paused_days(uow, TODAY, TODAY + timedelta(days=20))
    assert (local(kept.jamaat["fajr"]), kept.corrections["asr"]) == ("06:50", 7)
    assert sorted(days) == days_from(TODAY, 7)


async def test_a_place_in_another_zone_than_the_owner(
    session_factory: Factory,  # noqa: F811
) -> None:
    await call(session_factory, preferences.set_city, "istanbul")
    start = (await view(session_factory)).starts

    # Named on the owner's clocks: 15:20 in Dushanbe is 13:20 in Istanbul.
    await call(session_factory, preferences.set_jamaat, "zuhr", time(15, 20))
    await call(session_factory, preferences.set_correction, "fajr", 4)

    found = await view(session_factory)
    assert local(found.jamaat["zuhr"], ISTANBUL) == "13:20"
    assert local(found.jamaat["zuhr"], DUSHANBE) == "15:20"
    assert found.starts["fajr"] == start["fajr"] + timedelta(minutes=4)  # type: ignore[operator]


async def test_today_is_the_day_of_the_place(session_factory: Factory) -> None:  # noqa: F811
    assert (await view(session_factory, at=AFTER_MIDNIGHT)).on == TODAY + timedelta(days=1)

    await call(session_factory, preferences.set_city, "istanbul")
    await call(session_factory, preferences.pause_prayers, 1, at=AFTER_MIDNIGHT)

    assert (await view(session_factory, at=AFTER_MIDNIGHT)).on == TODAY
    assert await paused(session_factory) == [TODAY]


async def test_a_new_zone_moves_the_briefings(session_factory: Factory) -> None:  # noqa: F811
    harness = Owner(session_factory)
    spy = Spy(session_factory)
    harness.dispatcher.workflow_data["reschedule"] = spy

    await press(harness, "nmz:city:moscow")
    assert spy.seen == []
    await press(harness, "nmz:tz:Europe/Moscow")
    assert [zone for _, zone in spy.seen] == ["Europe/Moscow"]

    place_id = await call(session_factory, preferences.set_location, *TBILISI)
    await press(harness, f"nmz:gz:{place_id}:Asia/Dubai")
    assert [zone for _, zone in spy.seen] == ["Europe/Moscow", "Asia/Dubai"]


async def test_presses_at_once_are_all_counted(session_factory: Factory) -> None:  # noqa: F811
    await seed(session_factory, TODAY)

    def many(count: int, function: Any, *args: Any) -> list[Awaitable[Any]]:
        return [call(session_factory, function, *args) for _ in range(count)]

    await asyncio.gather(*many(8, preferences.shift_correction, "asr", 1))
    await asyncio.gather(*many(8, preferences.shift_jamaat, "fajr", 1))
    await asyncio.gather(*many(4, preferences.pause_prayers, 3))
    found = await view(session_factory)
    assert (found.corrections["asr"], local(found.jamaat["fajr"])) == (8, "06:38")

    await asyncio.gather(*many(4, preferences.set_location, *TBILISI))
    async with session_factory() as session:
        for table in (PrayerPause, PrayerPlace):
            assert await session.scalar(select(func.count()).select_from(table)) == 1


@pytest.mark.parametrize(
    ("prayer", "last", "over"),
    [
        ("asr", time(17, 14), time(17, 15)),
        # The Fajr of the next day is at 06:07 and corrected by 5 minutes.
        ("isha", time(6, 11), time(6, 12)),
    ],
)
async def test_the_last_minute_of_a_prayer(
    session_factory: Factory,  # noqa: F811
    prayer: str,
    last: time,
    over: time,
) -> None:
    await seed(session_factory, TODAY)
    await call(session_factory, preferences.set_correction, "fajr", 5)

    await call(session_factory, preferences.set_jamaat, prayer, last)
    assert (await times(session_factory))[prayer] == f"{last:%H:%M}"
    with pytest.raises(JamaatOutOfBounds):
        await call(session_factory, preferences.set_jamaat, prayer, over)


async def test_the_migration_keeps_the_settings_of_a_user(
    session_factory: Factory,  # noqa: F811
    database_url: str,
) -> None:
    config = alembic_config(database_url)
    user_id = await owner(session_factory)
    engine = create_async_engine(database_url)
    try:
        await asyncio.to_thread(command.downgrade, config, "0010")
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "UPDATE user_settings SET timezone = 'Europe/Moscow', "
                    "morning_briefing_time = '07:15' WHERE user_id = :id"
                ),
                {"id": user_id},
            )
        await asyncio.to_thread(command.upgrade, config, "head")
        async with engine.connect() as connection:
            row = (
                await connection.execute(
                    text(
                        "SELECT timezone, morning_briefing_time, prayer_enabled, "
                        "prayer_enabled_at, prayer_place, prayer_muted "
                        "FROM user_settings WHERE user_id = :id"
                    ),
                    {"id": user_id},
                )
            ).one()
    finally:
        await asyncio.to_thread(command.upgrade, config, "head")
        await engine.dispose()

    assert tuple(row) == ("Europe/Moscow", time(7, 15), False, None, "dushanbe", [])


async def test_a_live_location_sets_the_place_once(
    session_factory: Factory,  # noqa: F811
) -> None:
    harness = Owner(session_factory)
    await harness.send(
        location={"latitude": TBILISI[0], "longitude": TBILISI[1], "live_period": 900}
    )
    place = (await stored(session_factory)).prayer_place
    assert place.startswith("geo")

    # Moving on is an edit of the same message.
    await harness.dispatcher.feed_raw_update(
        harness.bot,
        {
            "update_id": 1000,
            "edited_message": {
                "message_id": 1,
                "date": 1_700_000_000,
                "edit_date": 1_700_000_060,
                "chat": {"id": OWNER_ID, "type": "private"},
                "from": {"id": OWNER_ID, "is_bot": False, "first_name": "Test"},
                "location": {
                    "latitude": YEREVAN[0],
                    "longitude": YEREVAN[1],
                    "live_period": 900,
                },
            },
        },
    )

    assert (await stored(session_factory)).prayer_place == place
    assert len(harness.sent()) == 1
    async with session_factory() as session:
        [point] = (await session.scalars(select(PrayerPlace))).all()
    assert (point.latitude, point.longitude) == (41.715, 44.827)
