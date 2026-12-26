"""Reading what was edited in Notion since the last time (F-51, ADR-031).

Notion shows the time of an edit cut to the minute, so every poll asks again about the
last minutes before the previous one; what is applied already no longer differs. The time
of the last sync moves only when every page was handled. No transaction is open while
Notion is asked. Logs carry IDs and names of properties, never the text of a page.
"""

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import NOTION_CLOCK_SKEW_S
from app.db.models import PendingAction, Project, Task, UserSettings
from app.notion import mapping, pages
from app.notion.client import NotionClient, NotionError
from app.notion.connect import projects_schema, tasks_schema
from app.services.clock import Clock
from app.services.dates import user_timezone
from app.services.notion import queued
from app.services.notion.incoming import (
    Changes,
    apply_changes,
    create_from_page,
    project_changes,
    readable,
    task_changes,
)
from app.services.uow import UnitOfWork

# Type of every property a page of ours has; one that is missing means a changed schema.
KINDS = {
    "task": {name: next(iter(config)) for name, config in tasks_schema([], "").items()},
    "project": {name: next(iter(config)) for name, config in projects_schema([]).items()},
}

# A carried out action of this kind says that all pages were read by a version that makes
# tasks of new ones. An earlier version passed them over and moved the time of the sync.
READ_ALL = "notion_read_all"

SourceOf = Callable[[str, str], Awaitable[str]]

logger = logging.getLogger(__name__)


class _Unreadable(Exception):
    """The page lacks a property: the database was changed, not this one page."""


@dataclass
class _Outcome:
    """What came of one page."""

    changed: bool = False  # the record; before applying: whether the page differs from it
    refused: list[str] = field(default_factory=list)  # properties the service did not take


@dataclass
class _Refused:
    """A page some of whose edits were not taken."""

    entity_id: int
    page: pages.Page
    names: list[str]


