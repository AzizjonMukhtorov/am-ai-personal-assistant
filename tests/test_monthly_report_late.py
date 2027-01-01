"""F-46, the owner's decision: the monthly report may come up to a day after its time.

It holds for a bot that was off and for Telegram out of reach, also when the bot is
restarted in between. The other scheduled messages keep their one hour.
"""

import asyncio
from datetime import UTC, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from aiogram.exceptions import TelegramBadRequest
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.main import start_scheduler
from app.scheduler import jobs
from app.scheduler.jobs import (
    JobContext,
    configure,
    monthly_report_job,
    schedule_briefings,
    schedule_evening_briefings,
    schedule_monthly_reports,
    schedule_user_jobs,
    schedule_weekly_reports,
    send_monthly_report,
    send_weekly_report,
)
from app.scheduler.service import create_scheduler
from app.services.clock import FixedClock
from tests.test_evening_briefing import Factory, change_settings
from tests.test_monthly_report import REPORT, report
from tests.test_morning_briefing_review import METHOD, NO_NETWORK, Line
from tests.test_reminders import local
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    Harness,
    migrated,
    owner_id,
    session_factory,
)
from tests.test_weekly_report import (
    answer,
    done,
    scheduler,  # noqa: F401 - pytest fixture
    silent,
)
from tests.test_whitelist import OWNER_ID

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


# --- Telegram is out of reach -----------------------------------------------------------------


async def send(
    factory: Factory, monkeypatch: pytest.MonkeyPatch, line: Any, ai: Any = None
) -> None:
    monkeypatch.setattr(jobs, "sleep", line.sleep)
    await send_monthly_report(line, factory, await owner_id(factory), ai=ai, clock=line)


