"""Reading what was edited in Notion since the last time (F-51, ADR-031).

Notion shows the time of an edit cut to the minute, so every poll asks again about the
last minutes before the previous one; what is applied already no longer differs. The time
of the last sync moves only when every page was handled. No transaction is open while
Notion is asked. Logs carry IDs and names of properties, never the text of a page.

F-52: of two changes of one property the later wins (`conflicts.py`), and a task whose page
the owner moved to the trash is archived.
"""

import logging
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import BULK_CONFIRM_THRESHOLD, NOTION_CLOCK_SKEW_S
from app.db.models import PendingAction, Project, Task, UserSettings
from app.notion import mapping, pages
from app.notion.client import NotionClient, NotionError
from app.notion.connect import projects_schema, tasks_schema
from app.services.clock import Clock
from app.services.dates import user_timezone
from app.services.notion import deletions, queued
from app.services.notion.conflicts import edited_since, owner_wins, projects_had, written_anew
from app.services.notion.incoming import (
    Changes,
    apply_changes,
    archive_from_page,
    create_from_page,
    create_project_from_page,
    project_changes,
    readable,
    restore_from_page,
    task_changes,
)
from app.services.notion.schema import SchemaBroken
from app.services.uow import UnitOfWork

# Type of every property a page of ours has; one that is missing means a changed schema.
KINDS = {
    "task": {name: next(iter(config)) for name, config in tasks_schema([], "").items()},
    "project": {name: next(iter(config)) for name, config in projects_schema([]).items()},
}

# A carried out action of this kind says that all pages were read by a version that makes
# tasks and projects of new ones. An earlier version passed them over and moved the time of
# the sync. A new project removes it: pages of tasks may have linked to its page before.
READ_ALL = "notion_read_all_pages"

SourceOf = Callable[[str, str], Awaitable[str]]
# Of a user's fields, or of those of one type of record; whether the sync is paused.
Check = Callable[..., Awaitable[bool]]

logger = logging.getLogger(__name__)


class _Unreadable(Exception):
    """The page lacks a property: the database was changed, not this one page."""


@dataclass
class _Outcome:
    """What came of one page."""

    changed: bool = False  # the record; before applying: whether the page differs from it
    refused: list[str] = field(default_factory=list)  # properties the service did not take
    unknown: list[str] = field(default_factory=list)  # properties with values not understood
    compared: bool = True  # False if the page could not be read


@dataclass
class Settled:
    """What the page was found to be before a change is sent to it."""

    deleted: bool = False  # the owner moved it to the trash and the task is archived now
    read: bool = False  # the page can be written, and what the owner did to it is taken
    unknown: list[str] = field(default_factory=list)  # properties with values not understood


@dataclass
class _Refused:
    """A page some of whose edits were not taken."""

    entity_id: int
    page: pages.Page
    names: list[str]
    gone: set[int]


