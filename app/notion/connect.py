"""Creating the «Задачи» and «Проекты» databases on the owner's page (F-49, ADR-028).

Safe to run again. A database that is already recorded is kept; one that was created but
not recorded (a lost answer, a lost transaction) is found on the page by its title and
fields, so a second copy is never made.
"""

import asyncio
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.notion import mapping
from app.notion.client import NotionClient, NotionError
from app.services.results import NotionProblem

TASKS_TITLE = "Задачи"
PROJECTS_TITLE = "Проекты"
# The other side of «Проекты»: Notion fills it itself.
PROJECT_TASKS = "Задачи"
PAGE_ID = re.compile(r"[0-9a-fA-F]{32}$")

Schema = dict[str, dict[str, Any]]
Database = dict[str, Any]

logger = logging.getLogger(__name__)


class NotionSetup:
    """What connecting needs; one per process, so that two presses do not run at once."""

    def __init__(self, client: NotionClient, parent_page: str) -> None:
        self.client = client
        # An ID or a link to the page, as written in NOTION_PARENT_PAGE_ID.
        self.parent_page = parent_page
        self.lock = asyncio.Lock()
        # Users whose last check found a database gone; forgotten at a restart.
        self.gone: set[int] = set()


@dataclass
class Bases:
    """The databases after a run; the IDs are filled as far as it got."""

    projects_id: str | None
    tasks_id: str | None
    created: list[str] = field(default_factory=list)
    problem: NotionProblem | None = None
    base: str | None = None  # the one that is missing
    gone: list[str] = field(default_factory=list)  # missing and not in the trash


async def ensure_databases(
    setup: NotionSetup,
    *,
    projects_id: str | None,
    tasks_id: str | None,
    connected: bool,
    categories: Sequence[str],
    replace: bool = False,
) -> Bases:
    """Find or create both databases.

    Once `connected`, a recorded database that is gone is reported and not replaced: it
    may be in the trash with the owner's tasks, or only the access to it was taken away.
    With `replace` (the owner has confirmed it) a new one is made for it, unless it is in the
    trash; a tasks database that is left is linked to the new projects.
    """
    bases = Bases(projects_id, tasks_id)
    page = page_id(setup.parent_page)
    if page is None:
        bases.problem = NotionProblem.BAD_PAGE_ID
        return bases
    client = setup.client
    try:
        projects = await _read(client, projects_id)
        tasks = await _read(client, tasks_id)
        if connected:
            missing = [
                (title, found is None)
                for title, recorded, found in (
                    (PROJECTS_TITLE, projects_id, projects),
                    (TASKS_TITLE, tasks_id, tasks),
                )
                if recorded and not _usable(found)
            ]
            trashed = [title for title, gone in missing if not gone]
            if missing and not trashed:
                # Without the page nothing can be made, and it is the access that is lost.
                await client.request("GET", f"/blocks/{page}/children", params={"page_size": "1"})
                bases.gone = [title for title, _ in missing]
            if trashed or (missing and not replace):
                bases.problem = NotionProblem.BASE_MISSING
                bases.base = (trashed or bases.gone)[0]
                return bases
            if _usable(projects) and _usable(tasks):
                return bases
        projects = projects if _usable(projects) else None
        tasks = tasks if _usable(tasks) else None

        schema = projects_schema(categories)
        if projects is None:
            projects = await _find(client, page, PROJECTS_TITLE, schema)
        if projects is None:
            projects = await _create(client, page, PROJECTS_TITLE, schema)
            bases.created.append(PROJECTS_TITLE)
        bases.projects_id = projects["id"]
        projects_source = await data_source(client, bases.projects_id, schema)

        schema = tasks_schema(categories, projects_source["id"])
        if tasks is None:
            tasks = await _find(client, page, TASKS_TITLE, schema)
        if tasks is None:
            tasks = await _create(client, page, TASKS_TITLE, schema)
            bases.created.append(TASKS_TITLE)
        elif replace:
            await _link_to_projects(client, tasks["id"], schema)
        bases.tasks_id = tasks["id"]
        tasks_source = await data_source(client, bases.tasks_id, schema)

        await _name_back_relation(client, projects_source["id"], tasks_source["id"])
    except NotionError as error:
        bases.problem = _problem(error)
    except (KeyError, IndexError, TypeError, AttributeError):
        logger.exception("unexpected answer of Notion", extra={"action": "notion"})
        bases.problem = NotionProblem.REJECTED
    return bases


def page_id(value: str) -> str | None:
    """The ID from an ID with or without dashes, or from a link to the page."""
    path = re.split(r"[?#]", value.strip())[0].rstrip("/")
    found = PAGE_ID.search(path.rsplit("/", 1)[-1].replace("-", ""))
    return found[0].lower() if found else None


# --- The fields, as docs/DATABASE.md lists them ---


