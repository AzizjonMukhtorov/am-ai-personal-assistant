"""The scheduler's jobs. A stored job holds only a function name, so the bot and the
database come from `configure`, called once at start.

Reminders have one job that looks into the `reminders` table every minute (ADR-025):
moving or closing a task changes only that table.

A change of settings moves the jobs, so a job may come due again in a day or month whose
message is already sent. What was sent is noted in the `deadline_eve` job, the only one a
user always has, and the job skips that period (ADR-026).

A change may also come while a message waits for Telegram, or fail to move the jobs. So a
report is about the time its stored job was planned for, not the one in the settings, and
every attempt to send checks that the message is still switched on.
"""

import logging
from asyncio import sleep
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import partial
from typing import Any

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    ClientDecodeError,
    TelegramAPIError,
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import InlineKeyboardMarkup
from apscheduler.job import Job
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import AIClient
from app.bot import texts
from app.bot.clean_chat import waiting
from app.bot.keyboards import (
    draft_keyboard,
    evening_keyboard,
    morning_keyboard,
    prayer_reminder_keyboard,
    task_card_keyboard,
    task_list_keyboard,
)
from app.bot.render import (
    render_day_plan,
    render_day_review,
    render_draft,
    render_monthly_report,
    render_prayer_reminder,
    render_task_card,
    render_task_list,
    render_weekly_report,
)
from app.db.models import User
from app.scheduler.service import (
    MISFIRE_GRACE_SECONDS,
    schedule_daily,
    schedule_monthly,
    schedule_weekly,
)
from app.services.assistant import task_view
from app.services.chat.repository import DEADLINES_SUBJECT, TASK_SUBJECT
from app.services.clock import Clock, SystemClock
from app.services.dates import user_timezone
from app.services.lists import day_plan, day_review, deadlines_after
from app.services.messages.draft import (
    due_messages,
    part_sent,
    put_off_message,
    start_message,
    take_message,
)
from app.services.notion import reports as notion_reports
from app.services.prayer.reminders import (
    PrayerReminder,
    due_prayer_reminders,
    hold_unmarked,
    note_prayer_message,
    take_prayer_reminder,
)
from app.services.prayer.totals import (
    PrayerTotals,
    month_totals,
    prayers_yesterday,
    week_totals,
)
from app.services.reminders.service import due_reminders, take_reminder
from app.services.reports.service import conclusion, monthly_report, weekly_report
from app.services.results import MonthlyReport, PeriodReport, WeeklyReport
from app.services.uow import UnitOfWork
from app.services.users import get_user, list_users

REMINDERS_JOB_ID = "reminders"
DELAYED_JOB_ID = "delayed_messages"
PRAYERS_JOB_ID = "prayers"
DEADLINE_JOB_PREFIX = "deadline_eve:"
MORNING_JOB_PREFIX = "morning_briefing:"
EVENING_JOB_PREFIX = "evening_briefing:"
WEEKLY_JOB_PREFIX = "weekly_report:"
MONTHLY_JOB_PREFIX = "monthly_report:"
TELEGRAM_TEXT_MAX = 4096
# A scheduled message Telegram could not take is tried again this often, for this long.
RETRY_EVERY = timedelta(minutes=1)
RETRY_FOR = timedelta(hours=1)
# The monthly report is worth sending up to a day after its time (the owner's decision):
# after the first hour it is tried this often.
MONTHLY_LATE = timedelta(days=1)
RETRY_LATER_EVERY = timedelta(minutes=15)
# The settings are locked while the buttons of a reminder are taken off, so Telegram is not
# waited for as long as it is by default (60 seconds).
TAKE_BUTTONS_OFF_TIMEOUT_S = 5
# Telegram did not take the message, or answered with something else, as an error page.
UNSENT = (TelegramAPIError, ClientDecodeError)
# Longer than the time between two runs of any job here.
LONGEST_PERIOD = timedelta(days=32)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class JobContext:
    bot: Bot
    session_factory: async_sessionmaker[AsyncSession]
    # Only the reports ask the model; without it they come with no conclusion.
    ai: AIClient | None = None
    # Where the monthly job notes that it is not finished yet.
    scheduler: AsyncIOScheduler | None = None


_context: JobContext | None = None


def configure(context: JobContext) -> None:
    """Give the jobs what they work with; called before the scheduler starts."""
    global _context
    _context = context


def schedule_reminders(scheduler: AsyncIOScheduler) -> None:
    scheduler.add_job(
        reminders_job, CronTrigger(second=0), id=REMINDERS_JOB_ID, replace_existing=True
    )


def schedule_delayed(scheduler: AsyncIOScheduler) -> None:
    scheduler.add_job(delayed_job, CronTrigger(second=0), id=DELAYED_JOB_ID, replace_existing=True)