class NotionReader:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        client: NotionClient,
        *,
        clock: Clock,
        source_of: SourceOf,
        left: Mapping[int, set[str]],
        check: Check,
    ) -> None:
        self._session_factory = session_factory
        self._client = client
        self._clock = clock
        self._source_of = source_of
        self._left = left
        self._check = check  # of the fields of the databases (F-53)
        self._bot_id: str | None = None  # the author of the bot's own pages

    async def read(self, user_id: int) -> int:
        """Apply the edits of one user's databases; how many records changed.

        Nothing is read while the fields of a database are changed (F-53).
        """
        carried_out = await self.carry_out(user_id)
        if await self._check(user_id):
            return carried_out
        started = self._clock.now()
        async with self._uow(user_id) as uow:
            settings = await uow.settings.row()
            databases = _databases(settings)
            last_sync = settings.notion_last_sync_at
        read_all = False
        changed = carried_out
        complete = True
        # Projects first: a task may link to a project that has just been renamed.
        for entity_type, database_id in databases.items():
            async with self._uow(user_id) as uow:
                read_all = await uow.pending.done_before(READ_ALL)
            since = _since(last_sync) if read_all and last_sync is not None else None
            try:
                source = await self._source_of(database_id, entity_type)
                found = await pages.pages_edited_since(self._client, source, since)
                count, all_handled = await self._take_all(user_id, entity_type, database_id, found)
                changed += count
                if entity_type == "task":
                    changed += await self._follow_trash(user_id, database_id, source)
            except SchemaBroken:
                return changed  # changed since the look above
            except NotionError as error:
                if error.status != 404:
                    raise
                # The other database is read all the same; this one is asked again.
                _warn(user_id, "the %s database is not found", entity_type)
                all_handled = False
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
        nameless: list[pages.Page] = []  # new projects whose names are taken
        for page in found:
            if page.get("in_trash"):
                continue  # seen by `_follow_trash`
            try:
                await self._take(
                    user_id, entity_type, database_id, page, changed, refused, nameless
                )
            except SchemaBroken:
                raise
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
                    user_id,
                    entity_type,
                    item.entity_id,
                    database_id,
                    item.page,
                    apply=True,
                    gone=item.gone,
                )
                if outcome.changed:
                    changed.add(item.entity_id)
                    progress = True
                if outcome.refused:
                    refused.append(_Refused(item.entity_id, item.page, outcome.refused, item.gone))
        for page in nameless:
            try:
                created, taken = await self._store_project(user_id, database_id, page)
            except Exception as error:  # noqa: BLE001 - the text may quote a project
                _warn(user_id, "a new page failed: %s", type(error).__name__)
                complete = False
                continue
            if created is not None:
                changed.add(created)
            else:
                _warn(user_id, "a new page is no project: %s", ", ".join(taken))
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
        nameless: list[pages.Page],
    ) -> None:
        """Apply one page of the query; note the record that changed and what was refused.

        The query may lag behind, so a page that seems to differ is read again by itself,
        with all of its links.
        """
        async with self._uow(user_id) as uow:
            entity_id = await uow.outbox.record_of_page(entity_type, page["id"])
        if entity_id is None:
            if entity_type == "task":
                created = await self._create(user_id, database_id, page)
            else:
                created = await self._create_project(user_id, database_id, page, nameless)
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
        gone = await self._gone_projects(user_id, entity_type, entity_id, fresh)
        outcome = await self._apply(*record, fresh, gone)
        if outcome.changed:
            changed.add(entity_id)
        if outcome.refused:
            refused.append(_Refused(entity_id, fresh, outcome.refused, gone))

    async def settle(
        self, user_id: int, entity_type: str, entity_id: int, database_id: str, page_id: str
    ) -> Settled:
        """Before an old change is sent: take what the owner did to the page since.

        A page that cannot be read is left to the sending, which says why.
        """
        try:
            page = await pages.read_page(self._client, page_id)
        except NotionError as error:
            if error.status not in (400, 404):
                raise
            return Settled()
        if page.get("in_trash"):
            return Settled(
                deleted=entity_type == "task"
                and await self._deleted_with_others(user_id, database_id, entity_id, page_id)
            )
        try:
            gone = await self._gone_projects(user_id, entity_type, entity_id, page)
            outcome = await self._apply(user_id, entity_type, entity_id, database_id, page, gone)
        except _Unreadable as error:
            _warn(user_id, "a %s page lacks a property: %s", entity_type, error)
            # Nothing may be sent over edits that cannot be read.
            if await self._check(user_id, entity_type):
                raise SchemaBroken from None
            return Settled()
        except (KeyError, TypeError, ValueError) as error:  # a page of an unexpected shape
            _warn(user_id, "%s %s not read: %s", entity_type, entity_id, type(error).__name__)
            return Settled()
        if outcome.refused:
            names = ", ".join(outcome.refused)
            _warn(user_id, "%s %s: not applied: %s", entity_type, entity_id, names)
        return Settled(read=outcome.compared, unknown=outcome.unknown)

    async def _follow_trash(self, user_id: int, database_id: str, source: str) -> int:
        """Archive the tasks whose pages the owner moved to the trash and bring back those
        whose pages were taken out of it; how many.

        Notion leaves a page in the trash out of every query, so the tasks whose pages are not
        shown are asked about one by one. Only a page that says it is in the trash counts: one that
        is not found may as well be out of the bot's reach. Nothing is archived when the
        whole database is in the trash.
        """
        present = await pages.present_pages(self._client, source)
        if present is None:
            return 0
        shown = {_key(page) for page in present}
        async with self._uow(user_id) as uow:
            returned = {
                task_id: page_id
                for task_id, page_id in (await uow.outbox.task_pages(archived=True)).items()
                if _key(page_id) in shown and await self._was_trashed(uow, task_id)
            }
        restored = 0
        for task_id, page_id in returned.items():
            # The query may be behind and show a page that has just been moved.
            if await pages.is_gone(self._client, page_id) is False:
                restored += await self.bring_back(user_id, database_id, task_id, page_id)
        return restored + await self._archive_deleted(user_id, database_id, shown)

    async def _archive_deleted(self, user_id: int, database_id: str, shown: set[str]) -> int:
        """Archive the tasks whose pages are in the trash; how many.

        If they are many, the owner is asked first (`deletions.py`). While the question is
        open nothing is archived, or a deletion of many would pass in parts.
        """
        async with self._uow(user_id) as uow:
            task_pages = await uow.outbox.task_pages()
            returned = {page_id for page_id in task_pages.values() if _key(page_id) in shown}
            await deletions.forget_returned(uow, database_id, returned)
            waiting = await deletions.is_open(uow, database_id)
            undecided = await deletions.undecided(uow, database_id)
            kept = await deletions.declined_pages(uow, database_id)
            missing = {
                task_id: page_id
                for task_id, page_id in task_pages.items()
                if page_id not in returned | kept and not await self._moving(uow, task_id)
            }
            await uow.commit()
        if waiting:
            return 0
        trashed = {
            task_id: page_id
            for task_id, page_id in missing.items()
            if await pages.is_gone(self._client, page_id)
        }
        ask = len(trashed) > BULK_CONFIRM_THRESHOLD or not undecided.isdisjoint(trashed)
        if ask or undecided:
            async with self._uow(user_id) as uow:
                settings = await uow.settings.lock()
                if _databases(settings).get("task") != database_id:
                    return 0  # replaced meanwhile
                await deletions.replace_question(uow, database_id, trashed if ask else {})
                await uow.commit()
        if ask or not trashed or await pages.database_gone(self._client, database_id):
            return 0
        archived = 0
        for task_id, page_id in trashed.items():
            archived += await self._archive(user_id, database_id, task_id, page_id)
        return archived

    async def _deleted_with_others(
        self, user_id: int, database_id: str, task_id: int, page_id: str
    ) -> bool:
        """The page of the task is in the trash: whether the task is archived now.

        Not by itself: how many pages are there decides whether the owner is asked.
        """
        async with self._uow(user_id) as uow:
            if await deletions.is_open(
                uow, database_id
            ) or page_id in await deletions.declined_pages(uow, database_id):
                return False
        try:
            source = await self._source_of(database_id, "task")
            present = await pages.present_pages(self._client, source)
        except NotionError as error:
            if error.status != 404:
                raise
            return False
        if present is not None:
            await self._archive_deleted(user_id, database_id, {_key(page) for page in present})
        async with self._uow(user_id) as uow:
            task = await uow.tasks.get(task_id)
            return task is None or task.archived_at is not None

    async def carry_out(self, user_id: int) -> int:
        """Archive the tasks the owner agreed to delete; how many.

        Only those whose pages are still in the trash. After a failure it goes on from there.
        """
        async with self._uow(user_id) as uow:
            database_id = _databases(await uow.settings.row()).get("task")
            if database_id is None:
                return 0
            questions, agreed = await deletions.confirmed(uow, database_id)
        if not questions:
            return 0
        archived = 0
        for task_id, page_id in agreed.items():
            if await pages.is_gone(self._client, page_id):
                archived += await self._archive(user_id, database_id, task_id, page_id)
        async with self._uow(user_id) as uow:
            await deletions.close(uow, questions)
            await uow.commit()
        return archived

    async def bring_back(
        self, user_id: int, database_id: str, task_id: int, page_id: str, *, lost: bool = False
    ) -> bool:
        """Return the deleted task whose page the owner took out of the trash.

        Only if the page is known to have been there: pages of tasks deleted long ago were
        never moved. `lost` says that it was moved although the answer did not come.
        """
        async with self._uow(user_id) as uow:
            settings = await uow.settings.lock()
            if _databases(settings).get("task") != database_id:
                return False  # replaced meanwhile
            task = await uow.tasks.get(task_id)
            if task is None or task.archived_at is None or task.notion_page_id != page_id:
                return False
            deletion = queued.deletion(await uow.outbox.logged("task", task_id))
            if deletion is None or not (lost or queued.was_trashed(deletion)):
                return False
            await restore_from_page(uow, task, deletion)
            await uow.commit()
        # What was edited on the page meanwhile.
        await self.settle(user_id, "task", task_id, database_id, page_id)
        return True

    async def _archive(self, user_id: int, database_id: str, task_id: int, page_id: str) -> bool:
        async with self._uow(user_id) as uow:
            settings = await uow.settings.lock()
            if _databases(settings).get("task") != database_id:
                return False  # replaced meanwhile
            task = await uow.tasks.get_active(task_id)
            if task is None or task.notion_page_id != page_id or await self._moving(uow, task_id):
                return False
            await archive_from_page(uow, task, self._left)
            await uow.commit()
        return True

    async def _was_trashed(self, uow: UnitOfWork, task_id: int) -> bool:
        return queued.was_trashed(queued.deletion(await uow.outbox.logged("task", task_id)))

    async def _moving(self, uow: UnitOfWork, task_id: int) -> bool:
        """Whether the bot has yet to move the page of the task to the trash or back."""
        rows = await uow.outbox.rows("task", task_id)
        logged = await uow.outbox.logged("task", task_id) if rows else []
        return any(queued.TRASH in queued.unsent(row, rows, logged, self._left) for row in rows)

    async def _gone_projects(
        self, user_id: int, entity_type: str, entity_id: int, page: pages.Page
    ) -> set[int]:
        """Projects of the task whose link vanished because their page is in the trash.

        Notion drops links to such a page; that is not the owner taking the project off. So
        it is with the projects the task had before a change that is still to be sent.
        """
        if entity_type != "task":
            return set()
        links = page["properties"].get(mapping.PROJECTS, {}).get("relation")
        if links is None:
            return set()
        linked = {_key(link["id"]) for link in links}
        async with self._uow(user_id) as uow:
            settings = await uow.settings.row()
            database_id = _databases(settings).get("project")
            project_pages = await uow.outbox.project_pages()
            rows = await uow.outbox.rows(entity_type, entity_id)
            logged = await uow.outbox.logged(entity_type, entity_id) if rows else []
            had = projects_had(rows, logged, self._left)
            unlinked = {
                project_id: project_pages[project_id]
                for project_id in sorted({*await uow.tasks.project_ids(entity_id), *had})
                if project_id in project_pages and _key(project_pages[project_id]) not in linked
            }
        if not unlinked or database_id is None:
            return set()
        if await pages.database_gone(self._client, database_id):
            return set(unlinked)
        return {
            project_id
            for project_id, page_id in unlinked.items()
            # Not found: as good as in the trash.
            if await pages.is_gone(self._client, page_id) is not False
        }

    async def _create(self, user_id: int, database_id: str, page: pages.Page) -> int | None:
        """The task made of a page of the owner; None if it is not one to be made.

        The page and the task are stored together, so an interrupted attempt leaves nothing
        and a page is never taken twice.
        """
        fresh = await self._new_page(user_id, "task", page)
        if fresh is None:
            return None
        async with self._uow(user_id) as uow:
            settings = await uow.settings.lock()
            if _databases(settings).get("task") != database_id:
                return None  # replaced meanwhile
            if await uow.outbox.record_of_page("task", fresh["id"]) is not None:
                return None
            refs = await self._refs(uow)
            read, skipped = readable(fresh, partial(mapping.parse_task_page, refs=refs))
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

    async def _create_project(
        self, user_id: int, database_id: str, page: pages.Page, nameless: list[pages.Page]
    ) -> int | None:
        """The project made of a page of the owner; None if it is not one to be made now."""
        fresh = await self._new_page(user_id, "project", page)
        if fresh is None:
            return None
        project_id, refused = await self._store_project(user_id, database_id, fresh)
        if project_id is None and refused:
            nameless.append(fresh)
        return project_id

    async def _store_project(
        self, user_id: int, database_id: str, page: pages.Page
    ) -> tuple[int | None, list[str]]:
        """Create the project; its ID, or else what of the page does not let it be created.

        The page and the project are stored together, as for a task.
        """
        async with self._uow(user_id) as uow:
            settings = await uow.settings.lock()
            if _databases(settings).get("project") != database_id:
                return None, []  # replaced meanwhile
            if await uow.outbox.record_of_page("project", page["id"]) is not None:
                return None, []
            refs = await self._refs(uow)
            fields, skipped = readable(page, partial(mapping.parse_project_page, refs=refs))
            if not fields.name.strip():
                return None, []  # taken once it has a name
            created_at = datetime.fromisoformat(page["created_time"])
            project_id, refused = await create_project_from_page(
                uow, page["id"], fields, created_at
            )
            names = sorted({*skipped, *refused})
            if project_id is None:
                return None, names
            await uow.pending.forget(READ_ALL)
            await uow.commit()
        if names:
            _warn(user_id, "project %s: not applied: %s", project_id, ", ".join(names))
        return project_id, names

    async def _new_page(
        self, user_id: int, entity_type: str, page: pages.Page
    ) -> pages.Page | None:
        """The page read by itself; None if it is the bot's own or in the trash."""
        if await self._made_by_bot(user_id, entity_type, page):
            return None  # its answer was lost: the queue will find it
        fresh = await pages.read_page(self._client, page["id"])
        if fresh.get("in_trash"):
            return None
        _check_properties(entity_type, fresh)
        return fresh

    async def _made_by_bot(self, user_id: int, entity_type: str, page: pages.Page) -> bool:
        author = (page.get("created_by") or {}).get("id")
        if author is not None:
            return await self.is_bot(author)
        if entity_type == "project":
            # Nothing else tells whose page it is, so it waits for the bot to find its own.
            async with self._uow(user_id) as uow:
                return await uow.outbox.project_page_may_exist()
        # Without the author: only the bot fills in «Создана», with the time of its task.
        shown = pages.shown_creation(page)
        if shown is None or shown.tzinfo is None:
            return False
        async with self._uow(user_id) as uow:
            return await uow.tasks.created_in_minute(shown)

    async def is_bot(self, notion_user_id: str) -> bool:
        if self._bot_id is None:
            self._bot_id = await pages.bot_id(self._client)
        return notion_user_id == self._bot_id

    async def _refs(self, uow: UnitOfWork) -> mapping.Refs:
        return mapping.Refs(
            zone=await user_timezone(uow),
            categories={c.id: c.name for c in await uow.categories.list_all()},
            project_pages=await uow.outbox.project_pages(),
        )

    async def _apply(
        self,
        user_id: int,
        entity_type: str,
        entity_id: int,
        database_id: str,
        page: pages.Page,
        gone: set[int],
    ) -> _Outcome:
        """Apply what the page read just now changes.

        First the fields are looked at once more: if one was made anew or took the name of
        another since the last look, the page does not show what the owner wants of the record.
        """
        record = (user_id, entity_type, entity_id, database_id)
        outcome = await self._compare(*record, page, apply=False, gone=gone)
        if not outcome.changed:
            return outcome
        if await self._check(user_id, entity_type):
            raise SchemaBroken
        return await self._compare(*record, page, apply=True, gone=gone)

    async def _compare(
        self,
        user_id: int,
        entity_type: str,
        entity_id: int,
        database_id: str,
        page: pages.Page,
        *,
        apply: bool,
        gone: set[int] | None = None,
    ) -> _Outcome:
        """Whether the page differs from the record; with `apply`, what came of applying it."""
        async with self._uow(user_id) as uow:
            # Locked before the record, as a change of the time zone does it.
            settings = await uow.settings.lock()
            if _databases(settings).get(entity_type) != database_id:
                return _Outcome()  # replaced meanwhile
            entity: Task | Project | None = (
                await uow.tasks.get_active(entity_id)  # a deleted task is left alone
                if entity_type == "task"
                else await uow.projects.get(entity_id)
            )
            if entity is None or entity.notion_page_id != page["id"]:
                return _Outcome()
            try:
                changes, skipped = await self._differences(uow, entity, page, gone or set())
            except mapping.MappingError as error:
                name = str(error).split(":")[0]
                _warn(user_id, "%s %s not read: %s", entity_type, entity_id, name)
                return _Outcome(compared=False)
            if skipped and (apply or not changes):  # not twice for one page
                names = ", ".join(skipped)
                _warn(user_id, "%s %s: not read: %s", entity_type, entity_id, names)
            if not apply or not changes:
                return _Outcome(changed=bool(changes), unknown=skipped)
            applied, refused = await apply_changes(uow, entity_type, entity_id, changes)
            await uow.commit()
        return _Outcome(applied, refused, skipped)

    async def _differences(
        self, uow: UnitOfWork, entity: Task | Project, page: pages.Page, gone: set[int]
    ) -> tuple[Changes, list[str]]:
        """What the page changes, without the properties where the bot's unsent value wins,
        and the properties that cannot be read: the record keeps what it has there.

        `gone` are projects whose link the page cannot show.
        """
        entity_type = "task" if isinstance(entity, Task) else "project"
        _check_properties(entity_type, page)
        refs = await self._refs(uow)
        linkable = {key: value for key, value in refs.project_pages.items() if key not in gone}
        if isinstance(entity, Task):
            project_ids = await uow.tasks.project_ids(entity.id)
            known = mapping.TaskFields.of(entity, project_ids)
            read, skipped = readable(page, partial(mapping.parse_task_page, refs=refs, known=known))
            changes = task_changes(entity, project_ids, linkable, read.fields)
            links = read.fields.project_ids
        else:
            fields, skipped = readable(page, partial(mapping.parse_project_page, refs=refs))
            changes = project_changes(entity, fields)
            links = ()
        for name in skipped:
            changes.pop(name, None)
        rows = await uow.outbox.rows(entity_type, entity.id)
        logged = await uow.outbox.logged(entity_type, entity.id) if rows else []
        edited = page.get("last_edited_time")
        edited_at = datetime.fromisoformat(edited) if edited else None
        refilling = {queued.refilled(row): queued.stale_since(row) for row in rows}
        # What is not understood stays on the page, unless it is an old value.
        old = {
            name
            for name, stale in refilling.items()
            if stale is not None and not edited_since(stale, edited_at)
        }
        skipped = [name for name in skipped if name not in old]
        for name in {name for row in rows for name in queued.unsent(row, rows, logged, self._left)}:
            if name not in changes:
                continue
            # A field that may have been made anew: only what is written in it counts, and if
            # it holds old values, only what is written in it now.
            stale = refilling.get(name)
            if name in refilling and _empty(name, changes[name], links):
                taken = False
            elif stale is not None:
                taken = written_anew(
                    name, changes[name], edited_at, stale, rows, logged, self._left, linkable
                )
            elif name in refilling and not queued.behind(name, rows, logged, self._left):
                taken = True
            else:
                taken = owner_wins(
                    name, changes[name], edited_at, rows, logged, self._left, linkable
                )
            if not taken:
                del changes[name]
        return changes, skipped


def _empty(name: str, values: Mapping[str, Any], links: Collection[int]) -> bool:
    """Whether the page says nothing in this property; `links` are the known ones it shows."""
    if name == mapping.PROJECTS:
        return not links
    return next(iter(values.values())) in (None, [])  # the first column says it all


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


def _key(page_id: str) -> str:
    """Notion writes the same ID with or without dashes."""
    return page_id.replace("-", "").lower()


def _since(last_sync: datetime) -> datetime:
    moment = last_sync - timedelta(seconds=NOTION_CLOCK_SKEW_S)
    return moment.replace(second=0, microsecond=0)


def _warn(user_id: int, message: str, *args: object) -> None:
    logger.warning("notion poll: " + message, *args, extra={"user_id": user_id, "action": "notion"})
