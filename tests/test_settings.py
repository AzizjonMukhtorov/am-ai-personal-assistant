"""F-47: the settings are changed by a phrase or in `/settings`, and the schedule follows.

A new time moves the job, a switched off message loses it, a new time zone moves every job
of the user. The schedule is changed only after the change is stored. The evening briefing
cannot be put between 00:00 and 05:00 (the owner's decision); the service checks it.

A change never sends again what was already sent today (this month for the monthly report),
and does not lose a monthly report that waits for Telegram.
"""

from datetime import UTC, datetime, time, timedelta
from typing import Any

import pytest
from aiogram.methods import AnswerCallbackQuery, EditMessageText
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select

from app.ai.client import AIReply, ToolCall
from app.bot.handlers import settings as settings_handlers
from app.db.models import UserSettings
from app.main import build, close
from app.scheduler import jobs
from app.scheduler.jobs import (
    JobContext,
    configure,
    deadline_job,
    evening_job,
    monthly_report_job,
    morning_job,
    reschedule,
    schedule_monthly_reports,
    weekly_report_job,
)
from app.services.assistant import execute_calls
from app.services.errors import InvalidInput, NightEveningTime
from app.services.settings.service import UpdateSettingsData, update_settings
from app.services.uow import UnitOfWork
from tests.test_evening_briefing import Factory
from tests.test_main import settings
from tests.test_morning_briefing_review import NO_NETWORK, Line
from tests.test_reminders import local
from tests.test_search import stranger_id
from tests.test_search_tasks import add
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    FakeAI,
    Harness,
    callback_data,
    calls_reply,
    migrated,
    owner_id,
    session_factory,
)
from tests.test_weekly_report import scheduler  # noqa: F401 - pytest fixture
from tests.test_whitelist import OWNER_ID

PREFIXES = (
    "deadline_eve",
    "morning_briefing",
    "evening_briefing",
    "weekly_report",
    "monthly_report",
)


async def stored(factory: Factory, user_id: int | None = None) -> UserSettings:
    user_id = user_id or await owner_id(factory)
    async with factory() as session:
        row = await session.scalar(select(UserSettings).where(UserSettings.user_id == user_id))
    assert row is not None
    return row


async def apply(factory: Factory, **values: Any) -> None:
    async with UnitOfWork(factory, await owner_id(factory)) as uow:
        await update_settings(uow, UpdateSettingsData(**values))
        await uow.commit()


async def run_call(factory: Factory, **arguments: Any) -> Any:
    async with UnitOfWork(factory, await owner_id(factory)) as uow:
        [outcome] = await execute_calls(uow, [ToolCall("update_settings", arguments)])
        await uow.commit()
    return outcome


async def local_times(scheduler: AsyncIOScheduler) -> dict[str, tuple[time, str]]:  # noqa: F811
    """Job kind -> local time of its next run and the zone it counts in."""
    return {
        job.id.split(":")[0]: (job.next_run_time.time(), str(job.trigger.timezone))
        for job in scheduler.get_jobs()
    }


# --- the service ------------------------------------------------------------------------------


async def test_given_settings_are_stored_and_the_rest_stay(session_factory: Factory) -> None:  # noqa: F811
    other = await stranger_id(session_factory)

    await apply(
        session_factory,
        morning_briefing_time=time(7, 30),
        weekly_report_enabled=False,
        timezone="Europe/Berlin",
    )

    row = await stored(session_factory)
    assert row.morning_briefing_time == time(7, 30)
    assert row.weekly_report_enabled is False
    assert row.timezone == "Europe/Berlin"
    assert row.evening_briefing_time == time(20, 0)
    theirs = await stored(session_factory, other)
    assert (theirs.morning_briefing_time, theirs.timezone) == (time(8, 0), "Asia/Dushanbe")


@pytest.mark.parametrize("zone", ["Mars/Olympus", "", "localtime", "../etc/passwd"])
async def test_unknown_time_zone_is_refused(session_factory: Factory, zone: str) -> None:  # noqa: F811
    with pytest.raises(InvalidInput):
        await apply(session_factory, timezone=zone)

    assert (await stored(session_factory)).timezone == "Asia/Dushanbe"