def schedule_prayers(scheduler: AsyncIOScheduler) -> None:
    scheduler.add_job(prayers_job, CronTrigger(second=0), id=PRAYERS_JOB_ID, replace_existing=True)


async def schedule_user_jobs(
    scheduler: AsyncIOScheduler, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    """Every user's daily jobs at the times and in the time zone of their settings."""
    async with session_factory() as session:
        users = await list_users(session)
    for user in users:
        async with UnitOfWork(session_factory, user.id, origin="scheduler") as uow:
            at = await uow.settings.evening_time()
            timezone = (await user_timezone(uow)).key
        schedule_daily(
            scheduler,
            f"{DEADLINE_JOB_PREFIX}{user.id}",
            deadline_job,
            at=at,
            timezone=timezone,
            args=[user.id],
        )


async def schedule_briefings(
    scheduler: AsyncIOScheduler, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    """Every user's morning briefing by their settings; a switched off one loses its job."""
    async with session_factory() as session:
        users = await list_users(session)
    for user in users:
        async with UnitOfWork(session_factory, user.id, origin="scheduler") as uow:
            at = await uow.settings.morning_briefing_time()
            timezone = (await user_timezone(uow)).key
        job_id = f"{MORNING_JOB_PREFIX}{user.id}"
        _schedule_or_remove(scheduler, job_id, morning_job, at, timezone, user.id)


async def schedule_evening_briefings(
    scheduler: AsyncIOScheduler, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    """Every user's evening briefing by their settings; a switched off one loses its job."""
    async with session_factory() as session:
        users = await list_users(session)
    for user in users:
        async with UnitOfWork(session_factory, user.id, origin="scheduler") as uow:
            at = await uow.settings.evening_briefing_time()
            timezone = (await user_timezone(uow)).key
        job_id = f"{EVENING_JOB_PREFIX}{user.id}"
        _schedule_or_remove(scheduler, job_id, evening_job, at, timezone, user.id)


async def schedule_weekly_reports(
    scheduler: AsyncIOScheduler, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    """Every user's weekly report by their settings; a switched off one loses its job."""
    async with session_factory() as session:
        users = await list_users(session)
    for user in users:
        async with UnitOfWork(session_factory, user.id, origin="scheduler") as uow:
            schedule = await uow.settings.weekly_report_schedule()
            timezone = (await user_timezone(uow)).key
        job_id = f"{WEEKLY_JOB_PREFIX}{user.id}"
        if schedule is not None:
            weekday, at = schedule
            schedule_weekly(
                scheduler,
                job_id,
                weekly_report_job,
                weekday=weekday,
                at=at,
                timezone=timezone,
                args=[user.id],
            )
        elif scheduler.get_job(job_id) is not None:
            scheduler.remove_job(job_id)


async def reschedule(
    scheduler: AsyncIOScheduler, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    """Move every job to what the settings say now; call after a change is committed."""
    await schedule_user_jobs(scheduler, session_factory)
    await schedule_briefings(scheduler, session_factory)
    await schedule_evening_briefings(scheduler, session_factory)
    await schedule_weekly_reports(scheduler, session_factory)
    # A report that is waiting for Telegram is still running: it is not to be put back.
    await schedule_monthly_reports(scheduler, session_factory, restore_unfinished=False)


async def schedule_monthly_reports(
    scheduler: AsyncIOScheduler,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    clock: Clock | None = None,
    restore_unfinished: bool = True,
) -> None:
    """Every user's monthly report by their settings; a switched off one loses its job.

    A run the bot stopped in the middle of is due again at its planned time; if that is
    more than a day ago, the scheduler drops it as any other missed run. A report still to
    come, whose moment the change has put less than a day into the past, is due at once. So is
    one that has just been switched on, less than a day after its time.

    The job of a report switched off while it waits for Telegram is only paused, so that its
    note is still there if the report is switched on again; the run removes it at its end.
    """
    async with session_factory() as session:
        users = await list_users(session)
    for user in users:
        async with UnitOfWork(session_factory, user.id, origin="scheduler", clock=clock) as uow:
            schedule = await uow.settings.monthly_report_schedule()
            timezone = (await user_timezone(uow)).key
            planned = None if schedule is None else await _last_month_time(uow, *schedule)
            now = uow.clock.now()
        job_id = f"{MONTHLY_JOB_PREFIX}{user.id}"
        if schedule is not None:
            day, at = schedule
            before = scheduler.get_job(job_id)
            expected = _expected_month(before)
            schedule_monthly(
                scheduler,
                job_id,
                monthly_report_job,
                day=day,
                at=at,
                timezone=timezone,
                args=[user.id],
                grace_seconds=int(MONTHLY_LATE.total_seconds()),
            )
            job = scheduler.get_job(job_id)
            if job is not None and job.next_run_time is None:
                job.resume()
            if job is None or planned is None:
                continue
            if job.kwargs.get("unfinished"):
                if restore_unfinished:
                    job.modify(next_run_time=planned)
            elif (
                # No job: it was off. Or the user is new and has nothing to be told about.
                (expected == f"{planned:%Y-%m}" or (before is None and user.created_at <= planned))
                and now - planned < MONTHLY_LATE
                and job.next_run_time > now  # else it is a missed run and is due already
            ):
                # If it was sent already, `_once` skips it.
                job.modify(next_run_time=planned)
            continue
        job = scheduler.get_job(job_id)
        if job is None:
            continue
        if job.kwargs.get("unfinished") and not restore_unfinished:
            job.pause()
        else:
            job.remove()


def _expected_month(job: Job | None) -> str | None:
    """The month the stored job is to run in next, on its own clock."""
    if job is None or job.next_run_time is None:
        return None
    return f"{job.next_run_time.astimezone(job.trigger.timezone):%Y-%m}"


def _schedule_or_remove(
    scheduler: AsyncIOScheduler,
    job_id: str,
    function: Callable[..., Any],
    at: time | None,
    timezone: str,
    user_id: int,
) -> None:
    """A daily job of the user at `at`; no job if `at` is None."""
    if at is not None:
        schedule_daily(scheduler, job_id, function, at=at, timezone=timezone, args=[user_id])
    elif scheduler.get_job(job_id) is not None:
        scheduler.remove_job(job_id)


def _configured() -> JobContext:
    if _context is None:
        raise RuntimeError("configure() was not called")
    return _context


async def reminders_job() -> None:
    context = _configured()
    await send_due_reminders(context.bot, context.session_factory)


async def deadline_job(user_id: int, sent: dict[str, str] | None = None) -> None:
    # `sent` is the note of every job of the user, see `_once`.
    context = _configured()
    await _once(
        context,
        user_id,
        "deadline_eve",
        _evening_day,
        lambda: send_deadline_eve(context.bot, context.session_factory, user_id),
    )


async def morning_job(user_id: int) -> None:
    context = _configured()
    await _once(
        context,
        user_id,
        "morning_briefing",
        _morning_day,
        lambda: send_morning_briefing(context.bot, context.session_factory, user_id),
    )


async def evening_job(user_id: int) -> None:
    context = _configured()
    await _once(
        context,
        user_id,
        "evening_briefing",
        _evening_day,
        lambda: send_evening_briefing(context.bot, context.session_factory, user_id),
    )


async def weekly_report_job(user_id: int) -> None:
    context = _configured()
    planned = _planned_time(context.scheduler, f"{WEEKLY_JOB_PREFIX}{user_id}")

    async def day(uow: UnitOfWork) -> str | None:
        end = planned or await _weekly_time(uow)
        return None if end is None else end.date().isoformat()

    await _once(
        context,
        user_id,
        "weekly_report",
        day,
        lambda: send_weekly_report(
            context.bot, context.session_factory, user_id, ai=context.ai, planned=planned
        ),
    )


async def monthly_report_job(user_id: int, unfinished: bool = False) -> None:
    """Send the report, with a note in the stored job for as long as it is not finished.

    APScheduler counts a run as made when it starts, but this one may wait for Telegram for
    a day. The note (`unfinished`) is for `schedule_monthly_reports` after a restart.
    """
    context = _configured()
    planned = _planned_time(context.scheduler, f"{MONTHLY_JOB_PREFIX}{user_id}")
    _note_unfinished(context.scheduler, user_id, True)

    async def month(uow: UnitOfWork) -> str | None:
        end = planned or await _monthly_time(uow)
        return None if end is None else f"{end:%Y-%m}"

    await _once(
        context,
        user_id,
        "monthly_report",
        month,
        lambda: send_monthly_report(
            context.bot, context.session_factory, user_id, ai=context.ai, planned=planned
        ),
    )
    # Not in `finally`: a run that was broken off stays unfinished.
    _note_unfinished(context.scheduler, user_id, False)


async def _once(
    context: JobContext,
    user_id: int,
    kind: str,
    period: Callable[[UnitOfWork], Awaitable[str | None]],
    send: Callable[[], Awaitable[bool]],
) -> None:
    """Send, unless the message of this day or month was sent already.

    `period` names what the run is about, in a form that sorts by time.
    """
    scheduler = context.scheduler
    if scheduler is None:
        await send()
        return
    async with UnitOfWork(
        context.session_factory, user_id, origin="scheduler", clock=SystemClock()
    ) as uow:
        current = await period(uow)
    last = _sent(scheduler, user_id).get(kind)
    if current is not None and last is not None and current <= last:
        logger.info("already sent", extra={"user_id": user_id, "action": kind})
        return
    if await send() and current is not None:
        job = scheduler.get_job(f"{DEADLINE_JOB_PREFIX}{user_id}")
        if job is not None:
            notes = {**_sent(scheduler, user_id), kind: current}
            job.modify(kwargs={**job.kwargs, "sent": notes})


def _sent(scheduler: AsyncIOScheduler, user_id: int) -> dict[str, str]:
    job = scheduler.get_job(f"{DEADLINE_JOB_PREFIX}{user_id}")
    return {} if job is None else dict(job.kwargs.get("sent", {}))


async def _evening_day(uow: UnitOfWork) -> str:
    return (await _planned_day(uow, await uow.settings.evening_time())).isoformat()


async def _morning_day(uow: UnitOfWork) -> str | None:
    at = await uow.settings.morning_briefing_time()
    return None if at is None else (await _planned_day(uow, at)).isoformat()


def _planned_time(scheduler: AsyncIOScheduler | None, job_id: str) -> datetime | None:
    """The time the run happening now was planned for, in the time zone of its job.

    The settings may already say another time, if the jobs could not be moved after a change.
    None if there is no such job.
    """
    job = None if scheduler is None else scheduler.get_job(job_id)
    if job is None:
        return None
    now = SystemClock().now()
    planned: datetime | None = None
    moment = job.trigger.get_next_fire_time(None, now - LONGEST_PERIOD)
    while moment is not None and moment <= now:
        planned = moment
        moment = job.trigger.get_next_fire_time(planned, now)
    return planned


async def _weekly_time(uow: UnitOfWork) -> datetime | None:
    """The latest time of the weekly report by the settings; None if it is switched off."""
    schedule = await uow.settings.weekly_report_schedule()
    return None if schedule is None else await _last_time(uow, schedule[1])


async def _monthly_time(uow: UnitOfWork) -> datetime | None:
    """The latest time of the monthly report by the settings; None if it is switched off."""
    schedule = await uow.settings.monthly_report_schedule()
    return None if schedule is None else await _last_month_time(uow, *schedule)


def _note_unfinished(scheduler: AsyncIOScheduler | None, user_id: int, unfinished: bool) -> None:
    job: Job | None = (
        None if scheduler is None else scheduler.get_job(f"{MONTHLY_JOB_PREFIX}{user_id}")
    )
    if job is None:
        return
    if job.next_run_time is None and not unfinished:  # switched off while it waited
        job.remove()
    else:
        job.modify(kwargs={"unfinished": True} if unfinished else {})


async def send_weekly_report(
    bot: Bot,
    session_factory: async_sessionmaker[AsyncSession],
    user_id: int,
    *,
    ai: AIClient | None,
    clock: Clock | None = None,
    planned: datetime | None = None,
) -> bool:
    """Send the figures of the week with the model's conclusion, if it gives one.

    The week ends at the planned time, even if the run is late; without `planned` it is the
    time in the settings.
    """
    clock = clock or SystemClock()

    async def read(uow: UnitOfWork) -> tuple[WeeklyReport, PrayerTotals | None, datetime]:
        until = planned or await _weekly_time(uow) or clock.now()
        report = await weekly_report(uow, until)
        return report, await week_totals(uow, until), clock.now() + RETRY_FOR

    return await _send_report(
        bot,
        session_factory,
        user_id,
        read,
        render_weekly_report,
        ai=ai,
        clock=clock,
        action="weekly_report",
    )


async def send_monthly_report(
    bot: Bot,
    session_factory: async_sessionmaker[AsyncSession],
    user_id: int,
    *,
    ai: AIClient | None,
    clock: Clock | None = None,
    planned: datetime | None = None,
) -> bool:
    """Send the figures of the past month with the model's conclusion, if it gives one.

    The month is the one before the planned run, even if the run is late. While Telegram is
    out of reach, the report is tried for a day after the planned time. Without `planned` it
    is the time in the settings.
    """
    clock = clock or SystemClock()

    async def read(uow: UnitOfWork) -> tuple[MonthlyReport, PrayerTotals | None, datetime]:
        until = planned or await _monthly_time(uow) or clock.now()
        # The month on the clock of the job: in a new time zone it may still be the last one.
        month = until.replace(tzinfo=await user_timezone(uow)) if planned else until
        report = await monthly_report(uow, month)
        prayers = await month_totals(uow, report.first_day, report.last_day)
        return report, prayers, until + MONTHLY_LATE

    return await _send_report(
        bot,
        session_factory,
        user_id,
        read,
        render_monthly_report,
        ai=ai,
        clock=clock,
        action="monthly_report",
    )


async def _send_report[Report: PeriodReport](
    bot: Bot,
    session_factory: async_sessionmaker[AsyncSession],
    user_id: int,
    read: Callable[[UnitOfWork], Awaitable[tuple[Report, PrayerTotals | None, datetime]]],
    render: Callable[[Report, str | None, PrayerTotals | None], str],
    *,
    ai: AIClient | None,
    clock: Clock,
    action: str,
) -> bool:
    """The figures are read and the model is asked once: retries send the same text.

    `read` gives the report, the prayers of its period and the moment after which it is not
    sent any more. The prayers are only for Telegram: neither the model, whose conclusion goes
    to Notion too, nor the page there gets them.
    """
    async with session_factory() as session:
        user = await get_user(session, user_id)
    if user is None:
        return False
    async with UnitOfWork(session_factory, user_id, origin="scheduler", clock=clock) as uow:
        report, prayers, give_up_at = await read(uow)
    # No transaction is open while the model thinks.
    words = None if ai is None or report.empty else await conclusion(ai, report)
    text = render(report, words, prayers)

    async def send() -> None:
        # Here, so that a report that is switched off gets no page either.
        await _note_for_notion(session_factory, user_id, report, words, clock)
        await _send_message(bot, user, text, None, action=action)

    return await _send_daily(
        send, session_factory, clock, user_id=user_id, action=action, give_up_at=give_up_at
    )


async def _note_for_notion(
    session_factory: async_sessionmaker[AsyncSession],
    user_id: int,
    report: PeriodReport,
    words: str | None,
    clock: Clock,
) -> None:
    """Leave the report to the worker of Notion (F-54); it asks nothing of Notion itself.

    A failure is only logged: the message in Telegram comes first.
    """
    try:
        async with UnitOfWork(session_factory, user_id, origin="scheduler", clock=clock) as uow:
            await notion_reports.queue_report(uow, report, words)
            await uow.commit()
    except Exception as error:  # noqa: BLE001 - the report must still be sent
        logger.warning(
            "report not kept for Notion: %s",
            type(error).__name__,
            extra={"user_id": user_id, "action": "notion"},
        )


async def send_evening_briefing(
    bot: Bot,
    session_factory: async_sessionmaker[AsyncSession],
    user_id: int,
    *,
    clock: Clock | None = None,
) -> bool:
    """Send what of the day is done and what is left; an empty day is a short message.

    A run delayed past midnight is still about the day it was planned for.
    """
    clock = clock or SystemClock()
    async with session_factory() as session:
        user = await get_user(session, user_id)
    if user is None:
        return False
    async with UnitOfWork(session_factory, user_id, origin="scheduler", clock=clock) as uow:
        at = await uow.settings.evening_time()
        day = await _planned_day(uow, at)  # once: retries may end after midnight

    async def send() -> None:
        async with UnitOfWork(session_factory, user_id, origin="scheduler", clock=clock) as uow:
            review = await day_review(uow, day)
            late = day != uow.clock.now().astimezone(await user_timezone(uow)).date()
            await _send_message(
                bot,
                user,
                render_day_review(review, late=late),
                evening_keyboard(review.left, late=late),
                action="evening_briefing",
            )
            await uow.commit()

    return await _send_daily(
        send, session_factory, clock, user_id=user_id, action="evening_briefing"
    )


async def send_morning_briefing(
    bot: Bot,
    session_factory: async_sessionmaker[AsyncSession],
    user_id: int,
    *,
    clock: Clock | None = None,
) -> bool:
    """Send the plan of the day and the prayers of yesterday; a free day is a short message."""
    clock = clock or SystemClock()
    async with session_factory() as session:
        user = await get_user(session, user_id)
    if user is None:
        return False

    async def send() -> None:
        async with UnitOfWork(session_factory, user_id, origin="scheduler", clock=clock) as uow:
            plan = await day_plan(uow)
            prayers = await prayers_yesterday(uow)
            await _send_message(
                bot,
                user,
                render_day_plan(plan, prayers),
                morning_keyboard(plan.tasks, None if prayers is None else prayers.summary),
                action="morning_briefing",
            )
            await uow.commit()

    return await _send_daily(
        send, session_factory, clock, user_id=user_id, action="morning_briefing"
    )


async def _send_daily(
    send: Callable[[], Awaitable[None]],
    session_factory: async_sessionmaker[AsyncSession],
    clock: Clock,
    *,
    user_id: int,
    action: str,
    give_up_at: datetime | None = None,
) -> bool:
    """Run `send`, and again while Telegram is out of reach; a refusal is only logged.

    It is tried every minute for an hour, then less often till `give_up_at`, if that is later.
    False if it was not sent. While the message is switched off it only waits: it is sent if
    the owner switches it on again in time.

    `send` opens its own transaction: each attempt reads the tasks anew, and none is held
    open during the wait.
    """
    often_until = clock.now() + RETRY_FOR
    give_up_at = give_up_at or often_until
    while True:
        usual = RETRY_EVERY if clock.now() < often_until else RETRY_LATER_EVERY
        pause: timedelta | None = usual
        if await _switched_on(session_factory, user_id, action):
            try:
                await send()
                return True
            except UNSENT as exc:
                logger.warning(
                    "daily message not sent: %s",
                    type(exc).__name__,
                    extra={"user_id": user_id, "action": action},
                )
                pause = _retry_pause(exc, usual)
        if pause is None or clock.now() + pause > give_up_at:
            return False
        await sleep(pause.total_seconds())
        if clock.now() > give_up_at:  # the computer slept as well
            return False


async def _switched_on(
    session_factory: async_sessionmaker[AsyncSession], user_id: int, action: str
) -> bool:
    """Whether the settings still want the message; "deadline_eve" has no switch."""
    async with UnitOfWork(session_factory, user_id, origin="scheduler") as uow:
        settings = uow.settings
        if action == "morning_briefing":
            return await settings.morning_briefing_time() is not None
        if action == "evening_briefing":
            return await settings.evening_briefing_time() is not None
        if action == "weekly_report":
            return await settings.weekly_report_schedule() is not None
        if action == "monthly_report":
            return await settings.monthly_report_schedule() is not None
    return True


def _retry_pause(error: TelegramAPIError | ClientDecodeError, usual: timedelta) -> timedelta | None:
    """How long to wait before the next attempt; None if it would fail the same way."""
    if isinstance(error, TelegramRetryAfter):
        return max(usual, timedelta(seconds=error.retry_after))
    if isinstance(error, TelegramNetworkError | TelegramServerError | ClientDecodeError):
        return usual
    return None


async def _send_message(
    bot: Bot, user: User, text: str, markup: InlineKeyboardMarkup | None, *, action: str
) -> None:
    await bot.send_message(
        chat_id=user.telegram_id, text=text, reply_markup=markup, parse_mode=ParseMode.HTML
    )
    logger.info("daily message sent", extra={"user_id": user.id, "action": action})


async def send_deadline_eve(
    bot: Bot,
    session_factory: async_sessionmaker[AsyncSession],
    user_id: int,
    *,
    clock: Clock | None = None,
) -> bool:
    """Tell the user which tasks are due tomorrow; nothing is sent if there are none.

    A run delayed past midnight still names the day after the evening it was planned for.
    """
    clock = clock or SystemClock()
    async with session_factory() as session:
        user = await get_user(session, user_id)
    if user is None:
        return False
    async with UnitOfWork(session_factory, user_id, origin="scheduler", clock=clock) as uow:
        at = await uow.settings.evening_time()
        evening = await _planned_day(uow, at)  # once: retries may end long after midnight

    told = False

    async def send() -> None:
        nonlocal told
        async with UnitOfWork(session_factory, user_id, origin="scheduler", clock=clock) as uow:
            found = await deadlines_after(uow, evening)
            if not found.tasks:
                return
            in_time = evening == uow.clock.now().astimezone(await user_timezone(uow)).date()
            title = texts.DEADLINE_EVE if in_time else texts.DEADLINE_TODAY
            # A reminder: it waits for a press, or for the one of the next evening.
            subject = DEADLINES_SUBJECT + ",".join(str(task.id) for task in found.tasks)
            with waiting(subject, replaces=DEADLINES_SUBJECT):
                await _send_message(
                    bot,
                    user,
                    f"{title}\n{render_task_list(found)}",
                    task_list_keyboard(found.tasks, due_tomorrow=in_time),
                    action="deadline_eve",
                )
            told = True
            await uow.commit()

    return (
        await _send_daily(send, session_factory, clock, user_id=user_id, action="deadline_eve")
        and told
    )


async def _planned_day(uow: UnitOfWork, at: time) -> date:
    """The local day of the daily run at `at` happening now: yesterday if it is late."""
    zone = await user_timezone(uow)
    now = uow.clock.now()
    yesterday = now.astimezone(zone).date() - timedelta(days=1)
    planned = datetime.combine(yesterday, at, tzinfo=zone)
    late = now - planned <= timedelta(seconds=MISFIRE_GRACE_SECONDS)
    return yesterday if late else yesterday + timedelta(days=1)


async def _last_time(uow: UnitOfWork, at: time) -> datetime:
    """The latest moment, not after now, when the user's local clock showed `at`."""
    zone = await user_timezone(uow)
    now = uow.clock.now()
    moment = datetime.combine(now.astimezone(zone).date(), at, tzinfo=zone)
    return moment if moment <= now else moment - timedelta(days=1)


async def _last_month_time(uow: UnitOfWork, day: int, at: time) -> datetime:
    """The latest moment, not after now, of `day` of a month at `at` on the user's clock."""
    zone = await user_timezone(uow)
    now = uow.clock.now()
    this_month = now.astimezone(zone).date().replace(day=day)
    moment = datetime.combine(this_month, at, tzinfo=zone)
    if moment <= now:
        return moment
    previous = (this_month.replace(day=1) - timedelta(days=1)).replace(day=day)
    return datetime.combine(previous, at, tzinfo=zone)


@contextmanager
def _stops_no_other(user: User, action: str) -> Iterator[None]:
    """Log a failure of one user or one reminder, so that the others are still sent.

    Put it around the unit of work: left without a commit, the reminder stays unsent and the
    next run tries it again.
    """
    try:
        yield
    except Exception as exc:  # noqa: BLE001 - the text may quote a task or hold a place
        logger.warning(
            "%s not sent: %s",
            action.replace("_", " "),
            type(exc).__name__,
            extra={"user_id": user.id, "action": action},
        )


async def send_due_reminders(
    bot: Bot, session_factory: async_sessionmaker[AsyncSession], *, clock: Clock | None = None
) -> None:
    """Send every reminder whose time has come; a failed one waits for the next run."""
    async with session_factory() as session:
        users = await list_users(session)
    for user in users:
        unit = partial(UnitOfWork, session_factory, user.id, origin="scheduler", clock=clock)
        reminder_ids: list[int] = []
        with _stops_no_other(user, "reminder"):
            async with unit() as uow:
                reminder_ids = await due_reminders(uow)
        for reminder_id in reminder_ids:
            with _stops_no_other(user, "reminder"):
                async with unit() as uow:
                    await _send(bot, uow, user, reminder_id)


async def _send(bot: Bot, uow: UnitOfWork, user: User, reminder_id: int) -> None:
    task_id = await take_reminder(uow, reminder_id)
    if task_id is None:
        return
    view = await task_view(uow, task_id)
    card = render_task_card(
        view.task, category=view.category, projects=view.projects, timezone=view.timezone
    )
    subject = f"{TASK_SUBJECT}{task_id}"
    with waiting(subject, replaces=subject):
        await bot.send_message(
            chat_id=user.telegram_id,
            text=f"{texts.REMINDER}\n{card}",
            reply_markup=task_card_keyboard(
                task_id=task_id, action_log_id=None, can_complete=True, can_delete=True
            ),
            parse_mode=ParseMode.HTML,
        )
    await uow.commit()
    logger.info("reminder sent", extra={"user_id": user.id, "action": "reminder"})


async def prayers_job() -> None:
    context = _configured()
    await send_prayer_reminders(context.bot, context.session_factory)


async def send_prayer_reminders(
    bot: Bot, session_factory: async_sessionmaker[AsyncSession], *, clock: Clock | None = None
) -> None:
    """Send the reminders of the prayers that are due; a failed one waits for the next run.

    Nothing is planned ahead: every run reads the settings, the times and the marks anew, so a
    change of any of them moves what is still to come.
    """
    async with session_factory() as session:
        users = await list_users(session)
    for user in users:
        unit = partial(UnitOfWork, session_factory, user.id, origin="scheduler", clock=clock)
        due: list[PrayerReminder] = []
        with _stops_no_other(user, "prayer_reminder"):
            async with unit() as uow:
                due = await due_prayer_reminders(uow)
        for found in due:
            reminder = None
            with _stops_no_other(user, "prayer_reminder"):
                async with unit() as uow:
                    reminder = await _send_prayer(bot, uow, user, found.day, found.prayer)
            if reminder is not None and reminder.first_message_id is not None:
                await _take_buttons_off(bot, unit, user, reminder)


async def _send_prayer(
    bot: Bot, uow: UnitOfWork, user: User, day: date, prayer: str
) -> PrayerReminder | None:
    """What was sent and noted; None if it is not due any more."""
    reminder = await take_prayer_reminder(uow, day, prayer)
    if reminder is None:
        return None
    # The second one comes instead of the first.
    subject = f"prayer:{day.isoformat()}:{prayer}"
    with waiting(subject, replaces=subject):
        message = await bot.send_message(
            chat_id=user.telegram_id,
            text=render_prayer_reminder(reminder, (await user_timezone(uow)).key),
            reply_markup=prayer_reminder_keyboard(day, prayer),
            parse_mode=ParseMode.HTML,
        )
    if reminder.first:
        await note_prayer_message(uow, day, prayer, message.message_id)
    await uow.commit()
    logger.info("prayer reminder sent", extra={"user_id": user.id, "action": "prayer_reminder"})
    return reminder


async def _take_buttons_off(
    bot: Bot, unit: Callable[[], UnitOfWork], user: User, reminder: PrayerReminder
) -> None:
    """Leave «Прочитал» under the second reminder only.

    The second is sent and noted by now, so a failure here is only logged and not tried again.
    A marked prayer keeps «✅» and «Отменить»: which message they are under is not known.
    A press waits until the buttons are off and then draws its own; a Telegram that hangs holds
    it no longer than `TAKE_BUTTONS_OFF_TIMEOUT_S`.
    """
    try:
        async with unit() as uow:
            if await hold_unmarked(uow, reminder.day, reminder.prayer):
                await bot.edit_message_reply_markup(
                    chat_id=user.telegram_id,
                    message_id=reminder.first_message_id,
                    reply_markup=None,
                    request_timeout=TAKE_BUTTONS_OFF_TIMEOUT_S,
                )
    except Exception as exc:  # noqa: BLE001 - deleted, too old, no network: nothing to redo
        logger.info(
            "buttons of the first reminder not removed: %s",
            type(exc).__name__,
            extra={"user_id": user.id, "action": "prayer_reminder"},
        )


async def delayed_job() -> None:
    assert _context is not None  # set before the scheduler starts
    await send_delayed_messages(_context.bot, _context.session_factory)


async def send_delayed_messages(
    bot: Bot, session_factory: async_sessionmaker[AsyncSession], *, clock: Clock | None = None
) -> None:
    """Send every delayed message whose time has come, however long ago (F-57).

    A failed one is tried again, less often after some time, and never given up.
    """
    async with session_factory() as session:
        users = await list_users(session)
    for user in users:
        unit = partial(UnitOfWork, session_factory, user.id, origin="scheduler", clock=clock)
        async with unit() as uow:
            event_ids = await due_messages(uow)
        for event_id in event_ids:
            try:
                await _send_delayed(bot, unit, user, event_id)
            except UNSENT as exc:
                logger.warning(
                    "delayed message not sent: %s",
                    type(exc).__name__,
                    extra={"user_id": user.id, "action": "delayed_message"},
                )
                if isinstance(exc, TelegramRetryAfter):
                    async with unit() as uow:
                        await put_off_message(uow, event_id, timedelta(seconds=exc.retry_after))
                        await uow.commit()


async def _send_delayed(
    bot: Bot, unit: Callable[[], UnitOfWork], user: User, event_id: int
) -> None:
    """Send the parts that have not been sent yet, each in a transaction of its own."""
    async with unit() as uow:
        if not await start_message(uow, event_id):
            return
        await uow.commit()
    last = refused = False
    while not last:
        async with unit() as uow:
            taken = await take_message(uow, event_id)
            if taken is None:  # cancelled meanwhile, or another run is sending it
                return
            draft, sent = taken
            # The first part may have been the header alone: it is not to be joined again.
            parts = render_draft(draft, TELEGRAM_TEXT_MAX, apart=sent > 0)
            last = sent == len(parts) - 1
            keyboard = draft_keyboard(draft) if last else None
            with waiting(f"send:{event_id}", replaces=f"plan:{event_id}", close=last):
                refused = await _send_part(bot, user, parts[sent], keyboard)
            await part_sent(uow, event_id, last=last)
            await uow.commit()
    logger.info("delayed message sent", extra={"user_id": user.id, "action": "delayed_message"})
    if refused:  # after the commit: the text is there and must not come again for this note
        await bot.send_message(
            chat_id=user.telegram_id, text=texts.DRAFT_BUTTON_REFUSED, parse_mode=None
        )


async def _send_part(
    bot: Bot, user: User, text: str, keyboard: InlineKeyboardMarkup | None
) -> bool:
    """Whether Telegram refused the button, so that the text went without it."""
    try:
        await bot.send_message(
            chat_id=user.telegram_id, text=text, reply_markup=keyboard, parse_mode=ParseMode.HTML
        )
        return False
    except TelegramBadRequest:  # the text survives a link Telegram does not take
        if keyboard is None:
            raise
    logger.warning("link button refused", extra={"action": "draft_link"})
    await bot.send_message(chat_id=user.telegram_id, text=text, parse_mode=ParseMode.HTML)
    return True
