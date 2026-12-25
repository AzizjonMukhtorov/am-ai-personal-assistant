"""From `notion_outbox` to the owner's Notion (F-50, ADR-030).

A queued row only says that a record changed. What is sent is the record as it is now:
all of it for a new page, and for an existing one the properties that the logged changes
behind its rows touched. All rows of one record are sent together, so a later change
never overtakes an earlier one.

No transaction is open while Notion is asked. An attempt is stored before the first
request, so that after a restart or a lost answer the page that may already exist is
looked for before one is created. Logs and `last_error` carry no task text.
"""

import asyncio
import logging
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import (
    NOTION_QUEUE_IDLE_S,
    NOTION_REQUEST_INTERVAL_S,
    NOTION_RETRY_FIRST_S,
    NOTION_RETRY_MAX_S,
)
from app.db.models import ActionLog, Project, Task
from app.notion import mapping, pages
from app.notion.client import NotionClient, NotionError, Sleep
from app.notion.connect import data_source
from app.services.clock import Clock, SystemClock
from app.services.dates import user_timezone
from app.services.notion.repository import due_entities
from app.services.uow import UnitOfWork

# Column of the logged snapshot -> property of the page. «Создана» is only ever created.
TASK_PROPERTIES = {
    "title": mapping.TITLE,
    "description": mapping.DESCRIPTION,
    "status": mapping.STATUS,
    "priority": mapping.PRIORITY,
    "kind": mapping.KIND,
    "category_id": mapping.CATEGORY,
    "project_ids": mapping.PROJECTS,
    "due_at": mapping.DUE,
    "due_has_time": mapping.DUE,
    "source": mapping.SOURCE,
    "completed_at": mapping.COMPLETED,
}
PROJECT_PROPERTIES = {
    "name": mapping.TITLE,
    "aliases": mapping.ALIASES,
    "default_category_id": mapping.CATEGORY,
    "status": mapping.STATUS,
    "description": mapping.DESCRIPTION,
}
# A field that tells the data source of each database apart (the owner may add others).
SOURCE_FIELDS: dict[str, dict[str, dict[str, Any]]] = {
    "task": {mapping.DUE: {"date": {}}},
    "project": {mapping.ALIASES: {"rich_text": {}}},
}
# Notion's clock and ours may differ.
CLOCK_SKEW = timedelta(minutes=5)

logger = logging.getLogger(__name__)


class _NotDue(Exception):
    """A project the task needs has failed and waits for its next attempt."""


@dataclass
class _Job:
    """One record with its queued changes, as read before asking Notion."""

    user_id: int
    entity_type: str
    entity_id: int
    database_id: str
    zone: ZoneInfo
    categories: dict[int, str]
    entity: Task | Project
    project_ids: list[int] = field(default_factory=list)
    row_ids: list[int] = field(default_factory=list)
    attempts: int = 0  # before this one
    queued_at: datetime | None = None
    changed: set[str] = field(default_factory=set)  # property names
    titles: set[str] = field(default_factory=set)  # every title the record has had