@pytest.mark.parametrize("value", ["25:00", "7", "07:60", "утром"])
async def test_wrong_time_is_refused(session_factory: Factory, value: str) -> None:  # noqa: F811
    outcome = await run_call(session_factory, morning_briefing_time=value)

    assert isinstance(outcome.error, InvalidInput)
    assert (await stored(session_factory)).morning_briefing_time == time(8, 0)


@pytest.mark.parametrize("at", [time(0, 0), time(2, 30), time(4, 59)])
async def test_evening_briefing_cannot_be_at_night(session_factory: Factory, at: time) -> None:  # noqa: F811
    with pytest.raises(NightEveningTime):
        await apply(session_factory, evening_briefing_time=at, morning_briefing_enabled=False)

    row = await stored(session_factory)
    assert row.evening_briefing_time == time(20, 0)
    assert row.morning_briefing_enabled is True


@pytest.mark.parametrize("at", [time(5, 0), time(23, 59)])
async def test_evening_briefing_may_be_from_five(session_factory: Factory, at: time) -> None:  # noqa: F811
    await apply(session_factory, evening_briefing_time=at)

    assert (await stored(session_factory)).evening_briefing_time == at


async def test_other_messages_may_be_at_any_time(session_factory: Factory) -> None:  # noqa: F811
    await apply(
        session_factory,
        morning_briefing_time=time(0, 0),
        weekly_report_time=time(3, 0),
        monthly_report_time=time(4, 59),
    )

    row = await stored(session_factory)
    assert row.morning_briefing_time == time(0, 0)
    assert row.weekly_report_time == time(3, 0)
    assert row.monthly_report_time == time(4, 59)


async def test_night_time_from_the_model_is_refused(session_factory: Factory) -> None:  # noqa: F811
    outcome = await run_call(session_factory, evening_briefing_time="04:59")

    assert isinstance(outcome.error, NightEveningTime)
    assert (await stored(session_factory)).evening_briefing_time == time(20, 0)


# --- the schedule -----------------------------------------------------------------------------


async def test_new_time_moves_the_job(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
) -> None:
    await owner_id(session_factory)
    await reschedule(scheduler, session_factory)

    await apply(session_factory, morning_briefing_time=time(7, 0))
    await reschedule(scheduler, session_factory)

    assert (await local_times(scheduler))["morning_briefing"] == (time(7, 0), "Asia/Dushanbe")


@pytest.mark.parametrize(
    "kind", ["morning_briefing", "evening_briefing", "weekly_report", "monthly_report"]
)
async def test_switching_off_removes_the_job_and_on_restores_it(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    kind: str,
) -> None:
    await owner_id(session_factory)
    await reschedule(scheduler, session_factory)

    await apply(session_factory, **{f"{kind}_enabled": False})
    await reschedule(scheduler, session_factory)

    assert set(await local_times(scheduler)) == set(PREFIXES) - {kind}

    await apply(session_factory, **{f"{kind}_enabled": True})
    await reschedule(scheduler, session_factory)

    assert set(await local_times(scheduler)) == set(PREFIXES)


async def test_new_time_zone_moves_every_job(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
) -> None:
    await owner_id(session_factory)
    await reschedule(scheduler, session_factory)

    await apply(session_factory, timezone="Europe/Berlin")
    await reschedule(scheduler, session_factory)

    zone = "Europe/Berlin"
    assert await local_times(scheduler) == {
        "deadline_eve": (time(20, 0), zone),
        "morning_briefing": (time(8, 0), zone),
        "evening_briefing": (time(20, 0), zone),
        "weekly_report": (time(19, 0), zone),
        "monthly_report": (time(9, 0), zone),
    }


# --- nothing is sent twice --------------------------------------------------------------------

# Job, the moment it is sent, the setting of its time, a later time the same day.
KINDS = [
    (morning_job, "2026-03-06T08:00", "morning_briefing_time", time(12, 0)),
    (evening_job, "2026-03-06T20:00", "evening_briefing_time", time(22, 0)),
    (deadline_job, "2026-03-06T20:00", "evening_briefing_time", time(22, 0)),
    (weekly_report_job, "2026-03-08T19:00", "weekly_report_time", time(22, 0)),
    (monthly_report_job, "2026-03-01T09:00", "monthly_report_time", time(12, 0)),
]
KIND_IDS = ["morning", "evening", "deadline", "weekly", "monthly"]


