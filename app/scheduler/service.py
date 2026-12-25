"""APScheduler with its jobs in PostgreSQL (table `apscheduler_jobs`), ADR-007.

Jobs are stored by the name of their function, so it must be a module-level one, and
survive a restart. Times are given in the user's time zone.
"""

from collections.abc import Callable, Sequence
from datetime import time
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import make_url

# A job missed for longer (the bot was off) is not run late, unless it has its own limit.
MISFIRE_GRACE_SECONDS = 60 * 60


def create_scheduler(database_url: str) -> AsyncIOScheduler:
    """A scheduler over the application's database; nothing connects before `start`."""
    # The job store is synchronous and asyncpg is not, so it gets its own driver.
    url = make_url(database_url).set(drivername="postgresql+psycopg")
    store = SQLAlchemyJobStore(url=url, engine_options={"pool_pre_ping": True, "pool_size": 1})
    return AsyncIOScheduler(
        jobstores={"default": store},
        job_defaults={
            "coalesce": True,
            "max_instances": 1,
            "misfire_grace_time": MISFIRE_GRACE_SECONDS,
        },
        timezone=ZoneInfo("UTC"),
    )


def schedule_daily(
    scheduler: AsyncIOScheduler,
    job_id: str,
    function: Callable[..., Any],
    *,
    at: time,
    timezone: str,
    args: Sequence[Any] = (),
) -> None:
    """Run the function every day at the local time; the job with this ID is replaced.

    A job that would stay the same is left alone: replacing it at a restart would lose a
    run missed while the bot was off.
    """
    trigger = CronTrigger(hour=at.hour, minute=at.minute, timezone=ZoneInfo(timezone))
    _schedule(scheduler, job_id, function, trigger, timezone, args)


def schedule_weekly(
    scheduler: AsyncIOScheduler,
    job_id: str,
    function: Callable[..., Any],
    *,
    weekday: int,
    at: time,
    timezone: str,
    args: Sequence[Any] = (),
) -> None:
    """Like `schedule_daily`, on one ISO weekday (1 = Monday ... 7 = Sunday)."""
    trigger = CronTrigger(
        day_of_week=weekday - 1,  # APScheduler counts from Monday = 0
        hour=at.hour,
        minute=at.minute,
        timezone=ZoneInfo(timezone),
    )
    _schedule(scheduler, job_id, function, trigger, timezone, args)


def schedule_monthly(
    scheduler: AsyncIOScheduler,
    job_id: str,
    function: Callable[..., Any],
    *,
    day: int,
    at: time,
    timezone: str,
    args: Sequence[Any] = (),
    grace_seconds: int = MISFIRE_GRACE_SECONDS,
) -> None:
    """Like `schedule_daily`, on one day of the month (1 ... 28, so no month lacks it)."""
    trigger = CronTrigger(day=day, hour=at.hour, minute=at.minute, timezone=ZoneInfo(timezone))
    _schedule(scheduler, job_id, function, trigger, timezone, args, grace_seconds)


def _schedule(
    scheduler: AsyncIOScheduler,
    job_id: str,
    function: Callable[..., Any],
    trigger: CronTrigger,
    timezone: str,
    args: Sequence[Any],
    grace_seconds: int = MISFIRE_GRACE_SECONDS,
) -> None:
    stored = scheduler.get_job(job_id)
    if (
        stored is not None
        and (stored.func, stored.args) == (function, tuple(args))
        and (str(stored.trigger), str(stored.trigger.timezone)) == (str(trigger), timezone)
    ):
        if stored.misfire_grace_time != grace_seconds:  # stored by an older version
            stored.modify(misfire_grace_time=grace_seconds)
        return
    scheduler.add_job(
        function,
        trigger,
        args=list(args),
        # The job's own notes (what was sent, what is unfinished) outlive a new time.
        kwargs=None if stored is None else dict(stored.kwargs),
        id=job_id,
        misfire_grace_time=grace_seconds,
        replace_existing=True,
    )
