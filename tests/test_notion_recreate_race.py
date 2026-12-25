"""«Создать базы заново» next to a check of Notion, and a press that is answered in time (F-49)."""

from uuid import UUID

import httpx
from aiogram.methods import AnswerCallbackQuery

from app.notion.client import NotionClient
from app.notion.connect import NotionSetup
from app.services.notion.service import connect_notion, recreate_notion
from tests.fake_notion import PAGE_ID, secret_token
from tests.test_notion_recreate import (  # noqa: F401 - pytest fixtures
    OFFER,
    Owner,
    factory,
    migrated,
    owner,
)
from tests.test_settings import requests


async def test_check_begun_before_the_new_ids_are_stored_does_not_undo_them(
    owner: Owner,  # noqa: F811
) -> None:
    owner.fake.delete("Задачи")
    confirm = await owner.confirmation()
    finish = []

    async def handle(request: httpx.Request) -> httpx.Response:
        while finish:
            await finish.pop().commit()
        return owner.fake._handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        setup = NotionSetup(NotionClient(secret_token(), http, sleep=owner.sleep), PAGE_ID)
        async with owner.uow() as making:
            await recreate_notion(making, setup, UUID(confirm.removeprefix(f"{OFFER}:")))
            finish.append(making)
            async with owner.uow() as checking:  # has read the old IDs by the first request
                await connect_notion(checking, setup)
                await checking.commit()

    assert await owner.stored() == owner.ids()


async def test_press_is_answered_before_notion_is_asked(owner: Owner) -> None:  # noqa: F811
    owner.fake.delete("Задачи")
    confirm = await owner.confirmation()
    answered: list[int] = []

    def handle(request: httpx.Request) -> httpx.Response:
        answered.append(len(requests(owner.harness, AnswerCallbackQuery)))
        return owner.fake._handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        usual, owner.http = owner.http, http
        owner.restart()
        await owner.press(confirm)
        owner.http = usual

    assert answered and min(answered) == 1
    assert await owner.stored() == owner.ids()