class Bot_:
    """The bot and the clock of the jobs; the scheduler is real."""

    def __init__(self, factory: Factory, plan: AsyncIOScheduler, patch: pytest.MonkeyPatch) -> None:
        self.factory, self.scheduler, self.patch = factory, plan, patch
        patch.setattr(jobs, "_context", None)

    async def run(self, job: Any, line: Any) -> list[str]:
        self.patch.setattr(jobs, "sleep", line.sleep)
        self.patch.setattr(jobs, "SystemClock", lambda: line)
        configure(JobContext(bot=line, session_factory=self.factory, scheduler=self.scheduler))
        await job(await owner_id(self.factory))
        return list(line.texts)

    async def change(self, **values: Any) -> None:
        await apply(self.factory, **values)
        await reschedule(self.scheduler, self.factory)


async def prepare(
    factory: Factory,
    plan: AsyncIOScheduler,
    patch: pytest.MonkeyPatch,
) -> Bot_:
    await owner_id(factory)
    for due in ("2026-03-02", "2026-03-07", "2026-03-09"):
        await add(factory, "Отчёт", due=due)
    await reschedule(plan, factory)
    return Bot_(factory, plan, patch)


def at_(moment: str, value: time) -> str:
    return f"{moment[:10]}T{value:%H:%M}"


@pytest.mark.parametrize(("job", "moment", "field", "later"), KINDS, ids=KIND_IDS)
async def test_later_time_does_not_send_again(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    job: Any,
    moment: str,
    field: str,
    later: time,
) -> None:
    bot = await prepare(session_factory, scheduler, monkeypatch)
    assert len(await bot.run(job, Line(moment))) == 1

    await bot.change(**{field: later})

    assert await bot.run(job, Line(at_(moment, later))) == []


@pytest.mark.parametrize(("job", "moment", "field", "later"), KINDS, ids=KIND_IDS)
async def test_time_zone_change_does_not_send_again(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    job: Any,
    moment: str,
    field: str,
    later: time,
) -> None:
    bot = await prepare(session_factory, scheduler, monkeypatch)
    assert len(await bot.run(job, Line(moment))) == 1

    await bot.change(timezone="Europe/Berlin")

    # The same local time of the same day, four hours later.
    again = Line(moment)
    again.now_at += timedelta(hours=4)
    assert await bot.run(job, again) == []


@pytest.mark.parametrize(
    ("job", "moment", "kind"),
    [
        (morning_job, "2026-03-06T08:00", "morning_briefing"),
        (evening_job, "2026-03-06T20:00", "evening_briefing"),
        (weekly_report_job, "2026-03-08T19:00", "weekly_report"),
        (monthly_report_job, "2026-03-01T09:00", "monthly_report"),
    ],
    ids=["morning", "evening", "weekly", "monthly"],
)
async def test_switching_off_and_on_does_not_send_again(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    job: Any,
    moment: str,
    kind: str,
) -> None:
    bot = await prepare(session_factory, scheduler, monkeypatch)
    assert len(await bot.run(job, Line(moment))) == 1

    await bot.change(**{f"{kind}_enabled": False})
    await bot.change(**{f"{kind}_enabled": True})

    assert await bot.run(job, Line(moment)) == []


@pytest.mark.parametrize(
    ("job", "first", "following"),
    [
        (morning_job, "2026-03-06T08:00", "2026-03-07T08:00"),
        (weekly_report_job, "2026-03-08T19:00", "2026-03-15T19:00"),
        (monthly_report_job, "2026-03-01T09:00", "2026-04-01T09:00"),
    ],
    ids=["morning", "weekly", "monthly"],
)
async def test_next_period_is_sent(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    job: Any,
    first: str,
    following: str,
) -> None:
    bot = await prepare(session_factory, scheduler, monkeypatch)
    await bot.run(job, Line(first))

    assert len(await bot.run(job, Line(following))) == 1


