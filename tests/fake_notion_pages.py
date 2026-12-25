"""`FakeNotion` with the pages of data sources, as the API of version 2026-03-11 describes them.

Creating and updating a page, reading it, reading a long relation and querying a data
source by the time the page was created. Pages keep the properties as they were written.
"""

import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

import httpx

from tests.fake_notion import FakeNotion

# A page object carries no more links than this; the rest is read separately.
RELATION_LIMIT = 25
RELATION_ID = "rel%3Aid"


class PagedNotion(FakeNotion):
    def __init__(self, now: Callable[[], datetime]) -> None:
        super().__init__()
        self.now = now
        self.made_pages: dict[str, dict[str, Any]] = {}
        # When each request came, by the test's clock.
        self.times: list[datetime] = []

    def of(self, title: str) -> list[dict[str, Any]]:
        """The pages of the database with this title, oldest first."""
        source = self.database(title)["data_sources"][0]["id"]
        return [p for p in self.made_pages.values() if p["source"] == source]

    def sent(self) -> list[tuple[str, str]]:
        return [(r.method, r.url.path.removeprefix("/v1")) for r in self.requests]

    def writes(self) -> list[tuple[str, dict[str, Any]]]:
        """Every attempt to create or change a page: method and the properties sent."""
        return [
            (r.method, json.loads(r.content)["properties"])
            for r in self.requests
            if r.url.path.startswith("/v1/pages") and r.method in ("POST", "PATCH")
        ]

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.times.append(self.now())
        return super()._handle(request)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")[1:]
        method = request.method
        if method == "POST" and parts == ["pages"]:
            body = json.loads(request.content)
            source = body["parent"]["data_source_id"]
            if source not in self.sources:
                return httpx.Response(404, json={"code": "object_not_found"})
            page_id = self._new_id()
            self.made_pages[page_id] = {
                "id": page_id,
                "source": source,
                "created_time": self.now().strftime("%Y-%m-%dT%H:%M:00.000Z"),
                "properties": body["properties"],
            }
            return httpx.Response(200, json=self._page(page_id))
        if parts[0] == "pages" and parts[1] not in self.made_pages:
            return httpx.Response(404, json={"code": "object_not_found"})
        if method == "PATCH" and parts[0] == "pages":
            body = json.loads(request.content)
            self.made_pages[parts[1]]["properties"].update(body["properties"])
            return httpx.Response(200, json=self._page(parts[1]))
        if method == "GET" and parts[0] == "pages" and len(parts) == 2:
            return httpx.Response(200, json=self._page(parts[1]))
        if method == "GET" and parts[0] == "pages" and parts[2] == "properties":
            return self._links(request, parts[1])
        if method == "POST" and parts[0] == "data_sources" and parts[2:] == ["query"]:
            return self._query(parts[1], json.loads(request.content))
        return super()._answer(request)

    def _page(self, page_id: str) -> dict[str, Any]:
        stored = self.made_pages[page_id]
        properties: dict[str, Any] = {}
        for name, value in stored["properties"].items():
            [kind] = value
            properties[name] = {"id": name, "type": kind, **value}
            if kind == "relation":
                properties[name]["id"] = RELATION_ID
                properties[name]["has_more"] = len(value[kind]) > RELATION_LIMIT
                properties[name]["relation"] = value[kind][:RELATION_LIMIT]
        return {
            "object": "page",
            "id": page_id,
            "in_trash": False,
            "created_time": stored["created_time"],
            "properties": properties,
        }

    def _links(self, request: httpx.Request, page_id: str) -> httpx.Response:
        links = self.made_pages[page_id]["properties"]["Проекты"]["relation"]
        start = int(request.url.params.get("start_cursor", "0"))
        end = start + RELATION_LIMIT
        return httpx.Response(
            200,
            json={
                "object": "list",
                "results": [{"type": "relation", "relation": link} for link in links[start:end]],
                "has_more": end < len(links),
                "next_cursor": str(end) if end < len(links) else None,
            },
        )

    def _query(self, source: str, body: dict[str, Any]) -> httpx.Response:
        found = [p for p in self.made_pages.values() if p["source"] == source]
        condition = body.get("filter")
        if condition is not None:
            since = datetime.fromisoformat(condition["created_time"]["on_or_after"])
            found = [p for p in found if datetime.fromisoformat(p["created_time"]) >= since]
        return httpx.Response(
            200,
            json={
                "results": [self._page(p["id"]) for p in found],
                "has_more": False,
                "next_cursor": None,
            },
        )
