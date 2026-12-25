"""A new time zone keeps the local date of tasks without a time (the owner's decision, F-47).

Such a task is stored as the end of its day, so the moment is counted anew for every one of
them, closed and deleted too, together with the change of the zone. Reminders the owner asked
for stay at their moment, those on the evening before follow the date, and «Отменить» of an
older action gives back the date the owner saw, not the old moment.
"""

from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import func, select, update

from app.ai.client import ToolCall
from app.db.models import ActionLog, NotionOutbox, Reminder, Task, TaskStatus
from app.scheduler.jobs import deadline_job
from app.services.clock import FixedClock
from app.services.dates import END_OF_DAY
from app.services.lists import ListName, open_list
from app.services.pending.service import confirm_pending
from app.services.settings.service import UpdateSettingsData, update_settings
from app.services.tasks.service import complete_task, delete_task, move_to_day
from app.services.undo.service import undo
from app.services.uow import UnitOfWork
from tests.test_evening_briefing import Factory
from tests.test_morning_briefing_review import Line
from tests.test_reminders import Phone, done, local, move, planned, service
from tests.test_search import stranger_id
from tests.test_search_tasks import add
from tests.test_settings import bot_with, prepare, press, stored
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    DUSHANBE,
    NOW,
    all_tasks,
    create,
    migrated,
    owner_id,
    session_factory,
)
from tests.test_weekly_report import scheduler  # noqa: F401 - pytest fixture

ZONES = ["Pacific/Auckland", "Asia/Tokyo", "Europe/Berlin", "America/New_York", "Pacific/Honolulu"]


async def change_zone(factory: Factory, zone: str, **values: Any) -> None:
    await service(factory, update_settings, UpdateSettingsData(timezone=zone, **values))


async def load(factory: Factory, task_id: int) -> Task:
    [task] = [task for task in await all_tasks(factory) if task.id == task_id]
    return task


async def shown(factory: Factory, task_id: int) -> str:
    """The due date on the owner's clock; it must be the end of the day there."""
    zone = ZoneInfo((await stored(factory)).timezone)
    task = await load(factory, task_id)
    assert task.due_at is not None and not task.due_has_time
    at = task.due_at.astimezone(zone)
    assert at.time() == END_OF_DAY
    return at.date().isoformat()


async def count(factory: Factory, model: Any) -> int:
    async with factory() as session:
        return await session.scalar(select(func.count()).select_from(model)) or 0


# --- the dates --------------------------------------------------------------------------------


@pytest.mark.parametrize("zone", ZONES)
async def test_every_task_without_a_time_keeps_its_date(
    session_factory: Factory,  # noqa: F811
    zone: str,
) -> None:
    ids = [
        await add(session_factory, "Открытая", due="2026-03-10"),
        await add(session_factory, "Начатая", due="2026-03-10", status=TaskStatus.IN_PROGRESS),
        await add(session_factory, "Сделанная", due="2026-03-10", status=TaskStatus.DONE),
        await add(session_factory, "Отменённая", due="2026-03-10", status=TaskStatus.CANCELLED),
        await add(session_factory, "Удалённая", due="2026-03-10", archived=True),
        # The clocks in New York and Berlin change in between.
        await add(session_factory, "Летняя", due="2026-07-10"),
    ]
    undated = await add(session_factory, "Без срока")

    await change_zone(session_factory, zone)

    assert (await stored(session_factory)).timezone == zone
    dates = [await shown(session_factory, task_id) for task_id in ids]
    assert dates == ["2026-03-10"] * 5 + ["2026-07-10"]
    assert (await load(session_factory, undated)).due_at is None

    await change_zone(session_factory, "Asia/Dushanbe")

    assert [await shown(session_factory, task_id) for task_id in ids] == dates


