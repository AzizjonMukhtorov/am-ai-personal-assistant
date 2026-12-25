"""F-46: once a month the owner gets the figures of the past month and a short conclusion.

The report is the weekly one (F-45) over the calendar month, in the owner's time zone,
before the month of its planned time. The job runs on `monthly_report_day` at
`monthly_report_time` (the 1st at 09:00 by default) and is gone when the report is off.
"""

from datetime import UTC, time
from types import SimpleNamespace
from typing import Any

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMessage
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.main import start_scheduler
from app.scheduler import jobs
from app.scheduler.jobs import (
    JobContext,
    configure,
    monthly_report_job,
    schedule_monthly_reports,
    send_monthly_report,
)
from app.scheduler.service import create_scheduler
from app.services.clock import FixedClock
from tests.test_evening_briefing import Factory, change_settings
from tests.test_morning_briefing_review import Line
from tests.test_reminders import local
from tests.test_search_tasks import add
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    FakeAI,
    Harness,
    migrated,
    owner_id,
    session_factory,
)
from tests.test_weekly_report import (
    CONCLUSION,
    answer,
    created,
    done,
    project,
    scheduler,  # noqa: F401 - pytest fixture
    section,
    silent,
)
from tests.test_whitelist import OWNER_ID

REPORT = "2026-03-01T09:00"


async def report(factory: Factory, ai: FakeAI | None = None, moment: str = REPORT) -> SendMessage:
    ai = ai or silent()
    harness = Harness(factory, ai)
    await send_monthly_report(
        harness.bot,
        factory,
        await owner_id(factory),
        ai=ai,
        clock=FixedClock(local(moment)),
    )
    [message] = harness.sent()
    return message


# --- the month --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("moment", "before", "first", "last", "after", "title"),
    [
        (
            "2026-03-01T09:00",  # 28 days
            "2026-01-31T23:59",
            "2026-02-01T00:00",
            "2026-02-28T23:59",
            "2026-03-01T00:00",
            "февраль 2026",
        ),
        (
            "2028-03-01T09:00",  # a leap year
            "2028-01-31T23:59",
            "2028-02-01T00:00",
            "2028-02-29T23:59",
            "2028-03-01T00:00",
            "февраль 2028",
        ),
        (
            "2026-05-01T09:00",  # 30 days
            "2026-03-31T23:59",
            "2026-04-01T00:00",
            "2026-04-30T23:59",
            "2026-05-01T00:00",
            "апрель 2026",
        ),
        (
            "2027-01-01T09:00",  # the month of the year before
            "2026-11-30T23:59",
            "2026-12-01T00:00",
            "2026-12-31T23:59",
            "2027-01-01T00:00",
            "декабрь 2026",
        ),
    ],
    ids=["february", "leap february", "april", "december"],
)
async def test_report_is_about_the_past_calendar_month(
    session_factory: Factory,  # noqa: F811
    moment: str,
    before: str,
    first: str,
    last: str,
    after: str,
    title: str,
) -> None:
    # Each edge has its own category and its own number of tasks: a shifted month cannot
    # lose as many as it gains.
    await done(session_factory, "Раньше месяца", before, category="Finance")
    await done(session_factory, "Первая", first, category="Teaching")
    await done(session_factory, "Последняя", last, category="Personal")
    for _ in range(3):
        await done(session_factory, "Следующая", after, category="Finance")

    message = await report(session_factory, moment=moment)

    assert message.chat_id == OWNER_ID
    assert message.parse_mode == "HTML"
    assert message.reply_markup is None
    assert f"Итоги месяца</b>\n{title}\n" in message.text
    assert "Сделано: 2" in message.text
    assert section(message.text, "По категориям").splitlines()[1:] == [
        "• Personal — 1",
        "• Teaching — 1",
    ]


async def test_month_is_counted_in_the_users_time_zone(
    session_factory: Factory,  # noqa: F811
) -> None:
    await change_settings(session_factory, timezone="America/New_York")
    # `local` is Dushanbe time, ten hours ahead of New York.
    await done(session_factory, "Ещё январь", "2026-02-01T09:00")
    await done(session_factory, "Уже февраль", "2026-02-01T11:00")
    await done(session_factory, "Вечер февраля", "2026-03-01T01:00")
    await done(session_factory, "Конец февраля", "2026-03-01T09:00")

    message = await report(session_factory, moment="2026-03-01T19:00")  # 09:00 in New York

    assert "февраль 2026" in message.text
    assert "Сделано: 3" in message.text


async def test_late_report_is_about_the_planned_month(
    session_factory: Factory,  # noqa: F811
) -> None:
    await change_settings(session_factory, monthly_report_day=28, monthly_report_time=time(23, 30))
    await done(session_factory, "Январская", "2026-01-15T12:00")
    for _ in range(2):
        await done(session_factory, "Февральская", "2026-02-15T12:00")

    # Planned for 28 February 23:30, sent after midnight: still the report of February's run.
    message = await report(session_factory, moment="2026-03-01T00:20")

    assert "январь 2026" in message.text
    assert "Сделано: 1" in message.text


# --- the figures ------------------------------------------------------------------------------


async def test_old_done_and_open_tasks_are_not_in_the_figures(
    session_factory: Factory,  # noqa: F811
) -> None:
    school = await project(session_factory, "Школа")
    site = await project(session_factory, "Сайт")
    await done(session_factory, "Урок", "2026-02-02T12:00", category="Teaching", projects=[school])
    await done(session_factory, "Давняя", "2025-11-10T12:00", category="Teaching", projects=[site])
    await add(session_factory, "Открытая", category="Personal", projects=[site])

    message = await report(session_factory)

    assert "Сделано: 1" in message.text
    assert section(message.text, "По категориям").splitlines()[1:] == ["• Teaching — 1"]
    assert section(message.text, "По проектам").splitlines()[1:] == ["• Школа — 1"]
    assert "Давняя" not in message.text


