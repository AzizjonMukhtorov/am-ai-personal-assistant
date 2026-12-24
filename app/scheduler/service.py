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

# A job missed for longer (the bot was off) is not run late.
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
    """Run the function every day at the local time; the job with this ID is replaced."""
    scheduler.add_job(
        function,
        CronTrigger(hour=at.hour, minute=at.minute, timezone=ZoneInfo(timezone)),
        args=list(args),
        id=job_id,
        replace_existing=True,
    )