async def test_tasks_with_a_time_and_of_others_stay(session_factory: Factory) -> None:  # noqa: F811
    timed = await add(session_factory, "Созвон", due="2026-03-10T18:00")
    late = await add(session_factory, "Полночь", due="2026-03-10T23:59:59")
    other = await stranger_id(session_factory)
    theirs = await add(session_factory, "Чужая", due="2026-03-10", user_id=other)

    await change_zone(session_factory, "Asia/Tokyo")

    assert (await load(session_factory, timed)).due_at == local("2026-03-10T18:00")
    for task_id in (late, theirs):
        assert (await load(session_factory, task_id)).due_at == datetime(
            2026, 3, 10, 18, 59, 59, tzinfo=UTC
        )
    assert (await stored(session_factory, other)).timezone == "Asia/Dushanbe"


async def test_zones_a_whole_day_apart_do_not_mix_the_dates(
    session_factory: Factory,  # noqa: F811
) -> None:
    await change_zone(session_factory, "Pacific/Kiritimati")  # UTC+14, Honolulu is UTC-10
    ids = [await add(session_factory, "Дело", due=f"2026-03-{day}") for day in (10, 11, 12)]

    await change_zone(session_factory, "Pacific/Honolulu")

    assert [await shown(session_factory, task_id) for task_id in ids] == [
        "2026-03-10",
        "2026-03-11",
        "2026-03-12",
    ]


async def test_change_is_no_edit_of_the_task(session_factory: Factory) -> None:  # noqa: F811
    # In Notion the date is the same, so there is nothing to send and nothing to undo.
    task_id = await add(session_factory, "Отчёт", due="2026-03-10")
    before = (
        (await load(session_factory, task_id)).updated_at,
        await count(session_factory, NotionOutbox),
        await count(session_factory, ActionLog),
    )

    await change_zone(session_factory, "Asia/Tokyo")

    assert await shown(session_factory, task_id) == "2026-03-10"
    assert before == (
        (await load(session_factory, task_id)).updated_at,
        await count(session_factory, NotionOutbox),
        await count(session_factory, ActionLog),
    )


async def test_zone_and_dates_are_stored_together(session_factory: Factory) -> None:  # noqa: F811
    task_id = await add(session_factory, "Отчёт", due="2026-03-10")
    before = (await load(session_factory, task_id)).due_at

    async with UnitOfWork(session_factory, await owner_id(session_factory)) as uow:
        await update_settings(uow, UpdateSettingsData(timezone="Asia/Tokyo"))
        task = await uow.tasks.get(task_id)
        assert task is not None and task.due_at != before
        # and no commit

    assert (await stored(session_factory)).timezone == "Asia/Dushanbe"
    assert (await load(session_factory, task_id)).due_at == before


@pytest.mark.parametrize("way", ["phrase", "button"])
async def test_every_way_to_change_the_zone(session_factory: Factory, way: str) -> None:  # noqa: F811
    task_id = await add(session_factory, "Отчёт", due="2026-03-10")
    call = ToolCall("update_settings", {"timezone": "Asia/Tokyo"})
    harness, _ = bot_with(session_factory, call)

    if way == "phrase":
        await harness.say("я в Токио")
    else:
        await press(harness, "set:zone:Asia/Tokyo")

    assert (await stored(session_factory)).timezone == "Asia/Tokyo"
    assert await shown(session_factory, task_id) == "2026-03-10"


async def test_task_created_by_the_same_message(session_factory: Factory) -> None:  # noqa: F811
    zone = ToolCall("update_settings", {"timezone": "Asia/Tokyo"})

    await done(
        session_factory,
        create("Первая", due="2026-03-10"),
        zone,
        create("Вторая", due="2026-03-10"),
    )

    for task in await all_tasks(session_factory):
        assert await shown(session_factory, task.id) == "2026-03-10"


