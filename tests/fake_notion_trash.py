"""The trash of `FakeNotion`, as the API of version 2026-03-11 describes it.

A page is moved there and back by `in_trash`; a page in the trash is not in the answers of
a query, is read by itself with `in_trash`, and its properties cannot be changed. A page
removed for good is not found.
"""

import json
from typing import Any

import httpx

from tests.fake_notion_edits import EditedNotion, minute
from tests.fake_notion_pages import PagedNotion


class Trashing(PagedNotion):
    """Mixed into a fake with pages; a fake already made may take one of the classes below."""

    # What tests arrange and look at.

    def trash(self, page_id: str) -> None:
        """The owner moves the page to the trash; links to it vanish from other pages."""
        self._set_trash(page_id, True)
        for page in self.made_pages.values():
            for name in ("Проекты", "Задачи"):
                links = page["properties"].get(name, {}).get("relation")
                if links:
                    links[:] = [link for link in links if link["id"] != page_id]

    def restore(self, page_id: str) -> None:
        self._set_trash(page_id, False)

    def destroy(self, page_id: str) -> None:
        del self.made_pages[page_id]

    def trashed(self, page_id: str) -> bool:
        return bool(self.made_pages[page_id].get("trashed", False))

    def trash_requests(self) -> list[bool]:
        """Every `in_trash` the bot has sent."""
        bodies = [
            json.loads(r.content)
            for r in self.requests
            if r.method == "PATCH" and r.url.path.startswith("/v1/pages/")
        ]
        return [body["in_trash"] for body in bodies if "in_trash" in body]

    # The server.

    def _set_trash(self, page_id: str, value: bool) -> None:
        page = self.made_pages[page_id]
        page["trashed"] = value
        page["last_edited_time"] = minute(self.now())

    def _page(self, page_id: str) -> dict[str, Any]:
        page = super()._page(page_id)
        page["in_trash"] = self.trashed(page_id)
        return page

    def _answer(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")[1:]
        if request.method == "PATCH" and parts[0] == "pages" and parts[1] in self.made_pages:
            body = json.loads(request.content)
            if "in_trash" in body:
                self._set_trash(parts[1], body["in_trash"])
                return httpx.Response(200, json=self._page(parts[1]))
            if self.trashed(parts[1]):
                return httpx.Response(400, json={"code": "validation_error"})
        return super()._answer(request)

    def _query(self, source: str, body: dict[str, Any]) -> httpx.Response:
        answer = super()._query(source, body).json()
        answer["results"] = [page for page in answer["results"] if not page["in_trash"]]
        return httpx.Response(200, json=answer)


class TrashingNotion(Trashing, PagedNotion):
    """For a `PagedNotion`."""


class TrashingEdits(Trashing, EditedNotion):
    """For an `EditedNotion`."""
