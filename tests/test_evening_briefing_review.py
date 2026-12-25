"""Review of F-44: the briefing says when done tasks are left out; requirements without a test."""

from datetime import time

from app.config import TASK_LIST_LIMIT
from app.db.models import TaskStatus
from tests.test_evening_briefing import Factory, change_settings, evening, finish, not_done
from tests.test_reminders import local
from tests.test_search_tasks import add
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    callback_data,
    migrated,
    owner_id,
    session_factory,
)

DAY = "2026-03-06"
MORE = "есть ещё"
DONE_LEFT_OUT = "Среди непоказанных есть сделанные"


async def add_open(factory: Factory, count: int) -> None:
    for number in range(count):
        await add(factory, f"Дело {number}", due=DAY)


async def add_done(factory: Factory, count: int) -> None:
    for number in range(count):
        task_id = await add(factory, f"Закрытая {number}", due=DAY)
        await finish(factory, task_id, f"{DAY}T12:00")


# --- done tasks left out (finding 3) --------------------------------------------------------------


async def test_done_tasks_left_out_entirely_are_mentioned(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add_open(session_factory, TASK_LIST_LIMIT)
    await add_done(session_factory, 1)

    _, message = await evening(session_factory)

    assert message.text.count("Дело") == TASK_LIST_LIMIT and "Закрытая" not in message.text
    assert MORE in message.text and DONE_LEFT_OUT in message.text


async def test_done_tasks_left_out_partly_are_mentioned(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add_open(session_factory, 1)
    await add_done(session_factory, TASK_LIST_LIMIT)

    _, message = await evening(session_factory)

    assert message.text.count("Закрытая") == TASK_LIST_LIMIT - 1
    assert MORE in message.text and DONE_LEFT_OUT in message.text


async def test_only_open_tasks_left_out_do_not_mention_done_ones(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add_open(session_factory, TASK_LIST_LIMIT + 1)

    _, message = await evening(session_factory)

    assert MORE in message.text and DONE_LEFT_OUT not in message.text


async def test_full_list_with_nothing_left_out_has_no_note(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add_open(session_factory, TASK_LIST_LIMIT - 1)
    await add_done(session_factory, 1)

    _, message = await evening(session_factory)

    assert "Закрытая" in message.text
    assert MORE not in message.text and DONE_LEFT_OUT not in message.text


# --- requirements without a test ------------------------------------------------------------------


async def test_task_in_progress_is_not_done(session_factory: Factory) -> None:  # noqa: F811
    task_id = await add(session_factory, "Начатая", due=DAY, status=TaskStatus.IN_PROGRESS)

    _, message = await evening(session_factory)

    assert "1. <b>Начатая" in not_done(message.text)
    assert callback_data(message) == [f"move:{task_id}:tomorrow", f"move:{task_id}:pick"]


async def test_open_task_shows_its_time_if_it_has_one(
    session_factory: Factory,  # noqa: F811
) -> None:
    await add(session_factory, "Планёрка", due=f"{DAY}T10:00", kind="meeting")
    await add(session_factory, "Звонок", due=f"{DAY}T17:30")
    await add(session_factory, "Отчёт", due=DAY)

    _, message = await evening(session_factory)

    def line(title: str) -> str:
        [found] = [line for line in message.text.splitlines() if title in line]
        return found

    assert line("Планёрка").endswith(" · 10:00")
    assert line("Звонок").endswith(" · 17:30")
    assert line("Отчёт").endswith("Отчёт</b>")


async def test_late_briefing_has_no_tasks_done_after_midnight(
    session_factory: Factory,  # noqa: F811
) -> None:
    await change_settings(session_factory, evening_briefing_time=time(23, 30))
    before = await add(session_factory, "Успел", due=DAY)
    after = await add(session_factory, "Ночная", due="2026-03-07")
    await finish(session_factory, before, f"{DAY}T23:59")
    await finish(session_factory, after, "2026-03-07T00:05")

    _, message = await evening(session_factory, local("2026-03-07T00:10"))

    assert "Успел" in message.text and "Ночная" not in message.text
