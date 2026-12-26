"""`PagedNotion` that the owner can edit: `last_edited_time` and what reading changes needs.

As the real API does it: `last_edited_time` is cut to the minute, a data source can be
queried by it, sorted and in portions, and text comes back with its `plain_text`.
"""

from collections.abc import Callable
from datetime import datetime
from typing import Any

import httpx

from tests.fake_notion_pages import PagedNotion


def minute(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:00.000Z")


class EditedNotion(PagedNotion):
    def __init__(self, now: Callable[[], datetime]) -> None:
        super().__init__(now)
        self.portion = 100
        # The `filter` of every query by `last_edited_time`, or None for a query of all.
        self.asked_since: list[datetime | None] = []
        # What the queries answered with, as page IDs.
        self.answered: list[str] = []
        # Called while a request is being answered.
        self.watch: Callable[[httpx.Request], None] | None = None

    # --- what the owner does ------------------------------------------------------------------

    def edit(self, page_id: str, **values: Any) -> None:
        """Set properties of a page by their names, as a change made in Notion itself."""
        page = self.made_pages[page_id]
        page["properties"].update(values)
        page["last_edited_time"] = minute(self.now())

    def add_page(self, title: str, properties: dict[str, Any]) -> str:
        """A page the owner makes in Notion."""
        page_id = self._new_id()
        self.made_pages[page_id] = {
            "id": page_id,
            "source": self.database(title)["data_sources"][0]["id"],
            "created_time": minute(self.now()),
            "last_edited_time": minute(self.now()),
            "properties": properties,
        }
        return page_id

    # --- the server ---------------------------------------------------------------------------

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self.watch is not None:
            self.watch(request)
        return super()._handle(request)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        response = super()._answer(request)
        parts = request.url.path.strip("/").split("/")[1:]
        written = (request.method, parts[:1]) in (("POST", ["pages"]), ("PATCH", ["pages"]))
        if written and response.status_code == 200:
            self.made_pages[response.json()["id"]]["last_edited_time"] = minute(self.now())
            return httpx.Response(200, json=self._page(response.json()["id"]))
        return response

    def _page(self, page_id: str) -> dict[str, Any]:
        page = super()._page(page_id)
        stored = self.made_pages[page_id]
        page["last_edited_time"] = stored.get("last_edited_time", stored["created_time"])
        for prop in page["properties"].values():
            if prop["type"] in ("title", "rich_text"):
                prop[prop["type"]] = [
                    {"plain_text": part.get("text", {}).get("content", ""), "href": None, **part}
                    for part in prop[prop["type"]]
                ]
        return page

    def _query(self, source: str, body: dict[str, Any]) -> httpx.Response:
        condition = body.get("filter")
        if condition is not None and condition.get("timestamp") == "created_time":
            return super()._query(source, body)
        if source not in self.sources:
            return httpx.Response(404, json={"code": "object_not_found"})
        found = [self._page(p["id"]) for p in self.made_pages.values() if p["source"] == source]
        since = None
        if condition is not None:
            assert condition["timestamp"] == "last_edited_time"
            since = datetime.fromisoformat(condition["last_edited_time"]["on_or_after"])
            found = [p for p in found if datetime.fromisoformat(p["last_edited_time"]) >= since]
        start = int(body.get("start_cursor", "0"))
        if not start:
            self.asked_since.append(since)
        end = start + min(self.portion, body.get("page_size", 100))
        self.answered += [p["id"] for p in found[start:end]]
        return httpx.Response(
            200,
            json={
                "results": found[start:end],
                "has_more": end < len(found),
                "next_cursor": str(end) if end < len(found) else None,
            },
        )
