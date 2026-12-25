"""The monthly report switched on in its day, after its time (F-46).

The owner's decision of 2026-12-25: if the report of this month is not sent yet and is less
than a day late, it comes at once and only once.
"""

from datetime import UTC, datetime, time
from typing import Any

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import text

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
    """The bot in March 2026 with an owner it has known since January."""

    async def switch(self, moment: str, *, on: bool, start: bool = False, **values: Any) -> None:
        await apply(self.factory, monthly_report_enabled=on, **values)
        await self.schedule(moment, start=start)

    async def schedule(self, moment: str, *, start: bool = False) -> None:
        await schedule_monthly_reports(
            self.scheduler, self.factory, clock=Line(moment), restore_unfinished=start
        )

    def next_run(self) -> datetime:
        [job] = monthly(self.scheduler)
        assert isinstance(job.next_run_time, datetime)
        return job.next_run_time

    def due_at_once(self) -> bool:
        """The scheduler runs a job with a time in the past at once, if it is not a day late."""
        return self.next_run() < datetime.now(UTC)


async def known_since(factory: Factory, moment: str) -> None:
    async with factory() as session:
        await session.execute(
            text("UPDATE users SET created_at = :at").bindparams(at=local(moment))
        )
        await session.commit()


@pytest.fixture
async def bot(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> Calendar:
    await prepare(session_factory, scheduler, monkeypatch)
    await known_since(session_factory, "2026-01-10T12:00")
    calendar = Calendar(session_factory, scheduler, monkeypatch)
    [job] = monthly(scheduler)
    job.modify(next_run_time=local(REPORT))
    return calendar


@pytest.mark.parametrize("moment", ["2026-03-01T09:01", "2026-03-01T18:00", "2026-03-02T08:59"])
async def test_report_switched_on_late_comes_at_once_and_only_once(
    bot: Calendar, moment: str
) -> None:
    await bot.switch("2026-02-20T12:00", on=False)
    assert monthly(bot.scheduler) == []

    await bot.switch(moment, on=True)
    assert bot.next_run() == local(REPORT)

    [report] = await bot.run(monthly_report_job, Line(moment))
    assert "февраль 2026" in report

    # Off and on again the same day.
    await bot.switch(moment, on=False)
    await bot.switch(moment, on=True)
    assert await bot.run(monthly_report_job, Line(moment)) == []


async def test_new_time_given_with_the_switch_counts(bot: Calendar) -> None:
    await bot.switch("2026-02-20T12:00", on=False)

    await bot.switch("2026-03-01T12:00", on=True, monthly_report_time=time(11, 0))

    assert bot.next_run() == local("2026-03-01T11:00")


async def test_report_sent_before_it_was_switched_off_does_not_come_again(bot: Calendar) -> None:
    assert len(await bot.run(monthly_report_job, Line(REPORT))) == 1

    await bot.switch("2026-03-01T10:00", on=False)
    await bot.switch("2026-03-01T11:00", on=True)

    assert await bot.run(monthly_report_job, Line("2026-03-01T11:00")) == []


@pytest.mark.parametrize(
    "moment",
    ["2026-03-01T08:00", "2026-03-02T09:00", "2026-03-15T12:00"],
    ids=["still ahead", "a day late", "middle of the month"],
)
async def test_otherwise_the_next_one_is_waited_for(bot: Calendar, moment: str) -> None:
    await bot.switch("2026-02-20T12:00", on=False)

    await bot.switch(moment, on=True)

    assert not bot.due_at_once()


async def test_report_waiting_for_telegram_is_not_started_again(bot: Calendar) -> None:
    line = Line(REPORT, NO_NETWORK)
    seen: list[bool] = []

    async def off_and_on() -> None:
        await bot.switch("2026-03-01T09:30", on=False)
        await bot.switch("2026-03-01T09:40", on=True)
        seen.append(bot.due_at_once())

    line.on_wait = off_and_on

    assert len(await bot.run(monthly_report_job, line)) == 1
    assert seen == [False]


async def test_switched_on_but_not_scheduled_comes_after_a_restart(bot: Calendar) -> None:
    await bot.switch("2026-02-20T12:00", on=False)
    await apply(bot.factory, monthly_report_enabled=True)  # and the schedule was not updated

    await bot.schedule("2026-03-01T12:00", start=True)

    assert bot.next_run() == local(REPORT)
    assert len(await bot.run(monthly_report_job, Line("2026-03-01T12:00"))) == 1


@pytest.mark.parametrize("start", [True, False], ids=["start", "switch"])
async def test_owner_who_came_after_the_time_gets_no_report(bot: Calendar, start: bool) -> None:
    # The first start of the bot is not switching the report on: there was no February here.
    await bot.switch("2026-02-20T12:00", on=False)
    await known_since(bot.factory, "2026-03-01T10:00")

    await bot.switch("2026-03-01T12:00", on=True, start=start)

    assert not bot.due_at_once()
