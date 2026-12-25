"""F-44: in the evening the owner sees what of today is done and what is not.

Done are the tasks completed during the local day; not done are the open ones due on it,
numbered, each with «На завтра / Выбрать дату». A day with neither is a short message.
The job runs at `evening_briefing_time` and is gone when the briefing is off.
"""

from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import SendMessage
from aiogram.types import InlineKeyboardMarkup
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import AIReply
from app.config import TASK_LIST_LIMIT
from app.db.models import DialogMessage, Task, UserSettings
from app.main import start_scheduler
from app.scheduler import jobs
from app.scheduler.jobs import (
    evening_job,
    schedule_evening_briefings,
    send_evening_briefing,
)
from app.scheduler.service import create_scheduler
from app.services.clock import FixedClock
from app.services.pending.service import confirm_pending
from app.services.tasks.service import complete_task, delete_task
from app.services.uow import UnitOfWork
from tests.test_card_buttons import Card
from tests.test_morning_briefing_review import Line
from tests.test_reminders import local, service
from tests.test_search import stranger_id
from tests.test_search_tasks import add
from tests.test_task_list import last_keyboard, load, press
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    DUSHANBE,
    FakeAI,
    Harness,
    callback_data,
    migrated,
    owner_id,
    session_factory,
)
from tests.test_whitelist import OWNER_ID

Factory = async_sessionmaker[AsyncSession]
EVENING = "2026-03-06T20:00"  # a Friday


async def evening(factory: Factory, moment: datetime | None = None) -> tuple[Harness, SendMessage]:
    harness = Harness(factory, FakeAI(AIReply(ok=False)))
    await send_evening_briefing(
        harness.bot,
        factory,
        await owner_id(factory),
        clock=FixedClock(moment or local(EVENING)),
    )
    [message] = harness.sent()
    return harness, message


async def finish(factory: Factory, task_id: int, moment: str) -> None:
    user_id = await owner_id(factory)
    async with UnitOfWork(factory, user_id, clock=FixedClock(local(moment))) as uow:
        await complete_task(uow, task_id)
        await uow.commit()


async def change_settings(factory: Factory, **values: Any) -> None:
    await owner_id(factory)
    async with factory() as session:
        await session.execute(update(UserSettings).values(**values))
        await session.commit()


def today() -> date:
    """The real day: the button handlers use the system clock."""
    return datetime.now(DUSHANBE).date()


def due_date(task: Task) -> date:
    assert task.due_at is not None
    return task.due_at.astimezone(DUSHANBE).date()


def not_done(text: str) -> str:
    return text[text.index("Не сделано") :]


# --- the message ------------------------------------------------------------------------------


async def test_open_tasks_of_today_are_listed_with_both_buttons(
    session_factory: Factory,  # noqa: F811
) -> None:
    report = await add(session_factory, "Отчёт <важный>", due="2026-03-06")
    meeting = await add(session_factory, "Планёрка", due="2026-03-06T10:00", kind="meeting")
    for title, due in (("Вчерашняя", "2026-03-05"), ("Завтрашняя", "2026-03-07"), ("Потом", None)):
        await add(session_factory, title, due=due)
    await add(
        session_factory, "Чужая", due="2026-03-06", user_id=await stranger_id(session_factory)
    )
    await add(session_factory, "Архивная", due="2026-03-06", archived=True)

    _, message = await evening(session_factory)

    assert message.chat_id == OWNER_ID
    assert message.parse_mode == "HTML"
    assert "1. " in message.text and "2. " in message.text and "3. " not in message.text
    assert "Отчёт &lt;важный&gt;" in message.text and "Планёрка" in message.text
    for other in ("Вчерашняя", "Завтрашняя", "Потом", "Чужая", "Архивная"):
        assert other not in message.text
    markup = message.reply_markup
    assert isinstance(markup, InlineKeyboardMarkup)
    rows = {
        row[0].callback_data: [(b.text, b.callback_data) for b in row]
        for row in markup.inline_keyboard
    }
    assert len(markup.inline_keyboard) == 2
    for task_id, title in ((report, "Отчёт"), (meeting, "Планёрка")):
        row = rows[f"move:{task_id}:tomorrow"]
        number = row[0][0].split(".")[0]
        assert f"{number}. <b>{title}" in message.text
        assert row == [
            (f"{number}. На завтра", f"move:{task_id}:tomorrow"),
            (f"{number}. Выбрать дату", f"move:{task_id}:pick"),
        ]


async def test_open_tasks_go_by_priority(session_factory: Factory) -> None:  # noqa: F811
    low = await add(session_factory, "Неважная", due="2026-03-06")
    high = await add(session_factory, "Важная", due="2026-03-06")
    async with session_factory() as session:
        for task_id, priority in ((low, "low"), (high, "high")):
            await session.execute(update(Task).where(Task.id == task_id).values(priority=priority))
        await session.commit()

    _, message = await evening(session_factory)

    assert "1. <b>Важная" in message.text and "2. <b>Неважная" in message.text


