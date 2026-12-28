"""The pause while the fields of a database are not the ones the bot made (F-53, ADR-033).

What the last check found is kept in a row of `pending_actions`, one for a user: it lives
across restarts, so the owner is told once. Its arguments hold, by database ID, the marks
of the fields that were right (`fields`), the field each ID was seen at (`ids`), what is
wrong now (`problems`) and the fields that had another type or target (`retyped`); and what
of the problems the owner was told of (`told`).

A field that was made anew, or had another type, may be empty on every page. Its values are
queued to be written again, and until they are, its emptiness is no edit of the owner. A
field that was there before and is back holds the values of that time: they are written over
too, and only what the owner writes in it now counts.

What is sent goes by the names of the fields, so between two looks it may reach another field
of the bot, and Notion takes it. Until a look finds the fields right, what was sent is kept in
rows of `pending_actions` (`SENT_TOOL`), and if two fields had each other's names, both are
written again on those pages (F-54).
"""

import logging
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import asdict
from datetime import timedelta
from functools import partial
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import NOTION_FIND_AFTER_S
from app.db.models import PendingAction, UserSettings
from app.notion import mapping, pages, schema
from app.notion.client import NotionClient, NotionError
from app.notion.connect import PROJECTS_TITLE, TASKS_TITLE, projects_schema, tasks_schema
from app.services.clock import Clock
from app.services.notion.repository import NEVER
from app.services.results import NotionField, NotionSchemaBreak
from app.services.uow import UnitOfWork

SCHEMA_TOOL = "notion_schema"
SENT_TOOL = "notion_sent"
TITLES = {"task": TASKS_TITLE, "project": PROJECTS_TITLE}

SourceOf = Callable[[str, str], Awaitable[str]]
# Database ID -> what is wrong with its fields and the marks of the right ones.
Found = dict[str, tuple[list[schema.Mismatch], schema.Marks]]
UNKNOWN = "?"  # the data source of the projects was not asked for

logger = logging.getLogger(__name__)


class SchemaBroken(Exception):
    """Nothing is to be sent: the structure of a database was changed."""


async def check_schema(
    session_factory: async_sessionmaker[AsyncSession],
    client: NotionClient,
    user_id: int,
    *,
    clock: Clock,
    source_of: SourceOf,
    sources_known: Mapping[str, str],
    forget: Callable[[str], None],
    only: str | None = None,
) -> bool:
    """Look at the fields of the databases; whether the sync is paused now.

    A database that is in the trash or not found is no change of its fields. With `only`, the
    database of this type of record is looked at, with one request, and the target of its
    relation only if the data source of the other one is known (`sources_known`).
    """
    uow_of = partial(UnitOfWork, session_factory, user_id, origin="notion", clock=clock)
    async with uow_of() as uow:
        databases = _databases(await uow.settings.row())
        known = _bases(await _row(uow))
    checked = [each for each in databases if only is None or each == only]  # projects first
    sources: dict[str, dict[str, Any]] = {}
    for entity_type in checked:
        database_id = databases[entity_type]
        try:
            source_id = await source_of(database_id, entity_type)
            source = await client.request("GET", f"/data_sources/{source_id}")
        except NotionError as error:
            if error.status != 404:
                raise
            forget(database_id)
            continue
        if not source.get("in_trash"):
            sources[entity_type] = source
    projects = sources.get("project")
    if projects is not None:
        projects_source: str | None = str(projects["id"])
    elif "project" in checked:
        projects_source = None  # there is nothing to compare the relation with
    else:
        projects_source = sources_known.get(databases.get("project", ""), UNKNOWN)
    found: Found = {}
    for entity_type, source in sources.items():
        database_id = databases[entity_type]
        expected = _expected(entity_type, projects_source)
        prior = known.get(database_id, {})
        wrong, marks = schema.compare(source, expected, prior.get("fields", {}), _ids(prior))
        if projects_source == UNKNOWN:
            wrong = [each for each in wrong if each.problem != schema.TARGET]
        if wrong:
            forget(database_id)  # asked anew the next time
            if await pages.database_gone(client, database_id):
                continue
            # Notion may take the relation away with the database it led to.
            if (
                entity_type == "task"
                and any(each.field == mapping.PROJECTS for each in wrong)
                and await pages.database_gone(client, databases["project"])
            ):
                wrong = [each for each in wrong if each.field != mapping.PROJECTS]
        found[database_id] = (wrong, marks)
    looked_at = {databases[each] for each in checked}
    async with uow_of() as uow:
        settings = await uow.settings.lock()
        if _databases(settings) != databases:  # replaced meanwhile
            return await is_paused(uow)
        paused = await _note(uow, databases, looked_at, found)
        await uow.commit()
    return paused


