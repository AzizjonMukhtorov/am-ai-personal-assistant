"""A correction never puts Maghrib before sunset (the owner's decision, 2026-12-31).

The clock and the timetable are those of `test_prayer_settings`: sunset 17:15, Maghrib 17:20.
"""

from dataclasses import replace
from datetime import date, time, timedelta

import pytest
from aiogram.methods import AnswerCallbackQuery

from app.bot import texts
from app.db.models import PrayerCorrection
from app.services.errors import MaghribBeforeSunset
from app.services.prayer import preferences
from app.services.uow import UnitOfWork
from tests.test_prayer_settings import (  # noqa: F401 - fixtures
    TODAY,
    Owner,
    call,
    local,
    migrated,
    owner,
    real_view,
    seed,
    seed_today,
    session_factory,
    table_day,
    view,
)
from tests.test_prayer_table import Factory
from tests.test_settings import press, requests


async def fix(factory: Factory, minutes: int) -> None:
    await call(factory, preferences.set_correction, "maghrib", minutes)


async def maghrib(factory: Factory, on: date = TODAY) -> str | None:
    day = await call(factory, preferences.current_day, on)
    return local(day.maghrib)


async def saved(factory: Factory) -> int:
    return (await view(factory)).corrections["maghrib"]


async def keep(factory: Factory, minutes: int) -> None:
    """A correction saved before the rule."""
    async with factory() as session:
        session.add(
            PrayerCorrection(
                user_id=await owner(factory), place="dushanbe", prayer="maghrib", minutes=minutes
            )
        )
        await session.commit()


async def test_maghrib_may_be_moved_to_the_sunset_but_not_before(
    session_factory: Factory,  # noqa: F811
) -> None:
    await seed(session_factory, TODAY)

    await fix(session_factory, -5)
    assert await maghrib(session_factory) == "17:15"

    for minutes in (-6, -30):
        with pytest.raises(MaghribBeforeSunset):
            await fix(session_factory, minutes)
    with pytest.raises(MaghribBeforeSunset):
        await call(session_factory, preferences.shift_correction, "maghrib", -1)
    assert await saved(session_factory) == -5


async def test_a_calculated_maghrib_is_the_sunset_and_cannot_be_earlier(
    session_factory: Factory,  # noqa: F811
) -> None:
    await call(session_factory, preferences.set_city, "istanbul")

    with pytest.raises(MaghribBeforeSunset):
        await fix(session_factory, -1)

    await fix(session_factory, 3)
    day = (await view(session_factory)).day
    assert day is not None and day.maghrib - day.sunset == timedelta(minutes=3)


async def test_other_prayers_are_still_corrected_back(
    session_factory: Factory,  # noqa: F811
) -> None:
    await seed(session_factory, TODAY)

    for prayer in ("fajr", "zuhr", "asr", "isha"):
        await call(session_factory, preferences.set_correction, prayer, -30)

    assert (await view(session_factory)).corrections["isha"] == -30


async def test_on_a_day_with_a_later_sunset_maghrib_waits_for_it(
    session_factory: Factory,  # noqa: F811
) -> None:
    """The gap between sunset and Maghrib is not the same all year."""
    user_id = await owner(session_factory)
    tomorrow = TODAY + timedelta(days=1)
    async with UnitOfWork(session_factory, user_id) as uow:
        close = replace(table_day(tomorrow), sunset=time(17, 19))
        await uow.prayer_table.replace([table_day(TODAY), close])
        await uow.commit()

    await fix(session_factory, -5)

    assert await maghrib(session_factory) == "17:15"
    assert await maghrib(session_factory, tomorrow) == "17:19"


async def test_the_table_itself_is_not_corrected(
    session_factory: Factory,  # noqa: F811
) -> None:
    """On some days the official Maghrib is a minute before the sunset column."""
    user_id = await owner(session_factory)
    async with UnitOfWork(session_factory, user_id) as uow:
        await uow.prayer_table.replace([replace(table_day(TODAY), sunset=time(17, 21))])
        await uow.commit()

    assert await maghrib(session_factory) == "17:20"
    with pytest.raises(MaghribBeforeSunset):
        await fix(session_factory, -1)
    await fix(session_factory, 1)
    assert await maghrib(session_factory) == "17:21"


async def test_an_old_correction_is_held_at_the_sunset_and_can_be_reduced(
    session_factory: Factory,  # noqa: F811
) -> None:
    await seed(session_factory, TODAY)
    await keep(session_factory, -30)

    assert await maghrib(session_factory) == "17:15"

    await call(session_factory, preferences.shift_correction, "maghrib", 5)
    assert await saved(session_factory) == -25
    with pytest.raises(MaghribBeforeSunset):
        await call(session_factory, preferences.shift_correction, "maghrib", -1)


async def test_the_button_explains_the_refusal(
    session_factory: Factory,  # noqa: F811
) -> None:
    await seed_today(session_factory)
    harness = Owner(session_factory)
    await press(harness, "nmz:c:dushanbe:maghrib:-5")

    await press(harness, "nmz:c:dushanbe:maghrib:-1")

    answer = requests(harness, AnswerCallbackQuery)[-1]
    assert answer.text == texts.PRAYER_MAGHRIB_BEFORE_SUNSET
    assert "заката" in answer.text and answer.show_alert
    assert (await real_view(session_factory)).corrections["maghrib"] == -5