async def test_overdue_and_longest_waiting_tasks_are_in_the_report(
    session_factory: Factory,  # noqa: F811
) -> None:
    await created(
        session_factory,
        await add(session_factory, "Долг <1>", due="2026-02-20"),
        "2026-01-30T12:00",
    )
    await created(session_factory, await add(session_factory, "Свежая"), "2026-02-27T12:00")

    message = await report(session_factory)

    assert "Просрочено: 1" in message.text
    assert section(message.text, "Висят дольше всего").splitlines()[1:] == [
        "• Долг &lt;1&gt; — 30 дн.",
        "• Свежая — 2 дн.",
    ]


async def test_month_without_anything_is_a_short_message(
    session_factory: Factory,  # noqa: F811
) -> None:
    await done(session_factory, "Давняя", "2026-01-05T12:00")
    ai = answer()

    message = await report(session_factory, ai)

    assert "февраль 2026" in message.text
    assert "ничего не сделано, и открытых задач нет" in message.text
    assert len(message.text) < 150
    assert ai.requests == []


# --- the conclusion ---------------------------------------------------------------------------


async def test_conclusion_of_the_model_about_the_month_is_added(
    session_factory: Factory,  # noqa: F811
) -> None:
    await done(session_factory, "Урок", "2026-02-10T12:00", category="Teaching")
    ai = answer()

    message = await report(session_factory, ai)

    assert "Неделя прошла &lt;ровно&gt; &amp; спокойно." in message.text
    [(messages, tools)] = ai.requests
    assert tools == []
    system, facts = (m["content"] for m in messages)
    assert "месяца" in system and "недел" not in system
    assert "Сделано: 1" in facts and "Teaching — 1" in facts


async def test_report_comes_without_the_conclusion(
    session_factory: Factory,  # noqa: F811
) -> None:
    await done(session_factory, "Урок", "2026-02-10T12:00")

    message = await report(session_factory, silent())

    assert "Сделано: 1" in message.text
    assert "Вывод" not in message.text and CONCLUSION not in message.text


async def test_network_failure_is_tried_again_without_asking_the_model_twice(
    session_factory: Factory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await done(session_factory, "Урок", "2026-02-10T12:00")
    method = SendMessage(chat_id=OWNER_ID, text="")
    line: Any = Line(REPORT, TelegramNetworkError(method, "no network"))
    monkeypatch.setattr(jobs, "sleep", line.sleep)
    ai: Any = answer()

    await send_monthly_report(
        line, session_factory, await owner_id(session_factory), ai=ai, clock=line
    )

    assert len(line.attempts) == 2 and len(ai.requests) == 1
    [text] = line.texts
    assert "Сделано: 1" in text


# --- the schedule -----------------------------------------------------------------------------


async def test_job_runs_on_the_1st_at_9_in_the_users_time_zone(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
) -> None:
    user_id = await owner_id(session_factory)

    await schedule_monthly_reports(scheduler, session_factory)

    [job] = scheduler.get_jobs()
    assert (job.id, job.func, job.args) == (
        f"monthly_report:{user_id}",
        monthly_report_job,
        (user_id,),
    )
    run = job.next_run_time.astimezone(UTC)
    assert (run.day, run.time()) == (1, time(4, 0))  # 09:00 in Dushanbe

    await change_settings(
        session_factory, monthly_report_day=15, monthly_report_time=time(18, 30), timezone="UTC"
    )
    await schedule_monthly_reports(scheduler, session_factory)

    [job] = scheduler.get_jobs()
    run = job.next_run_time.astimezone(UTC)
    assert (run.day, run.time()) == (15, time(18, 30))


async def test_switched_off_report_has_no_job(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
) -> None:
    await change_settings(session_factory, monthly_report_enabled=False)
    await schedule_monthly_reports(scheduler, session_factory)  # nothing to remove yet
    assert scheduler.get_jobs() == []

    await change_settings(session_factory, monthly_report_enabled=True)
    await schedule_monthly_reports(scheduler, session_factory)
    assert len(scheduler.get_jobs()) == 1

    await change_settings(session_factory, monthly_report_enabled=False)
    await schedule_monthly_reports(scheduler, session_factory)
    assert scheduler.get_jobs() == []


async def test_report_is_scheduled_when_the_bot_starts(
    session_factory: Factory,  # noqa: F811
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jobs, "_context", None)
    user_id = await owner_id(session_factory)
    scheduler = create_scheduler(database_url)  # noqa: F811
    components: Any = SimpleNamespace(
        bot=Harness(session_factory, silent()).bot,
        session_factory=session_factory,
        scheduler=scheduler,
        ai=silent(),
    )
    settings: Any = SimpleNamespace(owner_telegram_id=OWNER_ID, default_timezone="Asia/Dushanbe")
    try:
        await start_scheduler(components, settings)
        assert f"monthly_report:{user_id}" in {job.id for job in scheduler.get_jobs()}
    finally:
        scheduler.remove_all_jobs()
        scheduler.shutdown(wait=False)


async def test_scheduled_job_sends_the_report_with_the_model(
    session_factory: Factory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jobs, "_context", None)
    await add(session_factory, "Открытая")
    ai: Any = answer()
    harness = Harness(session_factory, ai)
    configure(JobContext(bot=harness.bot, session_factory=session_factory, ai=ai))

    await monthly_report_job(await owner_id(session_factory))

    [message] = harness.sent()
    assert "Итоги месяца" in message.text and "Открытая" in message.text
    assert len(ai.requests) == 1