async def _note(
    uow: UnitOfWork, databases: dict[str, str], looked_at: set[str], found: Found
) -> bool:
    """Store what the check found; queue the values of the fields that may be empty."""
    user_id = uow.user_id
    await _write_misplaced(uow, databases, found)
    row = await _row(uow)
    known = _bases(row)
    was_paused = bool(_problems(row, databases))
    bases: dict[str, Any] = {}
    unseen: list[str] = []
    paused = False
    for entity_type, database_id in databases.items():
        prior = known.get(database_id, {})
        fields = dict(prior.get("fields", {}))
        ids = _ids(prior)
        retyped = set(prior.get("retyped", []))
        # A field never seen right: nothing says that it kept its values.
        retyped |= {each["field"] for each in prior.get("problems", [])} - set(fields)
        if database_id not in looked_at:
            problems = prior.get("problems", [])
            bases[database_id] = _entry(entity_type, fields, ids, problems, retyped)
            paused = paused or bool(prior.get("problems"))
            continue
        if database_id not in found:  # not there: nothing is known to be wrong
            bases[database_id] = _entry(entity_type, fields, ids, [], retyped)
            unseen.append(database_id)
            continue
        wrong, marks = found[database_id]
        emptied = sorted(
            name
            for name, mark in marks.items()
            if name in retyped or _made_anew(fields.get(name), mark)
        )
        # One that was right before and is back: what it holds is as old as that.
        old = [
            name
            for name in emptied
            if name in fields and fields[name][0] != marks[name][0] and marks[name][0] in ids
        ]
        if emptied:
            await uow.outbox.refill(entity_type, [name for name in emptied if name not in old])
            last_sync = (await uow.settings.row()).notion_last_sync_at
            await uow.outbox.refill(entity_type, old, stale_since=last_sync or uow.clock.now())
            _log(user_id, "%s: written again: %s", entity_type, ", ".join(emptied))
        retyped |= {each.field for each in wrong if each.problem in (schema.TYPE, schema.TARGET)}
        ids |= {mark[0]: name for name, mark in marks.items() if mark[0]}
        problems = [asdict(each) for each in wrong]
        bases[database_id] = _entry(
            entity_type, fields | marks, ids, problems, retyped - set(marks)
        )
        if wrong:
            paused = True
            if not was_paused:
                _log(user_id, "paused, %s: %s", entity_type, ", ".join(e.field for e in wrong))
    # What is right again is told anew if it breaks once more.
    current = {
        _problem_key(database_id, each)
        for database_id, base in bases.items()
        for each in base["problems"]
    }
    told = [
        key
        for key in (row.arguments["told"] if row is not None else [])
        if key in current or key.split("|")[0] in unseen
    ]
    arguments = {"bases": bases, "told": told}
    now = uow.clock.now()
    if row is None:
        uow.pending.add(
            PendingAction(
                user_id=user_id,
                tool_name=SCHEMA_TOOL,
                arguments=arguments,
                expires_at=now,
                resolved_at=now,  # a note, not a question
            )
        )
    elif row.arguments != arguments:
        row.arguments = arguments
    if was_paused and not paused:
        # What was put off meanwhile goes now.
        await uow.outbox.hurry(now + timedelta(seconds=NOTION_FIND_AFTER_S))
        _log(user_id, "goes on")
    return paused


async def note_sent(
    uow: UnitOfWork, entity_type: str, entity_id: int, database_id: str, names: Collection[str]
) -> None:
    """Keep what Notion has taken until the next look says which fields it went to."""
    now = uow.clock.now()
    uow.pending.add(
        PendingAction(
            user_id=uow.user_id,
            tool_name=SENT_TOOL,
            arguments={
                "database": database_id,
                "entity": entity_type,
                "id": entity_id,
                "fields": sorted(names),
            },
            expires_at=now,
            resolved_at=now,  # a note, not a question
        )
    )
    await uow.session.flush()


