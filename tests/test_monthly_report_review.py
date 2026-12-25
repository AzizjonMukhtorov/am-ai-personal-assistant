"""Review of F-46: what the tests of the weekly and monthly reports did not protect."""

import logging
from datetime import UTC, date

import pytest

from app.ai.prompts import build_report_messages
from app.services.clock import FixedClock
from app.services.reports.service import monthly_report, weekly_report
from app.services.results import MonthlyReport, WeeklyReport
from app.services.uow import UnitOfWork
from tests import test_monthly_report, test_weekly_report
from tests.test_reminders import local
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    migrated,
    owner_id,
    session_factory,
)
from tests.test_weekly_report import Factory, done


def test_model_is_told_which_period_the_figures_are_for() -> None:
    figures = {"done": 1, "by_category": [], "by_project": [], "overdue": 0, "waiting": []}
    week = WeeklyReport(first_day=date(2026, 3, 1), last_day=date(2026, 3, 8), **figures)
    month = MonthlyReport(first_day=date(2026, 2, 1), last_day=date(2026, 2, 28), **figures)

    of_week = build_report_messages(week)[0]["content"]
    of_month = build_report_messages(month)[0]["content"]

    assert "цифры недели" in of_week and "месяц" not in of_week
    assert "цифры месяца" in of_month and "недел" not in of_month


async def test_empty_report_names_its_own_period(
    session_factory: Factory,  # noqa: F811
) -> None:
    week = await test_weekly_report.report(session_factory)
    month = await test_monthly_report.report(session_factory)

    assert " неделю ничего не сделано, и открытых задач нет" in week.text
    assert " месяц ничего не сделано, и открытых задач нет" in month.text


async def test_period_is_local_when_the_moment_is_in_utc(
    session_factory: Factory,  # noqa: F811
) -> None:
    await done(session_factory, "Январская", "2026-01-15T12:00")
    for day in (10, 28):
        await done(session_factory, "Февральская", f"2026-02-{day}T12:00")
    # Already 1 March in Dushanbe, still 28 February in UTC.
    until = local("2026-03-01T00:30").astimezone(UTC)
    assert until.date() == date(2026, 2, 28)

    async with UnitOfWork(
        session_factory, await owner_id(session_factory), clock=FixedClock(until)
    ) as uow:
        month = await monthly_report(uow, until)
        week = await weekly_report(uow, until)

    assert (month.first_day, month.last_day, month.done) == (
        date(2026, 2, 1),
        date(2026, 2, 28),
        2,
    )
    assert (week.first_day, week.last_day, week.done) == (date(2026, 2, 22), date(2026, 3, 1), 1)


async def test_log_tells_the_reports_apart(
    session_factory: Factory,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="app.scheduler.jobs")

    await test_weekly_report.report(session_factory)
    await test_monthly_report.report(session_factory)

    sent = [r for r in caplog.records if r.getMessage() == "daily message sent"]
    assert [getattr(record, "action", None) for record in sent] == [
        "weekly_report",
        "monthly_report",
    ]
