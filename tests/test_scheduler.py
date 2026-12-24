"""F-39: the scheduler keeps its jobs in PostgreSQL and counts time in the user's time zone."""

from datetime import UTC, datetime, time

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.main import build, close
from app.scheduler.jobs import REMINDERS_JOB_ID, reminders_job, schedule_reminders
from app.scheduler.service import create_scheduler, schedule_daily
from tests.test_main import settings

JOB = "test:daily"


def started(database_url: str) -> AsyncIOScheduler:
    scheduler = create_scheduler(database_url)
    scheduler.start(paused=True)
    return scheduler


async def test_job_survives_a_restart(database_url: str) -> None:
    first = started(database_url)
    schedule_daily(first, JOB, reminders_job, at=time(8, 0), timezone="Asia/Dushanbe")
    first.shutdown(wait=False)

    second = started(database_url)
    try:
        job = second.get_job(JOB)
        assert job is not None
        assert job.func is reminders_job
        assert job.next_run_time.astimezone(UTC).time() == time(3, 0)
    finally:
        second.remove_all_jobs()
        second.shutdown(wait=False)


async def test_scheduling_again_replaces_the_job(database_url: str) -> None:
    scheduler = started(database_url)
    try:
        schedule_daily(scheduler, JOB, reminders_job, at=time(8, 0), timezone="Asia/Dushanbe")
        schedule_daily(scheduler, JOB, reminders_job, at=time(7, 30), timezone="Asia/Dushanbe")

        [job] = scheduler.get_jobs()
        assert job.next_run_time.astimezone(UTC).time() == time(2, 30)
    finally:
        scheduler.remove_all_jobs()
        scheduler.shutdown(wait=False)


@pytest.mark.parametrize(
    ("after", "expected"),
    [
        (datetime(2026, 1, 10, 0, 0, tzinfo=UTC), datetime(2026, 1, 10, 7, 0, tzinfo=UTC)),
        # Summer time in Berlin: the same local hour is another UTC hour.
        (datetime(2026, 7, 10, 0, 0, tzinfo=UTC), datetime(2026, 7, 10, 6, 0, tzinfo=UTC)),
    ],
)
async def test_time_is_local_for_the_user(
    database_url: str, after: datetime, expected: datetime
) -> None:
    scheduler = started(database_url)
    try:
        schedule_daily(scheduler, JOB, reminders_job, at=time(8, 0), timezone="Europe/Berlin")

        job = scheduler.get_job(JOB)
        assert job.trigger.get_next_fire_time(None, after).astimezone(UTC) == expected
    finally:
        scheduler.remove_all_jobs()
        scheduler.shutdown(wait=False)


async def test_reminders_are_checked_every_minute(database_url: str) -> None:
    scheduler = started(database_url)
    try:
        schedule_reminders(scheduler)
        schedule_reminders(scheduler)  # as after every restart

        [job] = scheduler.get_jobs()
        assert job.id == REMINDERS_JOB_ID
        noon = datetime(2026, 3, 6, 12, 0, 1, tzinfo=UTC)
        following = job.trigger.get_next_fire_time(None, noon)
        assert following == datetime(2026, 3, 6, 12, 1, tzinfo=UTC)
    finally:
        scheduler.remove_all_jobs()
        scheduler.shutdown(wait=False)


async def test_build_creates_the_scheduler_without_starting_it() -> None:
    components = build(settings())
    try:
        assert components.scheduler is not None
        assert not components.scheduler.running
    finally:
        await close(components)