async def test_done_today_is_listed_without_buttons(
    session_factory: Factory,  # noqa: F811
) -> None:
    todays = await add(session_factory, "Сделанная <сегодня>", due="2026-03-06")
    undated = await add(session_factory, "Без срока, но сделана")
    yesterdays = await add(session_factory, "Сделана вчера", due="2026-03-06")
    deleted = await add(session_factory, "Сделана и удалена", due="2026-03-06")
    left = await add(session_factory, "Осталась", due="2026-03-06")
    await finish(session_factory, todays, "2026-03-06T18:00")
    await finish(session_factory, undated, "2026-03-06T00:10")
    await finish(session_factory, yesterdays, "2026-03-05T23:50")
    await finish(session_factory, deleted, "2026-03-06T12:00")
    question = await service(session_factory, delete_task, deleted)
    await service(session_factory, confirm_pending, question.id)

    _, message = await evening(session_factory)

    text = message.text
    done = text[text.index("Сделано") : text.index("Не сделано")]
    assert "Сделанная &lt;сегодня&gt;" in done and "Без срока, но сделана" in done
    assert "Сделана вчера" not in text and "удалена" not in text
    assert "1. <b>Осталась" in not_done(text)
    assert callback_data(message) == [f"move:{left}:tomorrow", f"move:{left}:pick"]


async def test_everything_done_needs_no_buttons(session_factory: Factory) -> None:  # noqa: F811
    task_id = await add(session_factory, "Отчёт", due="2026-03-06")
    await finish(session_factory, task_id, "2026-03-06T18:00")

    _, message = await evening(session_factory)

    assert "Отчёт" in message.text and "Не сделано" not in message.text
    assert message.reply_markup is None


async def test_empty_day_is_a_short_message(session_factory: Factory) -> None:  # noqa: F811
    await add(session_factory, "Завтрашняя", due="2026-03-07")

    _, message = await evening(session_factory)

    assert "Завтрашняя" not in message.text
    assert len(message.text) < 100
    assert message.reply_markup is None


async def test_long_day_fits_one_message_and_says_there_is_more(
    session_factory: Factory,  # noqa: F811
) -> None:
    closed = await add(session_factory, "Закрытая " + "я" * 400, due="2026-03-06")
    await finish(session_factory, closed, "2026-03-06T12:00")
    for number in range(TASK_LIST_LIMIT + 1):
        await add(session_factory, f"Дело {number} " + "я" * 400, due="2026-03-06")

    _, message = await evening(session_factory)

    assert len(message.text) <= 4096
    # What is left to do matters more than what is done.
    assert message.text.count("Дело") == TASK_LIST_LIMIT
    assert "Закрытая" not in message.text
    assert "есть ещё" in message.text
    assert len(callback_data(message)) == TASK_LIST_LIMIT * 2


async def test_today_is_the_users_local_day(session_factory: Factory) -> None:  # noqa: F811
    await change_settings(session_factory, timezone="America/New_York")
    await add(session_factory, "Отчёт", due="2026-03-06")

    # 20:00 on the 6th in New York is already the 7th in UTC and in Dushanbe.
    _, message = await evening(session_factory, local("2026-03-07T06:00"))

    assert "Отчёт" in message.text


async def test_run_late_past_midnight_is_about_the_planned_day(
    session_factory: Factory,  # noqa: F811
) -> None:
    await change_settings(session_factory, evening_briefing_time=time(23, 30))
    await add(session_factory, "Пятничная", due="2026-03-06")
    await add(session_factory, "Субботняя", due="2026-03-07")

    _, message = await evening(session_factory, local("2026-03-07T00:10"))

    assert "Пятничная" in message.text and "Субботняя" not in message.text
    assert "сегодня" not in message.text.lower()


async def test_briefing_is_remembered_in_the_dialog(
    session_factory: Factory,  # noqa: F811
) -> None:
    closed = await add(session_factory, "Закрытая", due="2026-03-06")
    left = await add(session_factory, "Осталась", due="2026-03-06")
    await finish(session_factory, closed, "2026-03-06T18:00")

    await evening(session_factory)

    async with session_factory() as session:
        saved = (await session.scalars(select(DialogMessage.content))).all()
    [content] = [c for c in saved if "#" in c]
    assert content.index(f"#{left} «Осталась»") < content.index(f"#{closed} «Закрытая»")


# --- failures ---------------------------------------------------------------------------------