async def _write_misplaced(uow: UnitOfWork, databases: dict[str, str], found: Found) -> None:
    """Queue again what was sent since the last look to a field under the name of another.

    The one it was meant for has an old value then, and the other one a foreign value.
    """
    settled = []
    misplaced: dict[tuple[str, str], set[int]] = {}  # type of record and field -> records
    for row in await uow.pending.of_tool(SENT_TOOL):
        sent = row.arguments
        if sent["database"] not in found:
            if sent["database"] not in databases.values():  # replaced since
                settled.append(row.id)
            continue
        settled.append(row.id)
        for each in found[sent["database"]][0]:
            if each.problem == schema.OTHER and each.was and each.field in sent["fields"]:
                for name in (each.field, each.was):
                    misplaced.setdefault((sent["entity"], name), set()).add(sent["id"])
    for (entity_type, name), ids in misplaced.items():
        await uow.outbox.refill(entity_type, [name], only=ids, stale_since=NEVER)
    await uow.pending.remove(settled)


async def is_paused(uow: UnitOfWork) -> bool:
    """By the last check, and only for the databases recorded now."""
    return bool(await broken_fields(uow))


async def broken_fields(uow: UnitOfWork) -> list[NotionField]:
    """What pauses the sync by the last check; empty if it goes on."""
    return list(_problems(await _row(uow), _databases(await uow.settings.row())).values())


async def break_to_tell(uow: UnitOfWork) -> NotionSchemaBreak | None:
    """All that is wrong now, if the owner does not know of some of it."""
    row = await _row(uow)
    problems = _problems(row, _databases(await uow.settings.row()))
    if row is None or set(problems) <= set(row.arguments["told"]):
        return None
    return NotionSchemaBreak(fields=list(problems.values()), keys=list(problems))


async def mark_told(uow: UnitOfWork, keys: list[str]) -> None:
    row = await _row(uow)
    if row is not None:
        row.arguments = {**row.arguments, "told": sorted({*row.arguments["told"], *keys})}
        await uow.session.flush()


async def _row(uow: UnitOfWork) -> PendingAction | None:
    rows = await uow.pending.of_tool(SCHEMA_TOOL)
    return rows[0] if rows else None


def _bases(row: PendingAction | None) -> dict[str, Any]:
    return {} if row is None else dict(row.arguments["bases"])


def _problems(row: PendingAction | None, databases: dict[str, str]) -> dict[str, NotionField]:
    """By a key that tells one problem from another."""
    bases = _bases(row)
    return {
        _problem_key(database_id, each): NotionField(base=TITLES[entity_type], **each)
        for entity_type, database_id in databases.items()
        for each in bases.get(database_id, {}).get("problems", [])
    }


def _problem_key(database_id: str, problem: Mapping[str, Any]) -> str:
    return f"{database_id}|{problem['field']}|{problem['problem']}"


def _ids(base: Mapping[str, Any]) -> dict[str, str]:
    """ID of a field -> the field it was seen right at; an earlier version kept no `ids`."""
    marks: schema.Marks = base.get("fields", {})
    ids: dict[str, str] = base.get("ids", {})
    return {mark[0]: name for name, mark in marks.items() if mark[0]} | ids


def _entry(
    entity_type: str,
    fields: schema.Marks,
    ids: dict[str, str],
    problems: list[dict[str, Any]],
    retyped: set[str],
) -> dict[str, Any]:
    return {
        "entity": entity_type,
        "fields": fields,
        "ids": ids,
        "problems": problems,
        "retyped": sorted(retyped),
    }


def _made_anew(before: list[str | None] | None, mark: list[str | None]) -> bool:
    """Whether the field that is right now is another one than it was."""
    if before is None:
        return False  # seen for the first time
    # A relation that leads elsewhere was moved there by the bot, with new databases.
    return before[0] != mark[0] and before[1] == mark[1]


def _expected(entity_type: str, projects_source: str | None) -> dict[str, dict[str, Any]]:
    if entity_type == "project":
        return projects_schema([])
    fields = tasks_schema([], projects_source or "")
    if projects_source is None:
        del fields[mapping.PROJECTS]
    return fields


def _databases(settings: UserSettings) -> dict[str, str]:
    found = {
        "project": settings.notion_projects_db_id,
        "task": settings.notion_tasks_db_id,
    }
    return {entity_type: database for entity_type, database in found.items() if database}


def _log(user_id: int, message: str, *args: object) -> None:
    # Only the names of our own fields: a new name the owner gave is not logged.
    logger.warning("notion sync " + message, *args, extra={"user_id": user_id, "action": "notion"})
