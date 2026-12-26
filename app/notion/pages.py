"""Pages of the «Задачи» and «Проекты» databases: create, change, find, read.

Only requests; what to send and what to take is decided by `app/services/notion/`.
"""

from collections.abc import Mapping
from datetime import datetime
from typing import Any

import httpx

from app.config import NOTION_REQUEST_MAX_BYTES
from app.notion import mapping
from app.notion.client import NotionClient

Page = dict[str, Any]


async def create_page(
    client: NotionClient, data_source_id: str, properties: Mapping[str, Any]
) -> str:
    """The ID of the new page."""
    body = {
        "parent": {"type": "data_source_id", "data_source_id": data_source_id},
        "properties": properties,
    }
    _check_size(body)
    page = await client.request("POST", "/pages", body=body)
    return str(page["id"])


async def update_page(client: NotionClient, page_id: str, properties: Mapping[str, Any]) -> None:
    """Change the given properties; the others stay as they are."""
    body = {"properties": properties}
    _check_size(body)
    await client.request("PATCH", f"/pages/{page_id}", body=body)


async def pages_created_since(
    client: NotionClient, data_source_id: str, since: datetime
) -> list[Page]:
    """Pages of the data source that Notion created at `since` or later."""
    body: dict[str, Any] = {
        "filter": {"timestamp": "created_time", "created_time": {"on_or_after": since.isoformat()}},
        "page_size": 100,
    }
    pages: list[Page] = []
    while True:
        answer = await client.request("POST", f"/data_sources/{data_source_id}/query", body=body)
        pages += answer["results"]
        if not answer.get("has_more"):
            return pages
        body["start_cursor"] = answer["next_cursor"]


async def pages_edited_since(
    client: NotionClient, data_source_id: str, since: datetime | None
) -> list[Page]:
    """Pages of the data source edited at `since` or later, all of them without it."""
    body: dict[str, Any] = {
        "sorts": [{"timestamp": "last_edited_time", "direction": "ascending"}],
        "page_size": 100,
    }
    if since is not None:
        body["filter"] = {
            "timestamp": "last_edited_time",
            "last_edited_time": {"on_or_after": since.isoformat()},
        }
    pages: list[Page] = []
    while True:
        answer = await client.request("POST", f"/data_sources/{data_source_id}/query", body=body)
        pages += answer["results"]
        if not answer.get("has_more"):
            return pages
        body["start_cursor"] = answer["next_cursor"]


async def read_page(client: NotionClient, page_id: str) -> Page:
    """The page with all of its links; a page object carries only the first ones."""
    page = await client.request("GET", f"/pages/{page_id}")
    for prop in page["properties"].values():
        if prop.get("type") == "relation" and prop.get("has_more"):
            prop["relation"] = await _all_links(client, page_id, prop["id"])
            prop["has_more"] = False
    return page


async def bot_id(client: NotionClient) -> str:
    """The user Notion names as the author of the pages the bot made."""
    return str((await client.request("GET", "/users/me"))["id"])


async def linked_pages(client: NotionClient, page_id: str) -> list[str]:
    """IDs of all pages in «Проекты» of the page."""
    page = await read_page(client, page_id)
    return [link["id"] for link in page["properties"][mapping.PROJECTS]["relation"]]


async def _all_links(client: NotionClient, page_id: str, property_id: str) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    params = {"page_size": "100"}
    while True:
        answer = await client.request(
            "GET", f"/pages/{page_id}/properties/{property_id}", params=params
        )
        links += [item["relation"] for item in answer["results"]]
        if not answer.get("has_more"):
            return links
        params["start_cursor"] = answer["next_cursor"]


def page_title(page: Page) -> str:
    parts = page["properties"][mapping.TITLE]["title"]
    return "".join(part.get("plain_text") or part["text"]["content"] for part in parts)


def shown_creation(page: Page) -> datetime | None:
    """The «Создана» the page shows."""
    value = page["properties"].get(mapping.CREATED, {}).get("date")
    return datetime.fromisoformat(value["start"]) if value else None


def _check_size(body: Mapping[str, Any]) -> None:
    """Measured on the bytes httpx would send."""
    size = len(httpx.Request("POST", "https://api.notion.com", json=body).content)
    if size > NOTION_REQUEST_MAX_BYTES:
        raise mapping.MappingError(f"the request is {size} bytes, more than Notion takes")
