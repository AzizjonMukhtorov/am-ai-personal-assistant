"""The monthly report whose time a change of settings has put into the past (F-46, F-47).

The owner's decision: if the report of this month was still to come, and by the new time or
in the new time zone its moment is already gone, less than a day ago, it comes at once and
only once. A report that is sent, or is waiting for Telegram, is not started again.
"""

from datetime import UTC, datetime, time
from typing import Any

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.scheduler.jobs import monthly_report_job, schedule_monthly_reports
from tests.test_evening_briefing import Factory
from tests.test_morning_briefing_review import NO_NETWORK, Line
from tests.test_reminders import local
from tests.test_settings import Bot_, apply, prepare
from tests.test_settings_review import monthly
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    migrated,
    owner_id,
    session_factory,
)
from tests.test_weekly_report import scheduler  # noqa: F401 - pytest fixture

REPORT = "2026-03-01T09:00"


class Calendar(Bot_):
    """The bot on a day of March 2026: the jobs' next runs are counted from that day."""

    async def waiting_for(self, next_run: str) -> None:
        [job] = monthly(self.scheduler)
        job.modify(next_run_time=local(next_run))

    async def change_at(self, moment: str, *, start: bool = False, **values: Any) -> datetime:
        """Change the settings at the moment; the next run of the monthly report after it."""
        await apply(self.factory, **values)
        await schedule_monthly_reports(
            self.scheduler, self.factory, clock=Line(moment), restore_unfinished=start
        )
        [job] = monthly(self.scheduler)
        assert isinstance(job.next_run_time, datetime)
        return job.next_run_time


@pytest.fixture
async def bot(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> Calendar:
    await prepare(session_factory, scheduler, monkeypatch)
    calendar = Calendar(session_factory, scheduler, monkeypatch)
    await calendar.waiting_for(REPORT)
    return calendar


def is_ahead(moment: datetime) -> bool:
    """Counted from the real day, as for any job that is not to run now."""
    return moment > datetime.now(UTC)


# Changed at, the change, the time the report should have come at.
OVERTAKEN = [
    ("2026-03-01T08:30", {"monthly_report_time": time(7, 0)}, "2026-03-01T07:00"),
    ("2026-03-01T06:00", {"timezone": "Asia/Tokyo"}, "2026-03-01T05:00"),
    # Already the 1st there, still 28 February here.
    (
        "2026-02-28T23:00",
        {"timezone": "Pacific/Kiritimati", "monthly_report_time": time(7, 0)},
        "2026-02-28T22:00",
    ),
]
IDS = ["earlier time", "zone to the east", "next day there"]


@pytest.mark.parametrize(("moment", "values", "planned"), OVERTAKEN, ids=IDS)
async def test_overtaken_report_comes_at_once_and_only_once(
    bot: Calendar, moment: str, values: dict[str, Any], planned: str
) -> None:
    # The scheduler runs a job with a time in the past at once, if it is less than a day late.
    assert await bot.change_at(moment, **values) == local(planned)

    [text] = await bot.run(monthly_report_job, Line(moment))
    assert "февраль 2026" in text

    await bot.waiting_for("2026-04-01T09:00")  # what the scheduler does with a job it ran
    for again in (time(6, 0), time(10, 0)):
        await bot.change_at("2026-03-01T12:00", monthly_report_time=again)
        assert await bot.run(monthly_report_job, Line("2026-03-01T12:00")) == []


async def test_time_that_is_still_ahead_is_waited_for(bot: Calendar) -> None:
    assert is_ahead(await bot.change_at("2026-03-01T07:30", monthly_report_time=time(8, 0)))


async def test_zone_to_the_west_only_moves_the_report(bot: Calendar) -> None:
    assert is_ahead(await bot.change_at("2026-03-01T08:30", timezone="Europe/Berlin"))


@pytest.mark.parametrize(
    ("moment", "at_once"),
    [("2026-03-02T08:29", True), ("2026-03-02T08:30", False), ("2026-03-04T08:00", False)],
    ids=["almost a day", "a day", "days"],
)
async def test_report_more_than_a_day_late_is_not_sent(
    bot: Calendar, moment: str, at_once: bool
) -> None:
    # The bot was off since before 09:00, and the new time was stored but not scheduled.
    next_run = await bot.change_at(moment, monthly_report_time=time(8, 30), start=True)

    assert (next_run == local("2026-03-01T08:30")) is at_once
    assert is_ahead(next_run) is not at_once


async def test_report_sent_this_month_is_not_sent_by_two_changes(bot: Calendar) -> None:
    assert len(await bot.run(monthly_report_job, Line(REPORT))) == 1
    await bot.waiting_for("2026-04-01T09:00")

    # Later than now, and then earlier than now.
    await bot.change_at("2026-03-01T10:00", monthly_report_time=time(15, 0))
    await bot.waiting_for("2026-03-01T15:00")
    await bot.change_at("2026-03-01T11:00", monthly_report_time=time(8, 0))

    assert await bot.run(monthly_report_job, Line("2026-03-01T11:00")) == []


async def test_other_changes_later_in_the_month_do_not_bring_it_back(bot: Calendar) -> None:
    # The run of the 1st is over, sent or not: only a report still to come is overtaken.
    await bot.waiting_for("2026-04-01T09:00")

    assert is_ahead(await bot.change_at("2026-03-01T18:00", monthly_report_time=time(8, 0)))


async def test_report_waiting_for_telegram_is_not_started_again(bot: Calendar) -> None:
    line = Line(REPORT, NO_NETWORK)
    seen: list[datetime] = []

    async def change() -> None:
        await bot.waiting_for("2026-03-01T12:00")  # moved by a change before this one
        seen.append(await bot.change_at("2026-03-01T09:30", monthly_report_time=time(8, 0)))

    line.on_wait = change

    assert len(await bot.run(monthly_report_job, line)) == 1
    [next_run] = seen
    assert is_ahead(next_run)
