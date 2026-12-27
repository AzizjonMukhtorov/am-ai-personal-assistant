"""F-53, the owner's decision of 2026-12-26: while the sync is paused because of a changed
field, `/settings` and «Проверить Notion» say so and name the database and the field.
"""

from collections.abc import AsyncIterator

import pytest
from aiogram.enums import ParseMode
from aiogram.methods import EditMessageText

from app.bot import texts
from app.db.models import User
from app.notion.connect import NotionSetup
from app.services.notion.service import offer_recreation, recreate_notion
from tests.fake_notion import PAGE_ID
from tests.test_notion_connect import bot_with
from tests.test_notion_queue import factory, migrated
from tests.test_notion_schema import PROJECTS, TASKS, Watched
from tests.test_notion_schema import world as schema_world
from tests.test_settings import press, requests
from tests.test_text_message import Harness
from tests.test_whitelist import OWNER_ID

__all__ = ["factory", "migrated", "schema_world"]  # fixtures of other tests

STOPPED = "приостановлена"


@pytest.fixture
async def world(schema_world: Watched) -> AsyncIterator[Watched]:
    async with schema_world.factory() as session:
        user = await session.get(User, schema_world.user_id)
        assert user is not None
        user.telegram_id = OWNER_ID
        await session.commit()
    yield schema_world


@pytest.fixture
def harness(world: Watched) -> Harness:
    return bot_with(world.factory, NotionSetup(world.client, PAGE_ID))


async def settings_text(harness: Harness) -> str:
    await harness.say("/settings")
    message = harness.sent()[-1]
    assert message.parse_mode == ParseMode.HTML
    return message.text


async def check_text(harness: Harness) -> str:
    """What «Проверить Notion» answers."""
    await press(harness, "set:notion")
    return harness.sent()[-1].text


async def test_both_show_the_stop_with_the_base_and_the_field(
    world: Watched, harness: Harness
) -> None:
    await world.sent("Купить хлеб")
    world.notion.rename(TASKS, "Приоритет", "Важность")
    world.notion.drop(PROJECTS, "Псевдонимы")
    await world.turn()

    shown = [await settings_text(harness), await check_text(harness)]
    shown.append(requests(harness, EditMessageText)[-1].text)  # the settings drawn anew

    for text in shown:
        assert STOPPED in text
        [task_line] = [line for line in text.splitlines() if "«Приоритет»" in line]
        assert "«Задачи»" in task_line and "«Важность»" in task_line
        [project_line] = [line for line in text.splitlines() if "«Псевдонимы»" in line]
        assert "«Проекты»" in project_line
    assert texts.SETTINGS_NOTION_ON not in shown[0].splitlines()


async def test_after_the_pause_both_are_as_before(world: Watched, harness: Harness) -> None:
    await world.sent("Купить хлеб")
    before = await settings_text(harness), await check_text(harness)
    assert before[1] == texts.NOTION_ALREADY
    world.notion.rename(TASKS, "Приоритет", "Важность")
    await world.turn()
    assert STOPPED in await settings_text(harness)

    world.notion.rename(TASKS, "Важность", "Приоритет")
    await world.turn()

    assert (await settings_text(harness), await check_text(harness)) == before


async def test_a_name_the_owner_gave_is_no_markup(world: Watched, harness: Harness) -> None:
    await world.sent("Купить хлеб")
    world.notion.rename(TASKS, "Приоритет", "<b>Важность & срок")
    await world.turn()

    assert "«&lt;b&gt;Важность &amp; срок»" in await settings_text(harness)
    assert "«<b>Важность & срок»" in await check_text(harness)
    assert harness.sent()[-1].parse_mode is None


async def test_a_missing_base_is_named_first(world: Watched, harness: Harness) -> None:
    await world.sent("Купить хлеб")
    world.notion.rename(TASKS, "Приоритет", "Важность")
    await world.turn()
    world.notion.database(PROJECTS)["in_trash"] = True

    assert await check_text(harness) == texts.NOTION_PROBLEMS["base_missing"].format(base=PROJECTS)


async def test_new_databases_are_not_shown_as_stopped(world: Watched, harness: Harness) -> None:
    await world.sent("Купить хлеб")
    world.notion.rename(TASKS, "Приоритет", "Важность")
    await world.turn()
    for base in (TASKS, PROJECTS):
        database = world.notion.database(base)
        del world.notion.databases[database["id"]]
        world.notion.pages[PAGE_ID].remove(database["id"])
    async with world.uow() as uow:
        pending = await offer_recreation(uow)
        await uow.commit()
    async with world.uow() as uow:
        outcome = await recreate_notion(uow, NotionSetup(world.client, PAGE_ID), pending)
        assert outcome.problem is None
        await uow.commit()

    assert texts.SETTINGS_NOTION_ON in (await settings_text(harness)).splitlines()


async def test_every_field_renamed_fits_one_message(world: Watched, harness: Harness) -> None:
    await world.sent("Купить хлеб")
    for base in (TASKS, PROJECTS):
        for number, name in enumerate(list(world.notion.properties(base))):
            world.notion.rename(base, name, f"{number}" + "ы" * 2000)
    await world.turn()

    assert len(await settings_text(harness)) < 4096
    assert len(await check_text(harness)) < 4096
