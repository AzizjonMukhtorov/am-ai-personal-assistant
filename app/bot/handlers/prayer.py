"""The prayers: `/namaz`, the `nmz:` buttons under `/settings`, a location, a reminder's buttons.

The buttons keep their state in the callback data:
`nmz:home|places|jamaat|fix|rem|pause`, `nmz:on:<0|1>`, `nmz:city:<key>`, `nmz:tz:<zone>`,
`nmz:gz:<point>[:<zone>]`, `nmz:j:<place>:<prayer>[:<±minutes>|start|off]`,
`nmz:c:<place>:<prayer>:<±minutes>`, `nmz:rem:<prayer>:<0|1>`, `nmz:pause:<0|days>`.

A button that changes the jamaat or a correction names its place: an old message must not
change the place chosen since. `nmz:tz` is likewise taken only while its zone is the zone of
the place. A location is never logged, so of an error only its type is.

The buttons of a reminder are `pray:` ones, see `on_mark_button`; the ones of `/namaz` are
`namaz:`, see `on_day_button`; the ones of the morning briefing are `yday:`, see
`on_yesterday_button`.
"""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from functools import partial

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot import texts
from app.bot.clean_chat import press_failed, wait_again
from app.bot.handlers.buttons import answer_button
from app.bot.handlers.card import redraw
from app.bot.keyboards import (
    CORRECTION_STEPS,
    JAMAAT_STEPS,
    corrections_keyboard,
    jamaat_keyboard,
    jamaat_prayer_keyboard,
    point_zones_keyboard,
    prayer_keyboard,
    prayer_marked_keyboard,
    prayer_pause_keyboard,
    prayer_places_keyboard,
    prayer_reminder_keyboard,
    prayer_reminders_keyboard,
    prayers_off_keyboard,
    prayers_today_keyboard,
    with_yesterday,
)
from app.bot.render import (
    render_corrections,
    render_jamaat,
    render_jamaat_card,
    render_prayer,
    render_prayer_pause,
    render_prayer_reminders,
    render_prayers_today,
)
from app.bot.schedule import Reschedule, apply_schedule
from app.config import PRAYER_MARK_DAYS, PRAYER_PAUSE_DAYS
from app.db.models import MarkStatus, User
from app.services.errors import (
    JamaatOutOfBounds,
    MaghribBeforeSunset,
    NoPrayerTimes,
    PrayerNotStarted,
    PrayersDisabled,
    ServiceError,
    TooOldToMark,
)
from app.services.prayer.marks import (
    correct_mark,
    day_summary,
    mark_missed,
    mark_prayer,
    unmark_prayer,
)
from app.services.prayer.places import GEO_PREFIX, PLACES
from app.services.prayer.preferences import (
    JAMAAT_KEYS,
    PRAYERS,
    PrayerView,
    clear_jamaat,
    is_geo,
    jamaat_at_start,
    pause_prayers,
    prayer_view,
    resume_prayers,
    set_city,
    set_enabled,
    set_location,
    set_place_zone,
    set_prayer_reminder,
    shift_correction,
    shift_jamaat,
)
from app.services.prayer.today import prayers_today
from app.services.settings.service import UpdateSettingsData, update_settings
from app.services.uow import UnitOfWork

logger = logging.getLogger(__name__)

SCREENS = ("home", "places", "jamaat", "fix", "rem", "pause")

Change = Callable[[UnitOfWork], Awaitable[object]]


@dataclass(frozen=True)
class Press:
    """What a button asks for."""

    screen: str  # one of SCREENS, "prayer" (its jamaat) or "zones" (of a point)
    change: Change | None = None
    place: str | None = None  # the place the button was made for
    prayer: str = ""
    zone: str | None = None  # the zone of the place the button was made for
    reschedules: bool = False  # the change moves the owner's time zone


def create_router() -> Router:
    """A fresh router per call: aiogram lets a router join only one parent."""
    router = Router(name="prayer")
    router.message.register(on_namaz, ~F.forward_origin, Command("namaz", ignore_case=True))
    # A venue is a place on the map, not where the owner is; a forwarded point is data.
    router.message.register(on_location, F.location, ~F.venue, ~F.forward_origin)
    router.callback_query.register(on_prayer_button, F.data.startswith("nmz:"))
    router.callback_query.register(on_mark_button, F.data.startswith("pray:"))
    router.callback_query.register(on_day_button, F.data.startswith("namaz:"))
    router.callback_query.register(on_yesterday_button, F.data.startswith("yday:"))
    return router