async def test_message_that_was_not_sent_comes_at_the_new_time(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await owner_id(session_factory)
    await reschedule(scheduler, session_factory)
    bot = Bot_(session_factory, scheduler, monkeypatch)
    # Nothing is due tomorrow: the evening message about it says nothing.
    assert await bot.run(deadline_job, Line("2026-03-06T20:00")) == []
    await add(session_factory, "Отчёт", due="2026-03-07")

    await bot.change(evening_briefing_time=time(22, 0))

    assert len(await bot.run(deadline_job, Line("2026-03-06T22:00"))) == 1


# --- a monthly report that waits for Telegram -------------------------------------------------


class Stopped(BaseException):
    """The process is gone in the middle of a job."""


REPORT = "2026-03-01T09:00"


@pytest.mark.parametrize(
    "values",
    [
        {"monthly_report_time": time(8, 0)},
        {"monthly_report_time": time(12, 0)},
        {"timezone": "Europe/Berlin"},
        {"morning_briefing_time": time(7, 0)},
    ],
    ids=["earlier", "later", "time zone", "another setting"],
)
async def test_change_during_the_wait_keeps_the_report_once(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    values: dict[str, Any],
) -> None:
    bot = await prepare(session_factory, scheduler, monkeypatch)
    line = Line(REPORT, NO_NETWORK)
    seen: list[Any] = []

    async def change() -> None:
        await bot.change(**values)
        [job] = [j for j in scheduler.get_jobs() if j.id.startswith("monthly_report")]
        seen.append((dict(job.kwargs), job.next_run_time.astimezone(UTC)))

    line.on_wait = change

    assert len(await bot.run(monthly_report_job, line)) == 1

    [(kwargs, next_run)] = seen
    assert kwargs == {"unfinished": True}  # a restart would still find it
    assert next_run > datetime.now(UTC)  # nothing is put into the past while it runs
    assert await bot.run(monthly_report_job, Line("2026-03-01T13:00")) == []


@pytest.mark.parametrize("new_time", [time(8, 0), time(12, 0)], ids=["earlier", "later"])
async def test_report_broken_off_after_a_change_is_not_lost(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    new_time: time,
) -> None:
    bot = await prepare(session_factory, scheduler, monkeypatch)
    line = Line(REPORT, forever=NO_NETWORK)
    changed = False

    async def change_then_stop() -> None:
        nonlocal changed
        if changed:
            raise Stopped
        changed = True
        await bot.change(monthly_report_time=new_time)

    line.on_wait = change_then_stop
    with pytest.raises(Stopped):
        await bot.run(monthly_report_job, line)

    restarted = Line("2026-03-01T15:00")
    await schedule_monthly_reports(scheduler, session_factory, clock=restarted)
    [job] = [j for j in scheduler.get_jobs() if j.id.startswith("monthly_report")]
    assert job.kwargs == {"unfinished": True}
    assert job.next_run_time == local(at_(REPORT, new_time))  # less than a day ago: it runs

    [text] = await bot.run(monthly_report_job, restarted)
    assert "февраль 2026" in text


# --- the phrase -------------------------------------------------------------------------------


class Spy:
    """Stands in for the rescheduling; notes what was stored when it was called."""

    def __init__(self, factory: Factory) -> None:
        self.factory = factory
        self.seen: list[tuple[time, str]] = []

    async def __call__(self) -> None:
        row = await stored(self.factory)
        self.seen.append((row.morning_briefing_time, row.timezone))


def bot_with(factory: Factory, *calls: ToolCall) -> tuple[Harness, Spy]:
    harness = Harness(factory, FakeAI(calls_reply(*calls) if calls else AIReply(ok=False)))
    spy = Spy(factory)
    harness.dispatcher.workflow_data["reschedule"] = spy
    harness.dispatcher.include_router(settings_handlers.create_router())
    return harness, spy


async def test_phrase_changes_the_setting_then_the_schedule(session_factory: Factory) -> None:  # noqa: F811
    harness, spy = bot_with(
        session_factory, ToolCall("update_settings", {"morning_briefing_time": "07:00"})
    )

    await harness.say("утренний брифинг в 7")

    assert spy.seen == [(time(7, 0), "Asia/Dushanbe")]
    [message] = harness.sent()
    assert "07:00" in message.text


async def test_refused_night_time_is_explained(session_factory: Factory) -> None:  # noqa: F811
    harness, spy = bot_with(
        session_factory, ToolCall("update_settings", {"evening_briefing_time": "01:00"})
    )

    await harness.say("вечерний брифинг в час ночи")

    assert spy.seen == []
    [message] = harness.sent()
    assert "00:00" in message.text and "05:00" in message.text
    assert "друг" in message.text  # asks for another time


async def test_model_is_told_about_settings(session_factory: Factory) -> None:  # noqa: F811
    harness, _ = bot_with(
        session_factory, ToolCall("update_settings", {"morning_briefing_time": "07:00"})
    )

    await harness.say("утренний брифинг в 7")

    [(sent, _tools)] = harness.ai.requests
    assert "update_settings" in sent[0]["content"]


# --- /settings --------------------------------------------------------------------------------


async def press(harness: Harness, data: str) -> None:
    harness._update_id += 1
    await harness.dispatcher.feed_raw_update(
        harness.bot,
        {
            "update_id": harness._update_id,
            "callback_query": {
                "id": str(harness._update_id),
                "chat_instance": "1",
                "from": {"id": OWNER_ID, "is_bot": False, "first_name": "Test"},
                "data": data,
                "message": {
                    "message_id": 1,
                    "date": 1_700_000_000,
                    "chat": {"id": OWNER_ID, "type": "private"},
                    "text": "Настройки",
                },
            },
        },
    )


def requests(harness: Harness, kind: type) -> list[Any]:
    return [r for r in harness.telegram.requests if isinstance(r, kind)]


async def test_command_shows_settings_without_the_model(session_factory: Factory) -> None:  # noqa: F811
    harness, _ = bot_with(session_factory)

    await harness.say("/settings")

    assert harness.ai.requests == []
    [message] = harness.sent()
    for part in ("08:00", "20:00", "19:00", "09:00", "Asia/Dushanbe"):
        assert part in message.text
    data = callback_data(message)
    assert "set:on:morning:0" in data and "set:times:evening" in data and "set:tz" in data


async def test_buttons_change_settings_and_redraw(session_factory: Factory) -> None:  # noqa: F811
    harness, spy = bot_with(session_factory)

    for data in ("set:on:morning:0", "set:at:morning:0700", "set:zone:Europe/Moscow"):
        await press(harness, data)

    row = await stored(session_factory)
    assert row.morning_briefing_enabled is False
    assert row.morning_briefing_time == time(7, 0)
    assert row.timezone == "Europe/Moscow"
    assert len(spy.seen) == 3
    assert "Europe/Moscow" in requests(harness, EditMessageText)[-1].text


@pytest.mark.parametrize("data", ["set:times:morning", "set:times:evening", "set:tz", "set:home"])
async def test_menus_change_nothing(session_factory: Factory, data: str) -> None:  # noqa: F811
    harness, spy = bot_with(session_factory)

    await press(harness, data)

    assert spy.seen == []
    [edit] = requests(harness, EditMessageText)
    assert edit.reply_markup is not None


async def test_offered_evening_times_are_allowed(session_factory: Factory) -> None:  # noqa: F811
    harness, _ = bot_with(session_factory)

    await press(harness, "set:times:evening")

    [edit] = requests(harness, EditMessageText)
    offered = [
        b.callback_data.rsplit(":", 1)[1]
        for row in edit.reply_markup.inline_keyboard
        for b in row
        if b.callback_data.startswith("set:at:")
    ]
    assert offered and all(value >= "0500" for value in offered)


async def test_night_time_button_is_refused(session_factory: Factory) -> None:  # noqa: F811
    harness, spy = bot_with(session_factory)

    await press(harness, "set:at:evening:0300")

    assert spy.seen == []
    assert (await stored(session_factory)).evening_briefing_time == time(20, 0)
    [answer] = requests(harness, AnswerCallbackQuery)
    assert "05:00" in answer.text and answer.show_alert


@pytest.mark.parametrize(
    "data",
    ["set:at:morning:2500", "set:at:noon:0700", "set:on:morning:2", "set:zone:Mars/X", "set:x"],
)
async def test_broken_button_data_changes_nothing(session_factory: Factory, data: str) -> None:  # noqa: F811
    harness, spy = bot_with(session_factory)

    await press(harness, data)

    assert spy.seen == []
    assert len(requests(harness, AnswerCallbackQuery)) == 1


async def test_application_has_settings_and_rescheduling() -> None:
    components = build(settings())
    try:
        assert "reschedule" in components.dispatcher.workflow_data
        [commands] = [r for r in components.dispatcher.sub_routers if r.name == "commands"]
        assert "settings" in [router.name for router in commands.sub_routers]
    finally:
        await close(components)