class NotionReader:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        client: NotionClient,
        *,
        clock: Clock,
        source_of: SourceOf,
        left: Mapping[int, set[str]],
    ) -> None:
        self._session_factory = session_factory
        self._client = client
        self._clock = clock
        self._source_of = source_of
        self._left = left
        self._bot_id: str | None = None  # the author of the bot's own pages

    async def read(self, user_id: int) -> int:
        """Apply the edits of one user's databases; how many records changed."""
        started = self._clock.now()
        async with self._uow(user_id) as uow:
            settings = await uow.settings.row()
            databases = _databases(settings)
            last_sync = settings.notion_last_sync_at
            read_all = await uow.pending.done_before(READ_ALL)
        since = _since(last_sync) if read_all and last_sync is not None else None
        changed = 0
        complete = True
        # Projects first: a task may link to a project that has just been renamed.
        for entity_type, database_id in databases.items():
            source = await self._source_of(database_id, entity_type)
            found = await pages.pages_edited_since(self._client, source, since)
            count, all_handled = await self._take_all(user_id, entity_type, database_id, found)
            changed += count
            complete = complete and all_handled
        if complete:
            async with self._uow(user_id) as uow:
                settings = await uow.settings.lock()
                if _databases(settings) == databases:
                    settings.notion_last_sync_at = started
                    if not read_all:
                        uow.pending.add(
                            PendingAction(
                                user_id=user_id,
                                tool_name=READ_ALL,
                                arguments={},
                                expires_at=started,
                                resolved_at=started,
                            )
                        )
                    await uow.commit()
        return changed

    async def _take_all(
        self, user_id: int, entity_type: str, database_id: str, found: list[pages.Page]
    ) -> tuple[int, bool]:
        """Apply the pages of one query: how many records changed, and whether all is handled."""
        changed: set[int] = set()
        complete = True
        refused: list[_Refused] = []
        for page in found:
            if page.get("in_trash"):
                continue  # deletion is F-52
            try:
                await self._take(user_id, entity_type, database_id, page, changed, refused)
            except _Unreadable as error:
                _warn(user_id, "a %s page lacks a property: %s", entity_type, error)
                complete = False
            except NotionError as error:
                if error.status == 404:
                    continue  # gone since the query
                if error.status != 400:
                    raise
                complete = False
            except Exception as error:  # noqa: BLE001 - the text may quote a task
                _warn(user_id, "a %s page failed: %s", entity_type, type(error).__name__)
                complete = False
        # A project may take the name that another one gave up on a page read after it.
        progress = True
        while refused and progress:
            again, refused, progress = refused, [], False
            for item in again:
                outcome = await self._compare(
                    user_id, entity_type, item.entity_id, database_id, item.page, apply=True
                )
                if outcome.changed:
                    changed.add(item.entity_id)
                    progress = True
                if outcome.refused:
                    refused.append(_Refused(item.entity_id, item.page, outcome.refused))
        for item in refused:
            names = ", ".join(item.names)
            _warn(user_id, "%s %s: not applied: %s", entity_type, item.entity_id, names)
        return len(changed), complete

    def _uow(self, user_id: int) -> UnitOfWork:
        return UnitOfWork(self._session_factory, user_id, origin="notion", clock=self._clock)

    async def _take(
        self,
        user_id: int,
        entity_type: str,
        database_id: str,
        page: pages.Page,
        changed: set[int],
        refused: list[_Refused],
    ) -> None:
        """Apply one page of the query; note the record that changed and what was refused.

        The query may lag behind, so a page that seems to differ is read again by itself,
        with all of its links.
        """
        async with self._uow(user_id) as uow:
            entity_id = await uow.outbox.record_of_page(entity_type, page["id"])
        if entity_id is None:
            # What to do with a page made among the projects is not decided.
            if entity_type == "task":
                created = await self._create(user_id, database_id, page)
                if created is not None:
                    changed.add(created)
            return
        complete = not any(p.get("has_more") for p in page["properties"].values())
        record = (user_id, entity_type, entity_id, database_id)
        if complete and not (await self._compare(*record, page, apply=False)).changed:
            return
        fresh = await pages.read_page(self._client, page["id"])
        if fresh.get("in_trash"):
            return
        outcome = await self._compare(*record, fresh, apply=True)
        if outcome.changed:
            changed.add(entity_id)
        if outcome.refused:
            refused.append(_Refused(entity_id, fresh, outcome.refused))

    async def _create(self, user_id: int, database_id: str, page: pages.Page) -> int | None:
        """The task made of a page of the owner; None if it is not one to be made.

        The page and the task are stored together, so an interrupted attempt leaves nothing
        and a page is never taken twice.
        """
        if await self._made_by_bot(user_id, page):
            return None  # its answer was lost: the queue will find it
        fresh = await pages.read_page(self._client, page["id"])
        if fresh.get("in_trash"):
            return None
        _check_properties("task", fresh)
        async with self._uow(user_id) as uow:
            settings = await uow.settings.lock()
            if _databases(settings).get("task") != database_id:
                return None  # replaced meanwhile
            if await uow.outbox.record_of_page("task", fresh["id"]) is not None:
                return None
            read, skipped = readable(fresh, await self._refs(uow))
            if not read.fields.title.strip():
                return None  # taken once it has a title
            task_id, refused = await create_from_page(uow, fresh["id"], read)
            await uow.commit()
        names = ", ".join(sorted({*skipped, *refused}))
        if task_id is None:
            _warn(user_id, "a new page is no task: %s", names)
        elif names:
            _warn(user_id, "task %s: not applied: %s", task_id, names)
        return task_id

    async def _made_by_bot(self, user_id: int, page: pages.Page) -> bool:
        author = (page.get("created_by") or {}).get("id")
        if author is not None:
            if self._bot_id is None:
                self._bot_id = await pages.bot_id(self._client)
            return bool(author == self._bot_id)
        # Without the author: only the bot fills in «Создана», with the time of its task.
        shown = pages.shown_creation(page)
        if shown is None or shown.tzinfo is None:
            return False
        async with self._uow(user_id) as uow:
            return await uow.tasks.created_in_minute(shown)

    async def _refs(self, uow: UnitOfWork) -> mapping.Refs:
        return mapping.Refs(
            zone=await user_timezone(uow),
            categories={c.id: c.name for c in await uow.categories.list_all()},
            project_pages=await uow.outbox.project_pages(),
        )

    async def _compare(
        self,
        user_id: int,
        entity_type: str,
        entity_id: int,
        database_id: str,
        page: pages.Page,
        *,
        apply: bool,
    ) -> _Outcome:
        """Whether the page differs from the record; with `apply`, what came of applying it."""
        async with self._uow(user_id) as uow:
            # Locked before the record, as a change of the time zone does it.
            settings = await uow.settings.lock()
            if _databases(settings).get(entity_type) != database_id:
                return _Outcome()  # replaced meanwhile
            entity: Task | Project | None = (
                await uow.tasks.get_active(entity_id)  # a deleted task is F-52
                if entity_type == "task"
                else await uow.projects.get(entity_id)
            )
            if entity is None or entity.notion_page_id != page["id"]:
                return _Outcome()
            try:
                changes = await self._differences(uow, entity, page)
            except mapping.MappingError as error:
                name = str(error).split(":")[0]
                _warn(user_id, "%s %s not read: %s", entity_type, entity_id, name)
                return _Outcome()
            if not apply or not changes:
                return _Outcome(changed=bool(changes))
            applied, refused = await apply_changes(uow, entity_type, entity_id, changes)
            await uow.commit()
        return _Outcome(applied, refused)

    async def _differences(
        self, uow: UnitOfWork, entity: Task | Project, page: pages.Page
    ) -> Changes:
        """What the page changes, without the properties the bot has yet to send."""
        entity_type = "task" if isinstance(entity, Task) else "project"
        _check_properties(entity_type, page)
        refs = await self._refs(uow)
        if isinstance(entity, Task):
            project_ids = await uow.tasks.project_ids(entity.id)
            known = mapping.TaskFields.of(entity, project_ids)
            fields = mapping.parse_task_page(page, refs, known).fields
            changes = task_changes(entity, project_ids, refs.project_pages, fields)
        else:
            changes = project_changes(entity, mapping.parse_project_page(page, refs))
        rows = await uow.outbox.rows(entity_type, entity.id)
        logged = await uow.outbox.logged(entity_type, entity.id) if rows else []
        for row in rows:
            for name in queued.unsent(row, rows, logged, self._left):
                changes.pop(name, None)
        return changes


def _check_properties(entity_type: str, page: pages.Page) -> None:
    for name, kind in KINDS[entity_type].items():
        if page["properties"].get(name, {}).get("type") != kind:
            raise _Unreadable(name)


def _databases(settings: UserSettings) -> dict[str, str]:
    found = {
        "project": settings.notion_projects_db_id,
        "task": settings.notion_tasks_db_id,
    }
    return {entity_type: database for entity_type, database in found.items() if database}


def _since(last_sync: datetime) -> datetime:
    moment = last_sync - timedelta(seconds=NOTION_CLOCK_SKEW_S)
    return moment.replace(second=0, microsecond=0)


def _warn(user_id: int, message: str, *args: object) -> None:
    logger.warning("notion poll: " + message, *args, extra={"user_id": user_id, "action": "notion"})
