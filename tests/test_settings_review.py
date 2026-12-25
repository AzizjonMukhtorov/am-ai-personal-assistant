"""Review of F-47: a vague time zone, a failed rescheduling and a switch while a message waits.

A time zone the system cannot open ("Europe" is a directory) is refused like any unknown one.
A report is about the period its job was planned for, even if the stored settings already say
another time. A switched off message is not sent by a run that is still waiting for Telegram;
switched on again, it is, also after a restart of the bot.
"""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, time
from typing import Any

import pytest
from aiogram.methods import AnswerCallbackQuery
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from pydantic import ValidationError

from app.ai.client import ToolCall
from app.bot import texts
from app.bot.handlers import commands, messages
from app.bot.handlers import settings as settings_handlers
from app.config import Settings
from app.scheduler.jobs import (
    deadline_job,
    evening_job,
    monthly_report_job,
    morning_job,
    reschedule,
    schedule_monthly_reports,
    weekly_report_job,
)
from app.services.dates import user_timezone
from app.services.uow import UnitOfWork
from tests.test_evening_briefing import Factory, change_settings
from tests.test_forwarded import ForwardHarness
from tests.test_morning_briefing_review import NO_NETWORK, Line
from tests.test_reminders import local
from tests.test_settings import (
    REPORT,
    Bot_,
    Stopped,
    apply,
    bot_with,
    prepare,
    press,
    requests,
    stored,
)
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    FakeAI,
    all_tasks,
    calls_reply,
    create,
    migrated,
    owner_id,
    session_factory,
)
from tests.test_timezone_settings_review import ENV
from tests.test_voice import harness_for as voice_harness
from tests.test_weekly_report import scheduler  # noqa: F401 - pytest fixture

# Names the system fails to open rather than fails to find.
NOT_FILES = ["Europe", "Asia", "x" * 5000]
NOT_FILES_IDS = ["Europe", "Asia", "too long"]


# --- a time zone that is not a file (finding 1) -----------------------------------------------


@pytest.mark.parametrize("zone", NOT_FILES, ids=NOT_FILES_IDS)
async def test_vague_time_zone_does_not_lose_the_message(
    session_factory: Factory,  # noqa: F811
    zone: str,
) -> None:
    harness, spy = bot_with(
        session_factory, create("Купить хлеб"), ToolCall("update_settings", {"timezone": zone})
    )

    await harness.say("купи хлеб и поставь пояс Европы")

    assert [task.title for task in await all_tasks(session_factory)] == ["Купить хлеб"]
    assert len(harness.cards()) == 1
    assert any(texts.TOOL_LABELS["update_settings"] in m.text for m in harness.sent())
    assert (await stored(session_factory)).timezone == "Asia/Dushanbe"
    assert spy.seen == []


@pytest.mark.parametrize("zone", NOT_FILES, ids=NOT_FILES_IDS)
def test_vague_default_time_zone_is_rejected(monkeypatch: pytest.MonkeyPatch, zone: str) -> None:
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("DEFAULT_TIMEZONE", zone)

    with pytest.raises(ValidationError, match="default_timezone"):
        Settings(_env_file=None)  # type: ignore[call-arg]


async def test_vague_stored_time_zone_gives_way_to_the_default(
    session_factory: Factory,  # noqa: F811
) -> None:
    await change_settings(session_factory, timezone="Europe")

    async with UnitOfWork(session_factory, await owner_id(session_factory)) as uow:
        assert (await user_timezone(uow)).key == "Asia/Dushanbe"


# --- the settings are stored, the jobs are not moved (finding 4) --------------------------------

REPORTS = [
    (weekly_report_job, "2026-03-08T19:00", {"weekly_report_time": time(22, 0)}, "2026-03-08"),
    (monthly_report_job, REPORT, {"monthly_report_time": time(12, 0)}, "2026-03-01"),
]


@pytest.mark.parametrize(("job", "moment", "values", "day"), REPORTS, ids=["weekly", "monthly"])
async def test_report_of_a_job_not_moved_is_about_its_own_period(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    job: Any,
    moment: str,
    values: dict[str, time],
    day: str,
) -> None:
    # What the report looks like when nothing was changed.
    bot = await prepare(session_factory, scheduler, monkeypatch)
    [usual] = await bot.run(job, Line(moment))
    scheduler.remove_all_jobs()
    await reschedule(scheduler, session_factory)

    await apply(session_factory, **values)  # and no `reschedule`

    assert await bot.run(job, Line(moment)) == [usual]
    # The next start moves the job to the new time of the same day.
    await reschedule(scheduler, session_factory)
    [new_time] = values.values()
    assert await bot.run(job, Line(f"{day}T{new_time:%H:%M}")) == []


