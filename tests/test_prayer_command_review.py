"""Review of F-66: what the tests of `/namaz` did not hold.

The clock and the timetable are the ones of `test_prayer_command`: 30 December 2026 is today.
"""
# ruff: noqa: RUF001 - Russian names of the prayers.

from datetime import date, time
from typing import Any

from app.ai.client import AIReply
from app.main import build, close
from app.services.prayer import preferences
from app.services.settings.service import UpdateSettingsData, update_settings
from tests.test_main import settings
from tests.test_prayer_command import TOMORROW, Now, ask, line, now, own, pressed
from tests.test_prayer_marks import (
    QAZA,
    at,
    day_of,
    days,
    factory,
    mark,
    migrated,
    session_factory,
)
from tests.test_prayer_settings import FRIDAY, TODAY, call, seed
from tests.test_prayer_table import Factory
from tests.test_text_message import FakeAI
from tests.test_whitelist import OWNER_ID, FakeTelegram

__all__ = ["factory", "migrated", "now", "session_factory"]


# --- when the count begins (finding 2) --------------------------------------------------------


async def switch_off_and_on(factory: Factory, day: date = TODAY) -> None:
    """The count begins anew, the day after `day`."""
    await call(factory, preferences.set_enabled, False, at=at("10:00", day))
    await call(factory, preferences.set_enabled, True, at=at("10:05", day))


async def test_an_old_day_names_the_date_the_count_begins(factory: Factory, now: Now) -> None:
    await switch_off_and_on(factory)

    _, edited = await pressed(factory, own("m", "asr", TODAY - days(3)))

    assert "27 декабря" in edited.text
    assert "в серию не входит: счёт идёт с 31 декабря" in edited.text
    assert "следующего Фаджра" not in edited.text


async def test_the_day_of_switching_on_seen_later_names_the_date(
    factory: Factory, now: Now
) -> None:
    """By then the next Fajr is another one."""
    await switch_off_and_on(factory)
    now.set("16:00", TOMORROW)

    _, edited = await pressed(factory, own("m", "asr", TODAY))

    assert "счёт идёт с 31 декабря" in edited.text
    assert "следующего Фаджра" not in edited.text


async def test_until_fajr_the_count_begins_with_the_next_one(factory: Factory, now: Now) -> None:
    await switch_off_and_on(factory)
    now.set("00:30", TOMORROW)

    assert "счёт идёт со следующего Фаджра" in (await ask(factory)).text


# --- requirements without a test --------------------------------------------------------------


async def test_a_paused_day_has_no_second_note(session_factory: Factory, now: Now) -> None:
    await seed(session_factory, TODAY - days(2))
    await call(session_factory, preferences.set_enabled, True, at=at("10:00"))
    await call(session_factory, preferences.pause_prayers, 1, at=at("10:00"))

    text = (await ask(session_factory)).text

    assert "Пауза" in text
    assert "счёт идёт" not in text


async def test_the_zone_is_named_only_if_it_is_not_of_the_place(factory: Factory, now: Now) -> None:
    assert "Asia/Dushanbe" not in (await ask(factory)).text

    zone = UpdateSettingsData(timezone="Europe/Moscow")
    await call(factory, update_settings, zone, at=at("10:00"))

    assert "Europe/Moscow" in (await ask(factory)).text


async def test_a_jamaat_at_the_very_end_is_not_shown(factory: Factory, now: Now) -> None:
    await call(factory, preferences.set_jamaat, "maghrib", time(18, 40), at=at("10:00"))
    await call(factory, preferences.set_correction, "isha", -9, at=at("10:00"))
    assert "джамаат 18:40" in line((await ask(factory)).text, "Магриб")  # Isha at 18:41

    await call(factory, preferences.set_correction, "isha", -10, at=at("10:00"))

    found = line((await ask(factory)).text, "Магриб")
    assert "17:20" in found and "джамаат" not in found


async def test_on_a_friday_the_answer_to_a_press_names_juma(factory: Factory, now: Now) -> None:
    now.set("14:00", FRIDAY)

    said, _ = await pressed(factory, own("m", "zuhr", FRIDAY))

    assert "Джума" in said.text and "Зухр" not in said.text


async def test_a_corrected_juma_is_named_so(factory: Factory, now: Now) -> None:
    now.set("16:00", FRIDAY)
    await mark(factory, "zuhr", at("15:30", FRIDAY))
    assert (await day_of(factory, FRIDAY, at("16:00", FRIDAY))).marks["zuhr"] == QAZA

    said, _ = await pressed(factory, own("t", "zuhr", FRIDAY))

    assert "Джума" in said.text and "Зухр" not in said.text


async def test_the_real_bot_takes_a_forwarded_command_as_data(
    factory: Factory,
    migrated: str,
    now: Now,
) -> None:
    """In `build` the commands come before the messages, so only the filter holds it back."""
    components = build(settings(database_url=migrated))
    telegram = FakeTelegram()
    ai = FakeAI(AIReply(ok=False, error="модель недоступна"))
    await components.bot.session.close()
    components.bot.session = telegram
    components.dispatcher.workflow_data["ai"] = ai

    async def send(number: int, **content: Any) -> str:
        before = len(telegram.requests)
        message = {
            "message_id": number,
            "date": 1_700_000_000,
            "chat": {"id": OWNER_ID, "type": "private"},
            "from": {"id": OWNER_ID, "is_bot": False, "first_name": "Test"},
            "text": "/namaz",
            **content,
        }
        await components.dispatcher.feed_raw_update(
            components.bot, {"update_id": number, "message": message}
        )
        return "\n".join(getattr(r, "text", None) or "" for r in telegram.requests[before:])

    try:
        origin = {"type": "hidden_user", "sender_user_name": "Кто-то", "date": 1_700_000_000}
        forwarded = await send(1, forward_origin=origin)
        typed = await send(2)
    finally:
        await close(components)

    assert forwarded and "из 5" not in forwarded
    assert "0 из 5" in typed