class NotionSync:
    """The worker; one per process, so that requests go one at a time."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        client: NotionClient,
        *,
        clock: Clock | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._session_factory = session_factory
        self._client = client.paced(self._pace)
        self._clock: Clock = clock or SystemClock()
        self._sleep = sleep
        self._requested_at: datetime | None = None
        self._paused_until: datetime | None = None
        self._outages = 0  # in a row
        self._sources: dict[str, str] = {}  # database ID -> data source ID

    async def run(self) -> None:
        """Send what is queued until cancelled; no failure ends it."""
        while True:
            try:
                await self.run_once()
            except Exception as error:  # noqa: BLE001 - the text may quote a task
                logger.error(
                    "notion queue failed: %s", type(error).__name__, extra={"action": "notion"}
                )
            await self._sleep(NOTION_QUEUE_IDLE_S)

    async def run_once(self) -> int:
        """Send every record that is due; how many were sent.

        A record that cannot be sent is put off and the next one is taken. When Notion itself
        does not serve, the whole queue waits, longer after every failure in a row.
        """
        now = self._clock.now()
        if self._paused_until is not None and now < self._paused_until:
            return 0
        async with self._session_factory() as session:
            due = await due_entities(session, now)
        sent = 0
        for user_id, entity_type, entity_id in due:
            try:
                await self._send(user_id, entity_type, entity_id)
            except _NotDue:
                continue
            except Exception as error:  # noqa: BLE001 - noted by `_send`
                if _outage(error):
                    self._outages += 1
                    self._paused_until = self._clock.now() + _delay(self._outages)
                    break
            else:
                self._outages = 0
                sent += 1
        return sent

    def _uow(self, user_id: int) -> UnitOfWork:
        return UnitOfWork(self._session_factory, user_id, origin="notion", clock=self._clock)

    async def _pace(self) -> None:
        if self._requested_at is not None:
            passed = (self._clock.now() - self._requested_at).total_seconds()
            wait = min(NOTION_REQUEST_INTERVAL_S - passed, NOTION_REQUEST_INTERVAL_S)
            if wait > 0:
                await self._sleep(wait)
        self._requested_at = self._clock.now()

    async def _send(self, user_id: int, entity_type: str, entity_id: int) -> None:
        """Send one record; a failure puts its rows off and is raised."""
        job = await self._load(user_id, entity_type, entity_id)
        if job is None:
            return
        try:
            page_id = await self._deliver(job)
        except Exception as error:
            await self._note_failure(job, error)
            raise
        async with self._uow(user_id) as uow:
            if page_id is not None:
                await uow.outbox.set_page(entity_type, entity_id, page_id)
            await uow.outbox.delete(job.row_ids)
            await uow.commit()

    async def _load(self, user_id: int, entity_type: str, entity_id: int) -> _Job | None:
        """Read the record and store that it is being tried; None if there is nothing to do.

        A project is also sent without queued rows, when a task needs its page.
        """
        async with self._uow(user_id) as uow:
            rows = await uow.outbox.rows(entity_type, entity_id)
            ids = [row.id for row in rows]
            if rows and rows[0].next_attempt_at > self._clock.now():
                raise _NotDue
            settings = await uow.settings.row()
            database_id = (
                settings.notion_tasks_db_id
                if entity_type == "task"
                else settings.notion_projects_db_id
            )
            entity: Task | Project | None = (
                await uow.tasks.get(entity_id)
                if entity_type == "task"
                else await uow.projects.get(entity_id)
            )
            if entity is None:  # removed for good: nothing is left to show
                await uow.outbox.delete(ids)
                await uow.commit()
                return None
            if database_id is None:
                return None
            job = _Job(
                user_id=user_id,
                entity_type=entity_type,
                entity_id=entity_id,
                database_id=database_id,
                zone=await user_timezone(uow),
                categories={c.id: c.name for c in await uow.categories.list_all()},
                entity=entity,
                row_ids=ids,
                # Without rows it is unknown whether a page was asked for: look for it.
                attempts=rows[0].attempts if rows else 1,
                queued_at=rows[0].created_at if rows else entity.created_at,
            )
            if entity_type == "task":
                job.project_ids = await uow.tasks.project_ids(entity_id)
            logged = await uow.outbox.logged(entity_type, entity_id)
            queued = {row.created_at for row in rows}
            names = TASK_PROPERTIES if entity_type == "task" else PROJECT_PROPERTIES
            job.changed = _changed([log for log in logged if log.created_at in queued], names)
            title = "title" if entity_type == "task" else "name"
            job.titles = {log.after[title] for log in logged if log.after}
            job.titles.add(entity.title if isinstance(entity, Task) else entity.name)
            await uow.outbox.postpone(ids, attempts=job.attempts + 1)
            await uow.commit()
        return job

    async def _note_failure(self, job: _Job, error: Exception) -> None:
        # Only our own messages are known to quote nothing of a task.
        if isinstance(error, mapping.MappingError | NotionError):
            reason = str(error)
        elif isinstance(error, _NotDue):
            reason = "waiting for a project"
        else:
            reason = type(error).__name__
        logger.warning(
            "notion queue: %s %s not sent: %s",
            job.entity_type,
            job.entity_id,
            reason,
            extra={"user_id": job.user_id, "action": "notion"},
        )
        attempts = job.attempts + 1
        async with self._uow(job.user_id) as uow:
            await uow.outbox.postpone(
                job.row_ids,
                attempts=attempts,
                next_attempt_at=self._clock.now() + _delay(attempts),
                error=reason,
            )
            await uow.commit()

    async def _deliver(self, job: _Job) -> str | None:
        """Bring the page up to date; the ID of a page that has just become the record's.

        A deleted task gets no page. What happens to the one it has is F-52.
        """
        deleted = isinstance(job.entity, Task) and job.entity.archived_at is not None
        page_id = job.entity.notion_page_id
        new_page = None
        if page_id is None:
            if job.attempts:
                page_id = new_page = await self._find(job)
            if page_id is None:
                if deleted:
                    return None
                names = TASK_PROPERTIES if job.entity_type == "task" else PROJECT_PROPERTIES
                wanted = set(names.values())
                if job.entity_type == "task":
                    wanted.add(mapping.CREATED)
                properties = await self._properties(job, wanted)
                source = await self._source(job)
                return await pages.create_page(self._client, source, properties)
        if job.changed:
            properties = await self._properties(job, job.changed)
            if job.entity_type == "task" and mapping.PROJECTS in job.changed:
                await self._keep_unknown_links(job.user_id, page_id, properties)
            await pages.update_page(self._client, page_id, properties)
        return new_page

    async def _properties(self, job: _Job, wanted: set[str]) -> dict[str, Any]:
        """The wanted properties of the record. The others are emptied before conversion,
        so that a value that cannot be carried over blocks only its own changes.
        """
        refs = mapping.Refs(zone=job.zone, categories=job.categories, project_pages={})
        if isinstance(job.entity, Project):
            project = mapping.ProjectFields.of(job.entity)
            project = replace(
                project,
                name=project.name if mapping.TITLE in wanted else "",
                aliases=project.aliases if mapping.ALIASES in wanted else (),
                default_category_id=(
                    project.default_category_id if mapping.CATEGORY in wanted else None
                ),
                status=project.status if mapping.STATUS in wanted else None,
                description=project.description if mapping.DESCRIPTION in wanted else None,
            )
            properties = mapping.project_properties(project, refs)
        else:
            if mapping.PROJECTS in wanted:
                refs = replace(refs, project_pages=await self._project_pages(job))
            task = mapping.TaskFields.of(job.entity, job.project_ids)
            task = replace(
                task,
                title=task.title if mapping.TITLE in wanted else "",
                description=task.description if mapping.DESCRIPTION in wanted else None,
                status=task.status if mapping.STATUS in wanted else None,
                priority=task.priority if mapping.PRIORITY in wanted else None,
                kind=task.kind if mapping.KIND in wanted else None,
                category_id=task.category_id if mapping.CATEGORY in wanted else None,
                project_ids=task.project_ids if mapping.PROJECTS in wanted else (),
                due_at=task.due_at if mapping.DUE in wanted else None,
                source=task.source if mapping.SOURCE in wanted else None,
                completed_at=task.completed_at if mapping.COMPLETED in wanted else None,
                created_at=task.created_at if mapping.CREATED in wanted else None,
            )
            properties = mapping.task_properties(task, refs)
        return {name: value for name, value in properties.items() if name in wanted}

    async def _project_pages(self, job: _Job) -> dict[int, str]:
        """Pages of the user's projects, after creating those the task still lacks."""
        async with self._uow(job.user_id) as uow:
            known = await uow.outbox.project_pages()
        missing = [project_id for project_id in job.project_ids if project_id not in known]
        if not missing:
            return known
        for project_id in missing:
            await self._send(job.user_id, "project", project_id)
        async with self._uow(job.user_id) as uow:
            return await uow.outbox.project_pages()

    async def _keep_unknown_links(
        self, user_id: int, page_id: str, properties: dict[str, Any]
    ) -> None:
        """Add the links of the page that are no project of ours to the ones to be written."""
        linked = await pages.linked_pages(self._client, page_id)
        async with self._uow(user_id) as uow:
            ours = {_key(page) for page in (await uow.outbox.project_pages()).values()}
        links = properties[mapping.PROJECTS]["relation"]
        links += [{"id": page} for page in linked if _key(page) not in ours]
        if len(links) > mapping.RELATION_MAX:
            raise mapping.MappingError(
                f"{mapping.PROJECTS}: more than {mapping.RELATION_MAX} links"
            )

    async def _source(self, job: _Job) -> str:
        if job.database_id not in self._sources:
            source = await data_source(
                self._client, job.database_id, SOURCE_FIELDS[job.entity_type]
            )
            self._sources[job.database_id] = str(source["id"])
        return self._sources[job.database_id]

    async def _find(self, job: _Job) -> str | None:
        """The page an earlier attempt created and could not record.

        It was made after the change was queued, belongs to no other record and shows a title
        the record has had; a task's page also shows the minute the task was created.
        """
        assert job.queued_at is not None
        source = await self._source(job)
        found = await pages.pages_created_since(self._client, source, job.queued_at - CLOCK_SKEW)
        async with self._uow(job.user_id) as uow:
            taken = {_key(page) for page in await uow.outbox.taken_pages(job.entity_type)}
        candidates = []
        for page in found:
            if _key(page["id"]) in taken or pages.page_title(page) not in job.titles:
                continue
            if isinstance(job.entity, Task):
                shown = pages.shown_creation(page)
                if shown is None or _minute(shown) != _minute(job.entity.created_at):
                    continue
            candidates.append(page)
        current = job.entity.title if isinstance(job.entity, Task) else job.entity.name
        candidates.sort(key=lambda page: pages.page_title(page) != current)
        return str(candidates[0]["id"]) if candidates else None


def _changed(logged: list[ActionLog], names: dict[str, str]) -> set[str]:
    """Properties that the logged changes touched; a creation touched all."""
    changed: set[str] = set()
    for log in logged:
        before, after = log.before, log.after or {}
        changed |= {
            name
            for column, name in names.items()
            if before is None or before.get(column) != after.get(column)
        }
    return changed


def _delay(failures: int) -> timedelta:
    # The exponent is capped: the count grows for as long as Notion is down.
    return timedelta(
        seconds=min(NOTION_RETRY_FIRST_S * 2 ** min(failures - 1, 30), NOTION_RETRY_MAX_S)
    )


def _outage(error: Exception) -> bool:
    """Whether Notion serves nobody now, and not just refused this record."""
    if not isinstance(error, NotionError):
        return False
    return error.status is None or error.status in (401, 403, 429) or error.status >= 500


def _key(page_id: str) -> str:
    """Notion writes the same ID with or without dashes."""
    return page_id.replace("-", "").lower()


def _minute(moment: datetime) -> datetime:
    return moment.replace(second=0, microsecond=0)