async def test_report_after_the_last_one_is_not_skipped(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = await prepare(session_factory, scheduler, monkeypatch)
    await bot.run(monthly_report_job, Line("2026-02-01T09:00"))

    await apply(session_factory, monthly_report_time=time(12, 0))

    [text] = await bot.run(monthly_report_job, Line(REPORT))
    assert "февраль 2026" in text


async def test_month_is_counted_in_the_time_zone_of_the_job(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await change_settings(session_factory, monthly_report_time=time(1, 0))
    bot = await prepare(session_factory, scheduler, monkeypatch)

    # It is still 28 February there when the job runs.
    await apply(session_factory, timezone="Europe/Berlin")

    [text] = await bot.run(monthly_report_job, Line("2026-03-01T01:00"))
    assert "февраль 2026" in text


# --- switched off while it waits for Telegram (finding 5) ---------------------------------------

SWITCHED = [
    (morning_job, "2026-03-06T08:00", "morning_briefing_enabled"),
    (evening_job, "2026-03-06T20:00", "evening_briefing_enabled"),
    (weekly_report_job, "2026-03-08T19:00", "weekly_report_enabled"),
    (monthly_report_job, REPORT, "monthly_report_enabled"),
]
SWITCHED_IDS = ["morning", "evening", "weekly", "monthly"]


def on_waits(*steps: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
    """The steps, one per pause of the job; nothing happens in the later pauses."""
    left = list(steps)

    async def step() -> None:
        if left:
            await left.pop(0)()

    return step


def switch(bot: Bot_, name: str, on: bool) -> Callable[[], Awaitable[None]]:
    async def change() -> None:
        await bot.change(**{name: on})

    return change


async def stop() -> None:
    raise Stopped


@pytest.mark.parametrize(("job", "moment", "name"), SWITCHED, ids=SWITCHED_IDS)
async def test_message_switched_off_during_the_wait_is_not_sent(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    job: Any,
    moment: str,
    name: str,
) -> None:
    bot = await prepare(session_factory, scheduler, monkeypatch)
    line = Line(moment, NO_NETWORK)
    line.on_wait = on_waits(switch(bot, name, False))

    assert await bot.run(job, line) == []
    assert len(line.attempts) == 1


@pytest.mark.parametrize(("job", "moment", "name"), SWITCHED, ids=SWITCHED_IDS)
async def test_message_switched_on_again_during_the_wait_is_sent_once(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    job: Any,
    moment: str,
    name: str,
) -> None:
    bot = await prepare(session_factory, scheduler, monkeypatch)
    line = Line(moment, NO_NETWORK)
    line.on_wait = on_waits(switch(bot, name, False), switch(bot, name, True))

    assert len(await bot.run(job, line)) == 1
    assert await bot.run(job, Line(moment)) == []


@pytest.mark.parametrize(("job", "moment", "name"), SWITCHED, ids=SWITCHED_IDS)
async def test_switched_off_message_of_a_job_not_removed_is_not_sent(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    job: Any,
    moment: str,
    name: str,
) -> None:
    bot = await prepare(session_factory, scheduler, monkeypatch)
    await apply(session_factory, **{name: False})  # and no `reschedule`

    assert await bot.run(job, Line(moment)) == []


async def test_deadline_message_does_not_depend_on_the_evening_briefing(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = await prepare(session_factory, scheduler, monkeypatch)
    line = Line("2026-03-06T20:00", NO_NETWORK)
    line.on_wait = on_waits(switch(bot, "evening_briefing_enabled", False))

    assert len(await bot.run(deadline_job, line)) == 1


# --- off, on and a restart while the monthly report waits (finding 6) ---------------------------


def monthly(plan: AsyncIOScheduler) -> list[Any]:
    return [job for job in plan.get_jobs() if job.id.startswith("monthly_report")]


@pytest.mark.parametrize(
    ("new_time", "planned"),
    [(None, REPORT), (time(10, 0), "2026-03-01T10:00")],
    ids=["same time", "new time"],
)
async def test_report_switched_off_and_on_survives_a_restart(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    new_time: time | None,
    planned: str,
) -> None:
    bot = await prepare(session_factory, scheduler, monkeypatch)
    line = Line(REPORT, forever=NO_NETWORK)

    async def on() -> None:
        moved = {} if new_time is None else {"monthly_report_time": new_time}
        await bot.change(monthly_report_enabled=True, **moved)
        [job] = monthly(scheduler)
        assert job.next_run_time > datetime.now(UTC)  # nothing in the past while it runs

    line.on_wait = on_waits(switch(bot, "monthly_report_enabled", False), on, stop)
    with pytest.raises(Stopped):
        await bot.run(monthly_report_job, line)

    restarted = Line("2026-03-01T15:00")
    await schedule_monthly_reports(scheduler, session_factory, clock=restarted)

    [job] = monthly(scheduler)
    assert job.next_run_time == local(planned)  # less than a day ago: it runs
    [text] = await bot.run(monthly_report_job, restarted)
    assert "февраль 2026" in text


async def test_report_left_switched_off_is_over_when_the_wait_ends(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = await prepare(session_factory, scheduler, monkeypatch)
    line = Line(REPORT, NO_NETWORK)

    async def off() -> None:
        await bot.change(monthly_report_enabled=False)
        assert all(job.next_run_time is None for job in monthly(scheduler))  # it will not run

    line.on_wait = on_waits(off)
    await bot.run(monthly_report_job, line)
    assert monthly(scheduler) == []

    await bot.change(monthly_report_enabled=True)
    await schedule_monthly_reports(scheduler, session_factory, clock=Line("2026-03-02T08:00"))
    [job] = monthly(scheduler)
    assert not job.kwargs.get("unfinished")
    assert job.next_run_time > datetime.now(UTC)


async def test_report_switched_off_at_a_restart_has_no_job(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = await prepare(session_factory, scheduler, monkeypatch)
    line = Line(REPORT, forever=NO_NETWORK)
    line.on_wait = on_waits(switch(bot, "monthly_report_enabled", False), stop)
    with pytest.raises(Stopped):
        await bot.run(monthly_report_job, line)

    await schedule_monthly_reports(scheduler, session_factory, clock=Line("2026-03-01T15:00"))

    assert monthly(scheduler) == []


# --- requirements that had no test --------------------------------------------------------------


async def no_scheduler() -> None:
    raise RuntimeError("the job store is gone")


async def test_failed_rescheduling_is_told_after_a_phrase(session_factory: Factory) -> None:  # noqa: F811
    harness, _ = bot_with(
        session_factory, ToolCall("update_settings", {"morning_briefing_time": "07:00"})
    )
    harness.dispatcher.workflow_data["reschedule"] = no_scheduler

    await harness.say("утренний брифинг в 7")

    assert (await stored(session_factory)).morning_briefing_time == time(7, 0)
    saved, warning = harness.sent()
    assert "07:00" in saved.text
    assert warning.text == texts.SCHEDULE_FAILED


async def test_failed_rescheduling_is_told_after_a_button(session_factory: Factory) -> None:  # noqa: F811
    harness, _ = bot_with(session_factory)
    harness.dispatcher.workflow_data["reschedule"] = no_scheduler

    await press(harness, "set:at:morning:0700")

    assert (await stored(session_factory)).morning_briefing_time == time(7, 0)
    [answer] = requests(harness, AnswerCallbackQuery)
    assert answer.text == texts.SCHEDULE_FAILED and answer.show_alert


async def test_voice_message_moves_the_schedule(session_factory: Factory) -> None:  # noqa: F811
    harness = voice_harness(
        session_factory, ToolCall("update_settings", {"morning_briefing_time": "07:00"})
    )
    seen: list[time] = []

    async def spy() -> None:
        seen.append((await stored(session_factory)).morning_briefing_time)

    harness.dispatcher.workflow_data["reschedule"] = spy

    await harness.voice()

    assert seen == [time(7, 0)]


async def test_forwarded_settings_command_is_data(session_factory: Factory) -> None:  # noqa: F811
    harness = ForwardHarness(session_factory, FakeAI(calls_reply(create("Посмотреть настройки"))))
    # The routers in the order of the application: commands before messages.
    harness.dispatcher.sub_routers.clear()
    command_router = commands.create_router()
    command_router.include_router(settings_handlers.create_router())
    harness.dispatcher.include_router(command_router)
    harness.dispatcher.include_router(messages.create_router())

    await harness.forward("/settings")

    assert len(harness.ai.requests) == 1
    assert not any(texts.SETTINGS_TITLE in message.text for message in harness.sent())
    assert [task.title for task in await all_tasks(session_factory)] == ["Посмотреть настройки"]