async def on_namaz(
    message: Message, user: User, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    try:
        async with UnitOfWork(session_factory, user.id) as uow:
            today = await prayers_today(uow)
    except PrayersDisabled:
        await message.answer(
            texts.PRAYER_OFF_OFFER, reply_markup=prayers_off_keyboard(), parse_mode=None
        )
        return
    await message.answer(
        render_prayers_today(today),
        reply_markup=prayers_today_keyboard(today),
        parse_mode=ParseMode.HTML,
    )


async def on_location(
    message: Message, user: User, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    location = message.location
    assert location is not None  # the F.location filter
    saved: tuple[int, PrayerView] | None = None
    try:
        async with UnitOfWork(session_factory, user.id) as uow:
            place_id = await set_location(uow, location.latitude, location.longitude)
            view = await prayer_view(uow)
            await uow.commit()
        saved = place_id, view
    except Exception as exc:  # noqa: BLE001 - whatever failed, its text is not logged
        # Only the type: the text of a database error holds the coordinates.
        logger.error(
            "location not saved: %s",
            type(exc).__name__,
            extra={"user_id": user.id, "action": "prayer_location"},
        )
    # Answered outside `except`: an error of Telegram raised there would carry the one of the
    # database, and with it the coordinates, into the log.
    if saved is None:
        await message.answer(texts.PRAYER_LOCATION_FAILED, parse_mode=None)
        return
    place_id, view = saved
    lines = [texts.PRAYER_LOCATION_SAVED]
    if not view.enabled:
        lines.append(texts.PRAYER_LOCATION_OFF)
    lines.append(texts.PRAYER_PICK_ZONE)
    await message.answer(
        "\n".join(lines),
        reply_markup=point_zones_keyboard(place_id, view.place_timezone),
        parse_mode=None,
    )


async def on_prayer_button(
    callback: CallbackQuery,
    user: User,
    session_factory: async_sessionmaker[AsyncSession],
    reschedule: Reschedule | None = None,
) -> None:
    press = _parse((callback.data or "").removeprefix("nmz:").split(":"))
    if press is None:
        await answer_button(callback, texts.BUTTON_BAD_DATA)
        return
    try:
        async with UnitOfWork(session_factory, user.id) as uow:
            view = await prayer_view(uow)
            other_place = press.place is not None and press.place != view.place_key
            other_zone = press.zone is not None and press.zone != view.place_timezone
            if other_place or other_zone:
                await answer_button(callback, texts.BUTTON_EXPIRED)
                return
            if press.change is not None:
                await press.change(uow)
                view = await prayer_view(uow)
                await uow.commit()
    except ServiceError as exc:
        await _refuse(callback, exc)
        return
    applied = not press.reschedules or await apply_schedule(reschedule)
    if applied:
        await answer_button(callback)
    else:
        await answer_button(callback, texts.SCHEDULE_FAILED, show_alert=True)
    text, keyboard = _screen(press, view)
    await redraw(callback, keyboard, text)


async def on_mark_button(
    callback: CallbackQuery, user: User, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    """`pray:m|u|s:<day>:<prayer>`: mark, take the mark back, show how it is now.

    The prayer and its day are the ones the button was made for, whenever it is pressed.
    """
    match (callback.data or "").split(":"):
        case ["pray", "m" | "u" | "s" as action, text, prayer] if prayer in PRAYERS:
            day = _day(text)
        case _:
            day = None
    if day is None:
        await answer_button(callback, texts.BUTTON_BAD_DATA)
        return
    try:
        async with UnitOfWork(session_factory, user.id) as uow:
            if action == "m":
                summary = (await mark_prayer(uow, prayer, day)).day
            elif action == "u":
                summary = (await unmark_prayer(uow, prayer, day)).day
            else:
                summary = await day_summary(uow, day)
            await uow.commit()
    except ServiceError as exc:
        await _refuse(callback, exc)
        return
    if summary.marks[prayer] is None:
        wait_again()  # «Прочитал» is back (the owner's decision)
        said = texts.PRAYER_UNMARKED
        keyboard = prayer_reminder_keyboard(day, prayer)
    else:
        name = texts.PRAYER_NAMES["juma" if summary.juma and prayer == "zuhr" else prayer]
        said = texts.BUTTON_PRAYER_MARKED.format(name=name, count=summary.count)
        keyboard = prayer_marked_keyboard(day, prayer, name, summary.count)
    await answer_button(callback, said)
    await redraw(callback, keyboard)


async def on_day_button(
    callback: CallbackQuery, user: User, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    """`namaz:m|u|t:<day>:<prayer>`: mark, take the mark back, correct qaza to on time.

    The message goes on showing the day it was made for.
    """
    match (callback.data or "").split(":"):
        case ["namaz", "m" | "u" | "t" as action, text, prayer] if prayer in PRAYERS:
            day = _day(text)
        case _:
            day = None
    if day is None:
        await answer_button(callback, texts.BUTTON_BAD_DATA)
        return
    try:
        async with UnitOfWork(session_factory, user.id) as uow:
            if action == "m":
                result = await mark_prayer(uow, prayer, day)
            elif action == "u":
                result = await unmark_prayer(uow, prayer, day)
            else:
                result = await correct_mark(uow, prayer, MarkStatus.ON_TIME, day)
            today = await prayers_today(uow, day)
            await uow.commit()
    except ServiceError as exc:
        await _refuse(callback, exc)
        return
    if result.status is None:
        said = texts.PRAYER_UNMARKED
    else:
        name = texts.PRAYER_NAMES["juma" if result.day.juma and prayer == "zuhr" else prayer]
        said = texts.BUTTON_PRAYER_MARKED.format(name=name, count=result.day.count)
    await answer_button(callback, said)
    await redraw(callback, prayers_today_keyboard(today), render_prayers_today(today))


async def on_yesterday_button(
    callback: CallbackQuery, user: User, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    """`yday:o|q|u|s:<day>:<prayer>`: read in time, made up, take the mark back, show it.

    Under a briefing, whose other buttons stay. Its day is the one it was sent about. A mark
    made elsewhere since then is shown and not changed.
    """
    match (callback.data or "").split(":"):
        case ["yday", "o" | "q" | "u" | "s" as action, text, prayer] if prayer in PRAYERS:
            day = _day(text)
        case _:
            day = None
    if day is None:
        await answer_button(callback, texts.BUTTON_BAD_DATA)
        return
    try:
        async with UnitOfWork(session_factory, user.id) as uow:
            if action == "u":
                summary = (await unmark_prayer(uow, prayer, day)).day
            elif action == "s":
                summary = await day_summary(uow, day)
            else:
                status = MarkStatus.ON_TIME if action == "o" else MarkStatus.QAZA
                summary = (await mark_missed(uow, prayer, status, day)).day
            await uow.commit()
    except ServiceError as exc:
        await _refuse(callback, exc)
        return
    if summary.marks[prayer] is None:
        said = texts.PRAYER_UNMARKED
    else:
        name = texts.PRAYER_NAMES[summary.key(prayer)]
        said = texts.BUTTON_PRAYER_MARKED.format(name=name, count=summary.count)
        if summary.marks[prayer] == MarkStatus.QAZA:
            said = texts.PRAYER_SAID_QAZA.format(marked=said)
    await answer_button(callback, said)
    message = callback.message
    if isinstance(message, Message):
        await redraw(callback, with_yesterday(message.reply_markup, summary))


def _day(text: str) -> date | None:
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


async def _refuse(callback: CallbackQuery, exc: ServiceError) -> None:
    alerts: dict[type[ServiceError], str] = {
        JamaatOutOfBounds: texts.PRAYER_OUT_OF_BOUNDS,
        MaghribBeforeSunset: texts.PRAYER_MAGHRIB_BEFORE_SUNSET,
        NoPrayerTimes: texts.PRAYER_NO_TIMES_ALERT,
        PrayerNotStarted: texts.PRAYER_NOT_STARTED,
        TooOldToMark: texts.PRAYER_TOO_OLD.format(days=PRAYER_MARK_DAYS),
        PrayersDisabled: texts.PRAYER_DISABLED,
    }
    logger.info(
        "prayer button rejected: %s", type(exc).__name__, extra={"action": "button_rejected"}
    )
    if not isinstance(exc, TooOldToMark | PrayersDisabled):  # these do not change by waiting
        press_failed()
    alert = alerts.get(type(exc))
    if alert is None:
        await answer_button(callback, texts.BUTTON_FAILED)
    else:
        await answer_button(callback, alert, show_alert=True)


def _screen(press: Press, view: PrayerView) -> tuple[str, InlineKeyboardMarkup]:
    match press.screen:
        case "places":
            return texts.PRAYER_PLACES_HINT, prayer_places_keyboard(view)
        case "jamaat":
            return render_jamaat(view), jamaat_keyboard(view)
        case "prayer":
            return render_jamaat_card(view, press.prayer), jamaat_prayer_keyboard(
                view, press.prayer
            )
        case "fix":
            return render_corrections(view), corrections_keyboard(view)
        case "rem":
            return render_prayer_reminders(view), prayer_reminders_keyboard(view)
        case "pause":
            text = f"{render_prayer_pause(view)}\n{texts.PRAYER_PAUSE_HINT}"
            return text, prayer_pause_keyboard(view)
        case "zones" if is_geo(view.place_key):
            place_id = int(view.place_key.removeprefix(GEO_PREFIX))
            return texts.PRAYER_PICK_ZONE, point_zones_keyboard(place_id, view.place_timezone)
        case _:
            return render_prayer(view), prayer_keyboard(view)


def _parse(parts: list[str]) -> Press | None:
    """What the button asks for; None if its data is broken."""
    match parts:
        case [screen] if screen in SCREENS:
            return Press(screen)
        case ["on", "0" | "1" as on]:
            return Press("home", partial(set_enabled, enabled=on == "1"))
        case ["city", key] if key in PLACES:
            return Press("home", partial(set_city, key=key))
        case ["tz", zone]:
            return Press("home", partial(_set_zone, zone=zone), zone=zone, reschedules=True)
        case ["gz", point] if _is_id(point):
            return Press("zones", place=GEO_PREFIX + point)
        case ["gz", point, zone] if _is_id(point):
            change = partial(set_place_zone, place_id=int(point), zone=zone)
            return Press("home", change, place=GEO_PREFIX + point, reschedules=True)
        case ["j", place, prayer] if prayer in JAMAAT_KEYS:
            return Press("prayer", place=place, prayer=prayer)
        case ["j", place, prayer, step] if prayer in JAMAAT_KEYS:
            move = _jamaat_change(prayer, step)
            return None if move is None else Press("prayer", move, place, prayer)
        case ["c", place, prayer, step] if prayer in PRAYERS:
            minutes = _step(step, CORRECTION_STEPS)
            if minutes is None:
                return None
            change = partial(shift_correction, prayer=prayer, minutes=minutes)
            return Press("fix", change, place)
        case ["rem", prayer, "0" | "1" as on] if prayer in PRAYERS:
            change = partial(set_prayer_reminder, prayer=prayer, enabled=on == "1")
            return Press("rem", change)
        case ["pause", "0"]:
            return Press("pause", resume_prayers)
        case ["pause", text]:
            days = next((days for days in PRAYER_PAUSE_DAYS if str(days) == text), None)
            return None if days is None else Press("pause", partial(pause_prayers, days=days))
    return None


def _is_id(text: str) -> bool:
    return text.isascii() and text.isdigit() and len(text) <= 18


def _step(text: str, steps: tuple[int, ...]) -> int | None:
    return next((step for step in steps if f"{step:+}" == text), None)


def _jamaat_change(prayer: str, step: str) -> Change | None:
    if step == "start":
        return partial(jamaat_at_start, key=prayer)
    if step == "off":
        return partial(clear_jamaat, key=prayer)
    minutes = _step(step, tuple(value for row in JAMAAT_STEPS for value in row))
    return None if minutes is None else partial(shift_jamaat, key=prayer, minutes=minutes)


async def _set_zone(uow: UnitOfWork, zone: str) -> object:
    return await update_settings(uow, UpdateSettingsData(timezone=zone))
