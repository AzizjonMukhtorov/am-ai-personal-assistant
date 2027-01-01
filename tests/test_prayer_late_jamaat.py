"""A jamaat that is not before the end of the prayer is left out of the reminder.

The owner's decision of 1 January 2027, after the review of F-64. Only the line of the message
goes: the moment of the reminder and the stored jamaat stay as they are. The jamaat is set on
a day whose Asr is at 15:23; on the day of the reminder the table has an earlier Asr.
"""

from dataclasses import replace
from datetime import date, time

import pytest

from app.services.prayer import preferences
from tests.test_prayer_marks import factory, migrated, session_factory
from tests.test_prayer_reminders import TOMORROW, Chat, publish, set_to
from tests.test_prayer_settings import FRIDAY, table_day, times
from tests.test_prayer_table import Factory

__all__ = ["factory", "migrated", "session_factory"]


async def jamaat_at_three(factory: Factory, key: str, day: date, asr: time) -> Chat:
    """The jamaat is 15:00, and the prayer is over at `asr`."""
    await set_to(factory, preferences.set_jamaat, key, time(15, 0))
    await publish(factory, replace(table_day(day), asr=asr))
    return Chat(factory)


@pytest.mark.parametrize(
    ("asr", "early", "due"),
    [
        (time(14, 50), "12:30", "12:31"),  # the reminder would be at the end: it is at the start
        (time(14, 55), "14:49", "14:50"),  # ten minutes before the jamaat, as always
        (time(15, 0), "14:49", "14:50"),  # the jamaat is at the very end
    ],
)
async def test_a_jamaat_not_before_the_end_is_not_shown(
    factory: Factory, asr: time, early: str, due: str
) -> None:
    chat = await jamaat_at_three(factory, "zuhr", TOMORROW, asr)
    assert await chat.of("zuhr", early, TOMORROW) is None

    message = await chat.of("zuhr", due, TOMORROW)

    assert message is not None
    assert "Зухр" in message.text and "12:31" in message.text  # noqa: RUF001
    assert "жамаат" not in message.text and "15:00" not in message.text


async def test_a_jamaat_a_minute_before_the_end_is_shown(factory: Factory) -> None:
    chat = await jamaat_at_three(factory, "zuhr", TOMORROW, time(15, 1))

    message = await chat.of("zuhr", "14:50", TOMORROW)

    assert message is not None
    assert "12:31" in message.text and "Джамаат" in message.text and "15:00" in message.text


async def test_the_same_for_juma(factory: Factory) -> None:
    chat = await jamaat_at_three(factory, "juma", FRIDAY, time(14, 50))
    assert await chat.of("zuhr", "14:29", FRIDAY) is None

    message = await chat.of("zuhr", "14:30", FRIDAY)

    assert message is not None
    assert "Джума" in message.text and "12:31" in message.text
    assert "жамаат" not in message.text and "15:00" not in message.text


async def test_the_setting_stays(factory: Factory) -> None:
    chat = await jamaat_at_three(factory, "zuhr", TOMORROW, time(14, 50))
    await chat.at("12:31", TOMORROW)

    assert (await times(factory, TOMORROW))["zuhr"] == "15:00"