async def test_refused_message_does_not_break_the_job(
    session_factory: Factory,  # noqa: F811
) -> None:
    class BrokenBot:
        async def send_message(self, chat_id: int, text: str, **_: Any) -> None:
            raise TelegramBadRequest(SendMessage(chat_id=chat_id, text=text), "refused")

    bot: Any = BrokenBot()

    await send_evening_briefing(
        bot, session_factory, await owner_id(session_factory), clock=FixedClock(local(EVENING))
    )


async def test_network_failure_is_tried_again(
    session_factory: Factory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await add(session_factory, "Отчёт", due="2026-03-06")
    method = SendMessage(chat_id=OWNER_ID, text="")
    line: Any = Line(EVENING, TelegramNetworkError(method, "no network"))
    monkeypatch.setattr(jobs, "sleep", line.sleep)

    await send_evening_briefing(line, session_factory, await owner_id(session_factory), clock=line)

    assert len(line.attempts) == 2
    [text] = line.texts
    assert "Отчёт" in text


# --- the buttons ------------------------------------------------------------------------------


async def test_move_to_tomorrow_button_works_and_can_be_undone(
    session_factory: Factory,  # noqa: F811
) -> None:
    now = datetime.now(DUSHANBE)
    first = await add(session_factory, "Отчёт", due=today().isoformat())
    second = await add(session_factory, "Хлеб", due=today().isoformat())
    harness, message = await evening(session_factory, now)

    await press(harness, message, f"move:{first}:tomorrow")

    assert due_date(await load(session_factory, first)) == today() + timedelta(days=1)
    assert due_date(await load(session_factory, second)) == today()
    [undo_row, other_row] = last_keyboard(harness)
    assert len(undo_row) == 1 and undo_row[0].startswith("undo:")
    assert other_row == [f"move:{second}:tomorrow", f"move:{second}:pick"]

    await press(harness, message, undo_row[0])

    assert due_date(await load(session_factory, first)) == today()


async def test_pick_date_button_offers_the_dates(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await add(session_factory, "Отчёт", due=today().isoformat())
    harness, message = await evening(session_factory, datetime.now(DUSHANBE))

    await press(harness, message, f"move:{task_id}:pick")

    [_, question] = harness.sent()
    assert "Отчёт" in question.text
    opened = Card.sent(harness, question)
    await opened.press("Через неделю")
    assert due_date(await load(session_factory, task_id)) == today() + timedelta(days=7)


# --- the schedule -----------------------------------------------------------------------------


@pytest.fixture
async def scheduler(database_url: str):  # type: ignore[no-untyped-def]
    scheduler = create_scheduler(database_url)
    scheduler.start(paused=True)
    yield scheduler
    scheduler.remove_all_jobs()
    scheduler.shutdown(wait=False)


async def test_job_runs_at_the_time_from_the_settings(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,
) -> None:
    user_id = await owner_id(session_factory)

    await schedule_evening_briefings(scheduler, session_factory)

    [job] = scheduler.get_jobs()
    assert (job.id, job.func, job.args) == (f"evening_briefing:{user_id}", evening_job, (user_id,))
    assert job.next_run_time.astimezone(UTC).time() == time(15, 0)  # 20:00 in Dushanbe

    await change_settings(session_factory, evening_briefing_time=time(21, 30), timezone="UTC")
    await schedule_evening_briefings(scheduler, session_factory)

    [job] = scheduler.get_jobs()
    assert job.next_run_time.astimezone(UTC).time() == time(21, 30)


async def test_switched_off_briefing_has_no_job(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,
) -> None:
    await change_settings(session_factory, evening_briefing_enabled=False)
    await schedule_evening_briefings(scheduler, session_factory)  # nothing to remove yet
    assert scheduler.get_jobs() == []

    await change_settings(session_factory, evening_briefing_enabled=True)
    await schedule_evening_briefings(scheduler, session_factory)
    assert len(scheduler.get_jobs()) == 1

    await change_settings(session_factory, evening_briefing_enabled=False)
    await schedule_evening_briefings(scheduler, session_factory)
    assert scheduler.get_jobs() == []


async def test_briefing_is_scheduled_when_the_bot_starts(
    session_factory: Factory,  # noqa: F811
    database_url: str,
) -> None:
    user_id = await owner_id(session_factory)
    scheduler = create_scheduler(database_url)
    components: Any = SimpleNamespace(
        bot=Harness(session_factory, FakeAI(AIReply(ok=False))).bot,
        session_factory=session_factory,
        scheduler=scheduler,
    )
    settings: Any = SimpleNamespace(owner_telegram_id=OWNER_ID, default_timezone="Asia/Dushanbe")
    try:
        await start_scheduler(components, settings)
        assert f"evening_briefing:{user_id}" in {job.id for job in scheduler.get_jobs()}
    finally:
        scheduler.remove_all_jobs()
        scheduler.shutdown(wait=False)