async def test_report_comes_once_when_telegram_is_back_hours_later(
    session_factory: Factory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await done(session_factory, "Урок", "2026-02-10T12:00")
    line = Line(REPORT, forever=NO_NETWORK)

    async def back_in_the_evening() -> None:
        if line.now() >= local("2026-03-01T22:00"):
            line.forever = None

    line.on_wait = back_in_the_evening
    ai: Any = answer()

    await send(session_factory, monkeypatch, line, ai)

    [text] = line.texts
    assert "февраль 2026" in text and "Сделано: 1" in text
    assert line.attempts[-1] <= local("2026-03-01T22:30")
    assert len(ai.requests) == 1


@pytest.mark.parametrize("start", [REPORT, "2026-03-01T20:00"], ids=["in time", "late"])
async def test_retries_stop_a_day_after_the_planned_time(
    session_factory: Factory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    start: str,
) -> None:
    line = Line(start, forever=NO_NETWORK)

    await send(session_factory, monkeypatch, line)

    end = local(REPORT) + DAY
    assert end - HOUR <= line.attempts[-1] <= end


async def test_telegram_is_asked_every_minute_only_for_the_first_hour(
    session_factory: Factory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    line = Line(REPORT, forever=NO_NETWORK)

    await send(session_factory, monkeypatch, line)

    start = line.attempts[0]
    pauses = [
        (later - start, later - sooner)
        for sooner, later in zip(line.attempts, line.attempts[1:], strict=False)
    ]
    assert all(pause == timedelta(minutes=1) for passed, pause in pauses if passed <= HOUR)
    rest = [pause for passed, pause in pauses if passed > HOUR]
    assert rest and all(timedelta(minutes=10) <= pause <= timedelta(minutes=30) for pause in rest)


async def test_nothing_is_sent_if_the_wait_ended_too_late(
    session_factory: Factory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    line = Line(REPORT, NO_NETWORK)

    async def computer_slept() -> None:
        line.now_at += 2 * DAY

    line.on_wait = computer_slept

    await send(session_factory, monkeypatch, line)

    assert line.texts == []


async def test_weekly_report_is_still_tried_for_an_hour(
    session_factory: Factory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    line: Any = Line("2026-03-08T19:00", forever=NO_NETWORK)
    monkeypatch.setattr(jobs, "sleep", line.sleep)

    await send_weekly_report(
        line, session_factory, await owner_id(session_factory), ai=None, clock=line
    )

    assert line.attempts[-1] - line.attempts[0] == HOUR


# --- the month of a late report ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("day", "at", "moment", "title"),
    [
        (1, time(9, 0), "2026-03-02T08:59", "февраль 2026"),
        (1, time(23, 59), "2026-03-02T00:10", "февраль 2026"),
        (1, time(23, 59), "2026-03-02T23:50", "февраль 2026"),
        (28, time(23, 59), "2026-03-01T23:50", "январь 2026"),
        (28, time(23, 59), "2028-02-29T23:50", "январь 2028"),
    ],
    ids=["morning", "past midnight", "next evening", "next month", "leap year"],
)
async def test_report_a_day_late_is_about_the_planned_month(
    session_factory: Factory,  # noqa: F811
    day: int,
    at: time,
    moment: str,
    title: str,
) -> None:
    await change_settings(session_factory, monthly_report_day=day, monthly_report_time=at)

    message = await report(session_factory, moment=moment)

    assert title in message.text


# --- the bot was off --------------------------------------------------------------------------


async def test_only_the_monthly_job_may_be_a_day_late(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
) -> None:
    await owner_id(session_factory)
    for plan in (
        schedule_user_jobs,
        schedule_briefings,
        schedule_evening_briefings,
        schedule_weekly_reports,
        schedule_monthly_reports,
    ):
        await plan(scheduler, session_factory)

    grace = {job.id.split(":")[0]: job.misfire_grace_time for job in scheduler.get_jobs()}
    assert grace == {
        "deadline_eve": 3600,
        "morning_briefing": 3600,
        "evening_briefing": 3600,
        "weekly_report": 3600,
        "monthly_report": 86400,
    }


async def stored_by_the_old_version(
    factory: Factory,
    scheduler: AsyncIOScheduler,  # noqa: F811
    missed: datetime,
) -> str:
    """The job as the version with one hour for all left it, with a run it did not make."""
    await owner_id(factory)
    await schedule_monthly_reports(scheduler, factory)
    [job] = scheduler.get_jobs()
    job.modify(misfire_grace_time=3600, next_run_time=missed)
    return str(job.id)


async def test_stored_job_gets_the_new_limit_and_keeps_its_missed_run(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
) -> None:
    missed = datetime.now(UTC).replace(microsecond=0) - 5 * HOUR
    job_id = await stored_by_the_old_version(session_factory, scheduler, missed)

    await schedule_monthly_reports(scheduler, session_factory)

    job = scheduler.get_job(job_id)
    assert (job.misfire_grace_time, job.next_run_time) == (86400, missed)


@pytest.mark.parametrize(
    ("late", "sent"), [(5 * HOUR, 1), (25 * HOUR, 0)], ids=["5 hours", "25 hours"]
)
async def test_first_start_after_the_update_sends_the_missed_report(
    session_factory: Factory,  # noqa: F811
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    late: timedelta,
    sent: int,
) -> None:
    monkeypatch.setattr(jobs, "_context", None)
    # A report planned for today or yesterday would be due by itself.
    day = 15 if datetime.now(UTC).day < 8 else 1
    await change_settings(session_factory, monthly_report_day=day)
    before = create_scheduler(database_url)
    before.start(paused=True)
    await stored_by_the_old_version(session_factory, before, datetime.now(UTC) - late)
    before.shutdown(wait=False)

    harness = Harness(session_factory, silent())
    after = create_scheduler(database_url)
    components: Any = SimpleNamespace(
        bot=harness.bot, session_factory=session_factory, scheduler=after, ai=silent()
    )
    settings: Any = SimpleNamespace(owner_telegram_id=OWNER_ID, default_timezone="Asia/Dushanbe")
    try:
        await start_scheduler(components, settings)
        for _ in range(100 if sent else 20):
            await asyncio.sleep(0.05)
            if harness.sent():
                break
        await asyncio.sleep(0.2)
    finally:
        after.remove_all_jobs()
        after.shutdown(wait=False)

    assert sum("Итоги месяца" in message.text for message in harness.sent()) == sent


# --- the bot is restarted while the report waits for Telegram ---------------------------------


class Stopped(BaseException):
    """The process is gone in the middle of a job."""


async def run_job(
    factory: Factory,
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    line: Any,
) -> None:
    monkeypatch.setattr(jobs, "_context", None)
    monkeypatch.setattr(jobs, "sleep", line.sleep)
    monkeypatch.setattr(jobs, "SystemClock", lambda: line)
    user_id = await owner_id(factory)
    await schedule_monthly_reports(scheduler, factory)
    configure(JobContext(bot=line, session_factory=factory, scheduler=scheduler))
    await monthly_report_job(user_id)


async def test_unsent_report_is_run_again_after_a_restart(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    line = Line(REPORT, forever=NO_NETWORK)

    async def stop() -> None:
        raise Stopped

    line.on_wait = stop
    with pytest.raises(Stopped):
        await run_job(session_factory, scheduler, monkeypatch, line)

    restarted = FixedClock(local("2026-03-01T15:00"))
    await schedule_monthly_reports(scheduler, session_factory, clock=restarted)

    # The planned time: the scheduler itself drops a run more than a day late.
    [job] = scheduler.get_jobs()
    assert job.next_run_time == local(REPORT)
    assert job.misfire_grace_time == 86400


@pytest.mark.parametrize(
    "failures", [[], [TelegramBadRequest(METHOD, "refused")]], ids=["sent", "refused"]
)
async def test_finished_report_is_not_run_again_after_a_restart(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    failures: list[Exception],
) -> None:
    line = Line(REPORT, *failures)
    await run_job(session_factory, scheduler, monkeypatch, line)
    assert len(line.attempts) == 1

    restarted = FixedClock(local("2026-03-01T15:00"))
    await schedule_monthly_reports(scheduler, session_factory, clock=restarted)

    [job] = scheduler.get_jobs()
    assert job.next_run_time > datetime.now(UTC)


async def test_switching_the_report_off_does_not_break_a_running_job(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    line = Line(REPORT, NO_NETWORK)

    async def switch_off() -> None:
        await change_settings(session_factory, monthly_report_enabled=False)
        await schedule_monthly_reports(scheduler, session_factory)

    line.on_wait = switch_off

    await run_job(session_factory, scheduler, monkeypatch, line)

    assert scheduler.get_jobs() == []
