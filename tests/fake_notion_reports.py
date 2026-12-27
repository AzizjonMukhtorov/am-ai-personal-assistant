"""Ordinary pages under a page of `FakeNotion`, as the API of version 2026-03-11 describes them.

A page is made under another page with its content at once; its parent lists it among its
child blocks, but not when it is in the trash. The limits of a request are checked: 100
blocks, 100 rich text objects in a block, 2000 UTF-16 units in one of them, 500 KB.
"""

import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

import httpx

from tests.fake_notion import PAGE_ID
from tests.fake_notion_edits import EditedNotion
from tests.fake_notion_trash import Trashing


class ReportingNotion(Trashing, EditedNotion):
    def __init__(self, now: Callable[[], datetime]) -> None:
        super().__init__(now)
        # Page ID -> parent, title, content and whether it is in the trash.
        self.plain: dict[str, dict[str, Any]] = {}
        # The answer for the next page made with a title that starts so is lost.
        self.lose: str | None = None

    # --- what tests look at and arrange -------------------------------------------------------

    def under(self, parent: str) -> list[dict[str, Any]]:
        """The pages of a page that are not in the trash, oldest first."""
        return [
            page
            for page in self.plain.values()
            if _key(page["parent"]) == _key(parent) and not page["in_trash"]
        ]

    def reports_pages(self) -> list[dict[str, Any]]:
        return [page for page in self.under(PAGE_ID) if page["title"] == "Отчёты"]

    def reports(self) -> list[dict[str, Any]]:
        [root] = self.reports_pages()
        return self.under(root["id"])

    def bin(self, page_id: str) -> None:
        """The owner moves an ordinary page to the trash."""
        self.plain[page_id]["in_trash"] = True

    def creations(self) -> list[dict[str, Any]]:
        """Every request to make an ordinary page."""
        bodies = [json.loads(r.content) for r in self.made("POST", "/v1/pages")]
        return [body for body in bodies if "page_id" in body["parent"]]

    # --- the server ---------------------------------------------------------------------------

    def _answer(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")[1:]
        if request.method == "POST" and parts == ["pages"]:
            body = json.loads(request.content)
            if "page_id" in body["parent"]:
                return self._make(request, body)
        if request.method == "GET" and parts[0] == "pages" and parts[1] in self.plain:
            return httpx.Response(200, json=self._plain(parts[1]))
        if request.method == "GET" and parts[0] == "blocks" and parts[2:] == ["children"]:
            return self._child_blocks(request, parts[1])
        return super()._answer(request)

    def _make(self, request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        parent = body["parent"]["page_id"]
        known = [page for page in self.plain if _key(page) == _key(parent)]
        if _key(parent) != _key(PAGE_ID) and not known:
            return httpx.Response(404, json={"code": "object_not_found"})
        if known and self.plain[known[0]]["in_trash"]:
            return httpx.Response(400, json={"code": "validation_error"})
        title = body["properties"]["title"]["title"]
        children = body.get("children", [])
        texts = [title, *(block[block["type"]]["rich_text"] for block in children)]
        if (
            len(request.content) > 500_000
            or len(children) > 100
            or any(len(parts) > 100 for parts in texts)
            or any(_units(part["text"]["content"]) > 2000 for parts in texts for part in parts)
        ):
            return httpx.Response(400, json={"code": "validation_error"})
        page_id = self._new_id()
        self.plain[page_id] = {
            "id": page_id,
            "parent": parent,
            "title": _text(title),
            "children": children,
            "in_trash": False,
        }
        if self.lose is not None and _text(title).startswith(self.lose):
            self.lose = None
            raise httpx.ReadTimeout("lost", request=request)
        return httpx.Response(200, json=self._plain(page_id))

    def _plain(self, page_id: str) -> dict[str, Any]:
        page = self.plain[page_id]
        return {"object": "page", "id": page_id, "in_trash": page["in_trash"], "properties": {}}

    def _child_blocks(self, request: httpx.Request, parent: str) -> httpx.Response:
        blocks: list[dict[str, Any]] = []
        if parent.replace("-", "") in self.pages:
            blocks.append({"id": "text", "type": "paragraph", "paragraph": {}})
            blocks += [
                {
                    "id": database,
                    "type": "child_database",
                    "child_database": {"title": self.databases[database]["title"][0]["plain_text"]},
                }
                for database in self.pages[parent.replace("-", "")]
                if not self.databases[database]["in_trash"]
            ]
        elif parent not in self.plain:
            return httpx.Response(404, json={"code": "object_not_found"})
        blocks += [
            {"id": page["id"], "type": "child_page", "child_page": {"title": page["title"]}}
            for page in self.under(parent)
        ]
        start = int(request.url.params.get("start_cursor", "0"))
        end = start + self.page_size
        return httpx.Response(
            200,
            json={
                "results": blocks[start:end],
                "has_more": end < len(blocks),
                "next_cursor": str(end) if end < len(blocks) else None,
            },
        )


def lines(page: dict[str, Any]) -> list[str]:
    """The text of every block of a page."""
    return [_text(block[block["type"]]["rich_text"]) for block in page["children"]]


def _text(parts: list[dict[str, Any]]) -> str:
    return "".join(part["text"]["content"] for part in parts)


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _key(page_id: str) -> str:
    return page_id.replace("-", "")