async def test_task_of_today_stays_in_the_list_of_today(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await add(session_factory, "Отчёт", due="2026-03-06")

    await change_zone(session_factory, "Asia/Tokyo")

    found = await service(session_factory, open_list, ListName.TODAY)
    assert [task.id for task in found.tasks] == [task_id]


# --- repeating tasks ---------------------------------------------------------------------------


@pytest.mark.parametrize("zone", ZONES)
async def test_next_date_is_counted_from_the_right_day(
    session_factory: Factory,  # noqa: F811
    zone: str,
) -> None:
    result = await done(
        session_factory, create("Отчёт", due="2026-03-10", recurrence="FREQ=DAILY;INTERVAL=3")
    )

    await change_zone(session_factory, zone)
    completed = await service(session_factory, complete_task, result.entity_ids[0])

    assert completed.next_task_id is not None
    assert await shown(session_factory, completed.next_task_id) == "2026-03-13"


# --- reminders ---------------------------------------------------------------------------------


async def with_evening_reminder(factory: Factory, day: str) -> int:
    """A task due on `day` with a reminder of the owner and one of the rules on the eve."""
    first = create("Отчёт", due="2026-03-20T12:00", reminders=["2026-03-20T10:00"])
    task_id = (await done(factory, first)).entity_ids[0]
    await done(factory, move(task_id, None))
    await done(factory, move(task_id, day))
    eve = date.fromisoformat(day) - timedelta(days=1)
    assert await planned(factory, task_id) == [
        (f"{eve}T20:00", False),
        ("2026-03-20T10:00", True),
    ]
    return task_id


@pytest.mark.parametrize("zone", ZONES)
async def test_only_the_reminder_on_the_eve_follows_the_date(
    session_factory: Factory,  # noqa: F811
    zone: str,
) -> None:
    task_id = await with_evening_reminder(session_factory, "2026-03-10")

    await change_zone(session_factory, zone)

    eve = datetime.combine(date(2026, 3, 9), time(20, 0), tzinfo=ZoneInfo(zone))
    assert await planned(session_factory, task_id) == [
        (eve.astimezone(DUSHANBE).strftime("%Y-%m-%dT%H:%M"), False),
        ("2026-03-20T10:00", True),
    ]


async def test_new_evening_time_of_the_same_change_is_used(
    session_factory: Factory,  # noqa: F811
) -> None:
    task_id = await with_evening_reminder(session_factory, "2026-03-10")

    await change_zone(session_factory, "Asia/Tokyo", evening_briefing_time=time(22, 0))

    assert (await planned(session_factory, task_id))[0] == ("2026-03-09T18:00", False)


async def test_reminder_whose_evening_is_over_in_the_new_zone_comes_at_once(
    session_factory: Factory,  # noqa: F811
) -> None:
    await with_evening_reminder(session_factory, "2026-03-07")
    phone = Phone(session_factory)

    # 14:30 in Dushanbe is 22:30 in Auckland: the 20:00 of the eve is gone unsent.
    await change_zone(session_factory, "Pacific/Auckland")

    assert len(await phone.at("2026-03-06T14:31")) == 1
    assert await phone.at("2026-03-06T20:00") == []


@pytest.mark.parametrize("zone", ZONES)
async def test_sent_reminder_does_not_come_again(
    session_factory: Factory,  # noqa: F811
    zone: str,
) -> None:
    task_id = await with_evening_reminder(session_factory, "2026-03-07")
    sent_at = NOW - timedelta(minutes=5)
    async with session_factory() as session:
        await session.execute(
            update(Reminder)
            .where(Reminder.task_id == task_id, Reminder.is_explicit.is_(False))
            .values(remind_at=sent_at, sent_at=sent_at)
        )
        await session.commit()

    await change_zone(session_factory, zone)

    assert await planned(session_factory, task_id) == [("2026-03-20T10:00", True)]


@pytest.mark.parametrize("zone", ["Asia/Tokyo", "Europe/Berlin"])
async def test_common_message_on_the_eve_names_the_task_once(
    session_factory: Factory,  # noqa: F811
    scheduler: AsyncIOScheduler,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    zone: str,
) -> None:
    bot = await prepare(session_factory, scheduler, monkeypatch)  # tasks of 2, 7 and 9 March

    await bot.change(timezone=zone)

    sent = []
    for day in (5, 6, 7, 8, 9):
        line = Line("2026-03-06T20:00")
        line.now_at = datetime(2026, 3, day, 20, 0, tzinfo=ZoneInfo(zone))
        sent.append(len(await bot.run(deadline_job, line)))
    assert sent == [0, 1, 0, 1, 0]


# --- «Отменить» --------------------------------------------------------------------------------


@pytest.mark.parametrize("zone", ZONES)
async def test_undoing_an_older_move_gives_back_the_date(
    session_factory: Factory,  # noqa: F811
    zone: str,
) -> None:
    task_id = await add(session_factory, "Отчёт", due="2026-03-10")
    moved = await service(session_factory, move_to_day, task_id, date(2026, 3, 12))

    await change_zone(session_factory, zone)
    assert await shown(session_factory, task_id) == "2026-03-12"
    await service(session_factory, undo, moved.action_log_id)

    assert await shown(session_factory, task_id) == "2026-03-10"


async def test_undoing_after_two_changes_of_the_zone(session_factory: Factory) -> None:  # noqa: F811
    task_id = await add(session_factory, "Отчёт", due="2026-03-10")
    moved = await service(session_factory, move_to_day, task_id, date(2026, 3, 12))

    await change_zone(session_factory, "Asia/Tokyo")
    await change_zone(session_factory, "America/New_York")
    await service(session_factory, undo, moved.action_log_id)

    assert await shown(session_factory, task_id) == "2026-03-10"


async def test_undoing_a_clearing_of_the_date(session_factory: Factory) -> None:  # noqa: F811
    task_id = await add(session_factory, "Отчёт", due="2026-03-10")
    cleared = await service(session_factory, move_to_day, task_id, None)

    await change_zone(session_factory, "Asia/Tokyo")
    await service(session_factory, undo, cleared.action_log_id)

    assert await shown(session_factory, task_id) == "2026-03-10"


async def test_undoing_a_new_time_gives_back_the_day(session_factory: Factory) -> None:  # noqa: F811
    task_id = await add(session_factory, "Отчёт", due="2026-03-10")
    timed = await done(session_factory, move(task_id, "2026-03-12T15:00"))
    back = await done(session_factory, move(task_id, "2026-03-14"))

    await change_zone(session_factory, "Asia/Tokyo")

    await service(session_factory, undo, back.action_log_id)
    assert (await load(session_factory, task_id)).due_at == local("2026-03-12T15:00")
    await service(session_factory, undo, timed.action_log_id)
    assert await shown(session_factory, task_id) == "2026-03-10"


@pytest.mark.parametrize("action", ["delete", "complete"])
async def test_undoing_another_older_action_keeps_the_date(
    session_factory: Factory,  # noqa: F811
    action: str,
) -> None:
    task_id = await add(session_factory, "Отчёт", due="2026-03-10")
    if action == "delete":
        question = await service(session_factory, delete_task, task_id)
        result = await service(session_factory, confirm_pending, question.id)
    else:
        result = await service(session_factory, complete_task, task_id)

    await change_zone(session_factory, "Asia/Tokyo")
    await service(session_factory, undo, result.action_log_id)

    task = await load(session_factory, task_id)
    assert (task.status, task.archived_at) == (TaskStatus.TODO, None)
    assert await shown(session_factory, task_id) == "2026-03-10"


async def test_journal_of_others_stays(session_factory: Factory) -> None:  # noqa: F811
    other = await stranger_id(session_factory)
    task_id = await add(session_factory, "Чужая", due="2026-03-10", user_id=other)
    async with UnitOfWork(session_factory, other, clock=FixedClock(NOW)) as uow:
        moved = await move_to_day(uow, task_id, date(2026, 3, 12))
        await uow.commit()

    await change_zone(session_factory, "Asia/Tokyo")
    async with UnitOfWork(session_factory, other, clock=FixedClock(NOW)) as uow:
        assert moved.action_log_id is not None
        await undo(uow, moved.action_log_id)
        await uow.commit()

    assert (await load(session_factory, task_id)).due_at == datetime(
        2026, 3, 10, 18, 59, 59, tzinfo=UTC
    )
