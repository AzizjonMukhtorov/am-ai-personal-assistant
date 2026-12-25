"""An in-memory Notion behind `httpx.MockTransport`: tests never reach the real one.

Only what connecting needs, shaped as the public API of version 2026-03-11 describes it:
the child blocks of a page, databases with their data sources, and two-way relations.
"""

import json
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import SecretStr

PAGE_ID = "0123456789abcdef0123456789abcdef"  # pragma: allowlist secret (a made-up page)
TOKEN = "ntn_test_only_token_value"  # pragma: allowlist secret
VERSION = "2026-03-11"


@dataclass
class Failure:
    method: str
    path: str  # prefix
    status: int | None = None
    error: type[httpx.HTTPError] | None = None
    after: bool = False  # the request is carried out and the answer is lost
    times: int = 1
    title: str | None = None  # only the creation of the database with this title
    retry_after: str | None = None


class FakeNotion:
    def __init__(self, *, page_size: int = 100, names_synced: bool = True) -> None:
        self.databases: dict[str, dict[str, Any]] = {}
        self.sources: dict[str, dict[str, Any]] = {}
        self.pages: dict[str, list[str]] = {PAGE_ID: []}  # page -> child database IDs
        self.requests: list[httpx.Request] = []
        self.failures: list[Failure] = []
        self.page_size = page_size
        self.names_synced = names_synced
        self._number = 0

    # --- what tests arrange and look at ------------------------------------------------------

    def fail(self, method: str, path: str, **failure: Any) -> None:
        self.failures.append(Failure(method, path, **failure))

    def add_database(self, title: str, properties: dict[str, Any], page: str = PAGE_ID) -> str:
        database_id, source_id = self._new_id(), self._new_id()
        self.sources[source_id] = {
            "object": "data_source",
            "id": source_id,
            "in_trash": False,
            "properties": {},
        }
        self.databases[database_id] = {
            "object": "database",
            "id": database_id,
            "in_trash": False,
            "title": [{"type": "text", "plain_text": title, "text": {"content": title}}],
            "parent": {"type": "page_id", "page_id": page},
            "data_sources": [{"id": source_id, "name": title}],
        }
        self.pages[page].append(database_id)
        for name, config in properties.items():
            self._add_property(source_id, name, config)
        return database_id

    def titles(self) -> list[str]:
        return sorted(d["title"][0]["plain_text"] for d in self.databases.values())

    def database(self, title: str) -> dict[str, Any]:
        [found] = [d for d in self.databases.values() if d["title"][0]["plain_text"] == title]
        return found

    def source(self, title: str) -> dict[str, Any]:
        return self.sources[self.database(title)["data_sources"][0]["id"]]

    def properties(self, title: str) -> dict[str, Any]:
        return self.source(title)["properties"]

    def made(self, method: str, path: str = "/v1/") -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path.startswith(path)]

    def http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self._handle))

    # --- the server ---------------------------------------------------------------------------

    def _new_id(self) -> str:
        self._number += 1
        return f"00000000-0000-4000-8000-{self._number:012d}"

    def _add_property(self, source_id: str, name: str, config: dict[str, Any]) -> None:
        kind = config.get("type") or next(iter(config))
        value = dict(config.get(kind) or {})
        if kind == "relation":
            target = value["data_source_id"]
            if "dual_property" in value:
                synced = value["dual_property"].get("synced_property_name")
                if not synced or not self.names_synced:
                    synced = f"Related to {name}"
                value["dual_property"] = {"synced_property_name": synced}
                self.sources[target]["properties"][synced] = {
                    "id": self._new_id(),
                    "name": synced,
                    "type": "relation",
                    "relation": {"data_source_id": source_id},
                }
        self.sources[source_id]["properties"][name] = {
            "id": self._new_id(),
            "name": name,
            "type": kind,
            kind: value,
        }

    def _failure(self, request: httpx.Request) -> Failure | None:
        for failure in self.failures:
            if failure.method != request.method or not request.url.path.startswith(failure.path):
                continue
            if failure.title is not None:
                title = json.loads(request.content)["title"][0]["text"]["content"]
                if title != failure.title:
                    continue
            if failure.times:
                failure.times -= 1
                return failure
        return None

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        failure = self._failure(request)
        if failure is None:
            return self._answer(request)
        if failure.after:
            self._answer(request)
        if failure.error is not None:
            raise failure.error("boom", request=request)
        assert failure.status is not None
        headers = {"Retry-After": failure.retry_after} if failure.retry_after else {}
        return httpx.Response(
            failure.status,
            headers=headers,
            # Real messages name the connection and IDs; none of it may reach the owner.
            json={
                "object": "error",
                "status": failure.status,
                "code": "some_code",
                "message": "English details from Notion",
            },
        )

    def _answer(self, request: httpx.Request) -> httpx.Response:
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"code": "unauthorized"})
        if request.headers.get("Notion-Version") != VERSION:
            return httpx.Response(400, json={"code": "missing_version"})
        parts = request.url.path.strip("/").split("/")[1:]
        method = request.method
        if method == "GET" and parts[0] == "blocks" and parts[2] == "children":
            return self._children(request, parts[1])
        if method == "POST" and parts == ["databases"]:
            return self._create(json.loads(request.content))
        if method == "GET" and parts[0] == "databases":
            return _found(self.databases.get(parts[1]))
        if method == "GET" and parts[0] == "data_sources":
            return _found(self.sources.get(parts[1]))
        if method == "PATCH" and parts[0] == "data_sources":
            return self._rename(parts[1], json.loads(request.content))
        return httpx.Response(400, json={"code": "invalid_request_url"})

    def _children(self, request: httpx.Request, page: str) -> httpx.Response:
        page = page.replace("-", "")
        if page not in self.pages:
            return httpx.Response(404, json={"code": "object_not_found"})
        blocks: list[dict[str, Any]] = [{"id": "text", "type": "paragraph", "paragraph": {}}]
        blocks += [
            {
                "id": database_id,
                "type": "child_database",
                "child_database": {"title": self.databases[database_id]["title"][0]["plain_text"]},
            }
            for database_id in self.pages[page]
            if not self.databases[database_id]["in_trash"]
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

    def _create(self, body: dict[str, Any]) -> httpx.Response:
        page = body["parent"]["page_id"].replace("-", "")
        if body["parent"]["type"] != "page_id" or page not in self.pages:
            return httpx.Response(404, json={"code": "object_not_found"})
        properties = body["initial_data_source"]["properties"]
        kinds = [c.get("type") or next(iter(c)) for c in properties.values()]
        if kinds.count("title") != 1:
            return httpx.Response(400, json={"code": "validation_error"})
        database_id = self.add_database(body["title"][0]["text"]["content"], properties, page)
        return httpx.Response(200, json=self.databases[database_id])

    def _rename(self, source_id: str, body: dict[str, Any]) -> httpx.Response:
        properties = self.sources[source_id]["properties"]
        for old, change in body["properties"].items():
            key = next(k for k, p in properties.items() if old in (k, p["id"]))
            prop = properties.pop(key)
            prop["name"] = change["name"]
            properties[change["name"]] = prop
        return httpx.Response(200, json=self.sources[source_id])


def _found(value: dict[str, Any] | None) -> httpx.Response:
    if value is None:
        return httpx.Response(404, json={"code": "object_not_found"})
    return httpx.Response(200, json=value)


def secret_token() -> SecretStr:
    return SecretStr(TOKEN)
