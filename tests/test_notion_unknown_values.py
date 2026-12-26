"""F-51, the owner's decision of 2026-12-26: a value of a page the bot does not know, such as a
category of the owner's own, leaves that field as it is, and the other edits are applied.
"""

# ruff: noqa: RUF001 - Russian property names and select values.

import logging
from datetime import timedelta
from typing import Any

import pytest

from app.db.models import TaskPriority, TaskStatus
from tests.test_notion_conflicts import (  # noqa: F401 - pytest fixtures
    factory,
    fake,
    migrated,
    shown,
    world,
)
from tests.test_notion_poll import Polled, choice, day, rich, sent_project, title
from tests.test_notion_queue import DUE


async def test_an_unknown_category_leaves_the_other_edits(
    world: Polled,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    [task_id] = await world.sent("Секретное дело")
    before = await world.task(task_id)
    mark = await world.watermark()

    await world.edit(
        task_id,
        Категория=choice("Дом"),
        Название=title("Секретная встреча"),
        Приоритет=choice("Высокий"),
        Дедлайн=day("2026-03-06"),
    )
    with caplog.at_level(logging.DEBUG):
        assert await world.poll() == 1

    task = await world.task(task_id)
    assert (task.title, task.priority) == ("Секретная встреча", TaskPriority.HIGH)
    assert task.due_at is not None
    assert task.category_id == before.category_id
    assert f"task {task_id}" in caplog.text and "Категория" in caplog.text
    assert "Секретн" not in caplog.text and "Дом" not in caplog.text
    assert await world.watermark() != mark
    # The choice of the owner stays in Notion.
    await world.later()
    assert shown(await world.page(task_id), "Категория") == "Дом"
    assert await world.rows() == []


async def test_an_unknown_value_alone_changes_nothing(
    world: Polled,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    [task_id] = await world.sent("Купить хлеб")
    logged = len(await world.logs())

    await world.edit(task_id, Категория=choice("Дом"))
    with caplog.at_level(logging.DEBUG):
        assert await world.poll() == 0

    assert len(await world.logs()) == logged
    assert "Категория" in caplog.text


async def test_later_edits_of_the_page_go_on(world: Polled) -> None:  # noqa: F811
    [task_id] = await world.sent("Купить хлеб")
    await world.edit(task_id, Категория=choice("Дом"))
    await world.poll()

    await world.edit(task_id, Приоритет=choice("Низкий"))
    await world.poll()
    assert (await world.task(task_id)).priority == TaskPriority.LOW

    await world.edit(task_id, Категория=choice("Family"))
    await world.poll()
    assert (await world.task(task_id)).category_id == await world.category("Family")


@pytest.mark.parametrize(
    "unknown",
    [
        {"Статус": choice("Когда-нибудь")},
        {"Приоритет": choice("Срочно")},
        {"Тип": choice("Звонок")},
        {"Источник": choice("Почта")},
        {"Дедлайн": {"date": {"start": "2026-03-07T10:00:00", "time_zone": "Mars/Olympus"}}},
    ],
    ids=lambda value: next(iter(value)),
)
async def test_every_field_is_kept_on_its_own(
    world: Polled,  # noqa: F811
    unknown: dict[str, Any],
) -> None:
    task_id = await world.add(due_at=DUE, due_has_time=True, priority=TaskPriority.HIGH)
    await world.later(1)
    before = await world.task(task_id)

    await world.edit(task_id, Описание=rich("заметка"), **unknown)
    await world.poll()

    task = await world.task(task_id)
    assert task.description == "заметка"
    assert (task.status, task.priority, task.kind, task.source, task.due_at) == (
        before.status,
        before.priority,
        before.kind,
        before.source,
        before.due_at,
    )


async def test_an_unknown_category_of_a_project_leaves_the_other_edits(
    world: Polled,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    project_id, page = await sent_project(world)
    fake(world).edit(page, Категория=choice("Family"))
    await world.poll()

    fake(world).edit(page, Категория=choice("Дом"), Описание=rich("новое"))
    with caplog.at_level(logging.DEBUG):
        await world.poll()

    project = await world.project(project_id)
    assert project.description == "новое"
    assert project.default_category_id == await world.category("Family")
    assert f"project {project_id}" in caplog.text and "Категория" in caplog.text


async def test_the_queue_takes_later_edits_beside_an_unknown_value(
    world: Polled,  # noqa: F811
) -> None:
    [task_id] = await world.sent("Купить хлеб")
    await world.change(task_id, priority=TaskPriority.HIGH)
    world.clock.at += timedelta(seconds=120)
    await world.edit(
        task_id, Категория=choice("Дом"), Приоритет=choice("Низкий"), Статус=choice("В работе")
    )

    await world.later()

    task = await world.task(task_id)
    assert (task.priority, task.status) == (TaskPriority.LOW, TaskStatus.IN_PROGRESS)
    page = await world.page(task_id)
    assert (shown(page, "Приоритет"), shown(page, "Категория")) == ("Низкий", "Дом")
