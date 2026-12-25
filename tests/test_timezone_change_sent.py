"""A reminder already sent on the eve does not come again after a change of the time zone (F-47)."""

from datetime import timedelta

import pytest

from app.services.clock import FixedClock
from app.services.settings.service import UpdateSettingsData, update_settings
from app.services.uow import UnitOfWork
from tests.test_evening_briefing import Factory
from tests.test_reminders import Phone, local
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    DUSHANBE,
    migrated,
    owner_id,
    session_factory,
)
from tests.test_timezone_change_tasks import ZONES, with_evening_reminder


@pytest.mark.parametrize("zone", ZONES)
async def test_reminder_sent_on_the_eve_comes_once(
    session_factory: Factory,  # noqa: F811
    zone: str,
) -> None:
    await with_evening_reminder(session_factory, "2026-03-07")
    phone = Phone(session_factory)
    assert len(await phone.at("2026-03-06T20:00")) == 1

    clock = FixedClock(local("2026-03-06T20:05"))
    async with UnitOfWork(session_factory, await owner_id(session_factory), clock=clock) as uow:
        await update_settings(uow, UpdateSettingsData(timezone=zone))
        await uow.commit()

    for step in range(48):  # a day, every half an hour
        moment = local("2026-03-06T20:06") + step * timedelta(minutes=30)
        assert await phone.at(f"{moment.astimezone(DUSHANBE):%Y-%m-%dT%H:%M}") == []