def tasks_schema(categories: Sequence[str], projects_source_id: str) -> Schema:
    return {
        mapping.TITLE: {"title": {}},
        mapping.DESCRIPTION: {"rich_text": {}},
        mapping.STATUS: _select(mapping.TASK_STATUS_LABELS.values()),
        mapping.PRIORITY: _select(mapping.PRIORITY_LABELS.values()),
        mapping.KIND: _select(mapping.KIND_LABELS.values()),
        mapping.CATEGORY: _select(categories),
        mapping.PROJECTS: {
            "relation": {
                "data_source_id": projects_source_id,
                "type": "dual_property",
                "dual_property": {"synced_property_name": PROJECT_TASKS},
            }
        },
        mapping.DUE: {"date": {}},
        mapping.SOURCE: _select(mapping.SOURCE_LABELS.values()),
        mapping.CREATED: {"date": {}},  # not Created time: the owner's decision, ADR-027
        mapping.COMPLETED: {"date": {}},
    }


def projects_schema(categories: Sequence[str]) -> Schema:
    return {
        mapping.TITLE: {"title": {}},
        mapping.ALIASES: {"rich_text": {}},
        mapping.CATEGORY: _select(categories),
        mapping.STATUS: _select(mapping.PROJECT_STATUS_LABELS.values()),
        mapping.DESCRIPTION: {"rich_text": {}},
    }


def _select(names: Any) -> dict[str, Any]:
    return {"select": {"options": [{"name": name} for name in names]}}


# --- Requests ---


async def _read(client: NotionClient, database_id: str | None) -> Database | None:
    """The database with this ID, maybe in the trash; None if Notion does not show it.

    Notion answers the same whether it was deleted for good or the access was taken away.
    """
    if database_id is None:
        return None
    try:
        return await client.request("GET", f"/databases/{database_id}")
    except NotionError as error:
        if error.status == 404:
            return None
        raise


def _usable(database: Database | None) -> bool:
    return database is not None and not database.get("in_trash")


async def _find(client: NotionClient, page: str, title: str, schema: Schema) -> Database | None:
    """A database of this title on the page that has all these fields."""
    params = {"page_size": "100"}
    while True:
        answer = await client.request("GET", f"/blocks/{page}/children", params=params)
        for block in answer["results"]:
            if block.get("type") != "child_database" or block["child_database"]["title"] != title:
                continue
            try:
                database = await _read(client, block["id"])
            except NotionError as error:
                if error.status != 400:
                    raise
                continue  # a linked view of a database cannot be read
            if database is None or not _usable(database) or not database.get("data_sources"):
                continue
            source = await data_source(client, database["id"], schema)
            if _fits(source, schema):
                return database
        if not answer.get("has_more"):
            return None
        params["start_cursor"] = answer["next_cursor"]


async def _create(client: NotionClient, page: str, title: str, schema: Schema) -> Database:
    return await client.request(
        "POST",
        "/databases",
        body={
            "parent": {"type": "page_id", "page_id": page},
            "title": [{"type": "text", "text": {"content": title}}],
            "initial_data_source": {"properties": schema},
        },
    )


async def data_source(client: NotionClient, database_id: str, schema: Schema) -> dict[str, Any]:
    """The data source of the database that has the fields, or else its first one."""
    database = await client.request("GET", f"/databases/{database_id}")
    first = None
    for reference in database.get("data_sources", []):
        source = await client.request("GET", f"/data_sources/{reference['id']}")
        if _fits(source, schema):
            return source
        first = first or source
    if first is None:
        raise KeyError("data_sources")
    return first


def _fits(source: Mapping[str, Any], schema: Schema) -> bool:
    properties = source["properties"]
    for name, config in schema.items():
        [kind] = config
        prop = properties.get(name)
        if prop is None or prop["type"] != kind:
            return False
        if kind == "relation" and (
            prop["relation"]["data_source_id"] != config["relation"]["data_source_id"]
        ):
            return False
    return True


async def _link_to_projects(client: NotionClient, tasks_id: str, schema: Schema) -> None:
    """Point «Проекты» of a tasks database that was kept at the new projects."""
    others = {name: config for name, config in schema.items() if name != mapping.PROJECTS}
    source = await data_source(client, tasks_id, others)
    if not _fits(source, {mapping.PROJECTS: schema[mapping.PROJECTS]}):
        await client.request(
            "PATCH",
            f"/data_sources/{source['id']}",
            body={"properties": {mapping.PROJECTS: schema[mapping.PROJECTS]}},
        )


async def _name_back_relation(
    client: NotionClient, projects_source: str, tasks_source: str
) -> None:
    """Call the other side of «Проекты» «Задачи» if Notion gave it another name."""
    source = await client.request("GET", f"/data_sources/{projects_source}")
    if PROJECT_TASKS in source["properties"]:
        return
    for name, prop in source["properties"].items():
        if prop["type"] == "relation" and prop["relation"]["data_source_id"] == tasks_source:
            await client.request(
                "PATCH",
                f"/data_sources/{projects_source}",
                body={"properties": {name: {"name": PROJECT_TASKS}}},
            )
            return


def _problem(error: NotionError) -> NotionProblem:
    status = error.status
    if status == 401:
        return NotionProblem.UNAUTHORIZED
    if status == 403:
        return NotionProblem.FORBIDDEN
    if status == 404:
        return NotionProblem.PAGE_NOT_FOUND
    if status is None or status in (409, 429) or status >= 500:
        return NotionProblem.UNAVAILABLE
    return NotionProblem.REJECTED
