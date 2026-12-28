"""From `notion_outbox` to the owner's Notion (F-50, ADR-030), and the turns of reading
the owner's edits back (F-51, `poll.py`): one worker, so the two never run at once.

A queued row only says that a record changed. What is sent is the record as it is now:
all of it for a new page, and for an existing one the properties that the logged changes
behind its rows touched. A deleted task moves its page to the trash and an undone deletion
brings the same page back (F-52). Before a change that has waited is sent, the page is read:
a later edit of the owner wins. All rows of one record are sent together, so a later change
never overtakes an earlier one. If Notion refuses them, each property is sent on its own
and only the refused ones stay queued.

No transaction is open while Notion is asked. An attempt is stored before the first
request, so that after a restart or a lost answer the page that may already exist is
looked for before one is created, and not before Notion had the time to show it.
Logs and `last_error` carry no task text.

F-54: the pages of the reports are made here too (`reports.py`). Their failures put off
only the report: a page of a report never holds back the tasks.

F-53: while the fields of a database are changed, nothing is sent or read (`schema.py`).
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import (
    NOTION_CLOCK_SKEW_S,
    NOTION_FIND_AFTER_S,
    NOTION_PAGE_AWAY_S,
    NOTION_POLL_INTERVAL_S,
    NOTION_QUEUE_IDLE_S,
    NOTION_RETRY_FIRST_S,
    NOTION_RETRY_MAX_S,
    NOTION_RETRY_REFUSED_MAX_S,
)
from app.db.models import NotionOutbox, Project, Task, UserSettings
from app.notion import mapping, pages
from app.notion.client import NOT_PROCESSED, NotionClient, NotionError, Pacer, Sleep
from app.notion.connect import data_source, page_id
from app.services.clock import Clock, SystemClock
from app.services.dates import user_timezone
from app.services.notion import deletions, queued, reports
from app.services.notion.poll import NotionReader
from app.services.notion.queued import PROJECT_PROPERTIES, TASK_PROPERTIES
from app.services.notion.refusals import Note, mark_told, refusals_to_tell
from app.services.notion.repository import RELINK, connected_users, due_entities
from app.services.notion.schema import (
    SchemaBroken,
    break_to_tell,
    check_schema,
    is_paused,
    note_sent,
)
from app.services.notion.schema import mark_told as mark_break_told
from app.services.results import (
    MISSING_PAGE,
    REFUSED_PAGE,
    NotionDeletion,
    NotionRefusal,
    NotionSchemaBreak,
)
from app.services.uow import UnitOfWork

# A field that tells the data source of each database apart (the owner may add others).
SOURCE_FIELDS: dict[str, dict[str, dict[str, Any]]] = {
    "task": {mapping.DUE: {"date": {}}},
    "project": {mapping.ALIASES: {"rich_text": {}}},
}
CLOCK_SKEW = timedelta(seconds=NOTION_CLOCK_SKEW_S)
FIND_AFTER = timedelta(seconds=NOTION_FIND_AFTER_S)
PAGE_AWAY = timedelta(seconds=NOTION_PAGE_AWAY_S)

# Tells the user of refusals; raises if they were not told.
Tell = Callable[[int, list[NotionRefusal]], Awaitable[None]]
# Asks the user whether to delete tasks; raises if they were not asked.
Ask = Callable[[int, NotionDeletion], Awaitable[None]]
# Tells the user why the sync is paused; raises if they were not told.
Warn = Callable[[int, NotionSchemaBreak], Awaitable[None]]

logger = logging.getLogger(__name__)


class _NotDue(Exception):
    """A project the task needs has failed and waits for its next attempt."""


@dataclass
class _Row:
    """One queued change."""

    id: int
    attempts: int  # with this one
    fields: set[str]  # the properties it touched and Notion has not taken yet
    tried: bool  # now; the others still wait after a refusal
    note: Note  # since when what is refused
    queued_at: datetime
    refill: bool = False  # it only writes a property again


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
    rows: list[_Row]
    page_id: str | None
    queued_at: datetime
    may_exist: bool  # a page may have been created by an earlier attempt
    project_ids: list[int] = field(default_factory=list)
    titles: set[str] = field(default_factory=set)  # every title the record has had
    relinking: bool = False  # the page still shows links to a projects database that is gone
    deletion_id: int | None = None  # the logged change that archived the task last
    was_trashed: bool = False  # after it the page was seen in the trash
    checked: bool = False  # the fields of the databases were looked at for a refusal
    # What came of it.
    page_is_new: bool = False  # to the database
    trashed: bool = False  # Notion says that the page is in the trash
    moved_at: datetime | None = None  # sent to the trash, and the answer was lost
    accepted: set[str] = field(default_factory=set)
    refusals: dict[str, Exception] = field(default_factory=dict)  # by property

    @property
    def changed(self) -> set[str]:
        """Properties to send now to a page that exists."""
        return set().union(*(row.fields for row in self.rows if row.tried))


class NotionSync:
    """The worker; one per process, so that requests go one at a time."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        client: NotionClient,
        *,
        clock: Clock | None = None,
        sleep: Sleep = asyncio.sleep,
        tell: Tell | None = None,
        ask: Ask | None = None,
        warn: Warn | None = None,
        parent_page: str | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._tell = tell
        self._ask = ask
        self._warn = warn
        # Where «Отчёты» is made; without it the reports wait.
        self._parent_page = page_id(parent_page) if parent_page else None
        self._clock: Clock = clock or SystemClock()
        self._sleep = sleep
        self._client = client.paced(Pacer(clock=self._clock, sleep=sleep))
        self._paused_until: datetime | None = None
        self._outages = 0  # in a row
        self._sources: dict[str, str] = {}  # database ID -> data source ID
        # Queued row -> its properties that are still refused, if Notion took the others.
        # After a restart all of them are sent once more.
        self._left: dict[int, set[str]] = {}
        self._poll_failures = 0  # in a row
        self._tell_failures = 0  # in a row
        self._tell_after: datetime | None = None
        # Told, but the database did not take the note: only the note is still to be made.
        self._unnoted: dict[int, list[NotionRefusal]] = {}
        self._ask_failures = 0  # in a row
        self._ask_after: datetime | None = None
        self._unmarked: dict[int, UUID] = {}  # asked, but the database did not take that
        self._warn_failures = 0  # in a row
        self._warn_after: datetime | None = None
        self._unwarned: dict[int, list[str]] = {}  # warned, but that is not noted yet
        self._reader = NotionReader(
            session_factory,
            self._client,
            clock=self._clock,
            source_of=self._source_of,
            left=self._left,
            check=self._check_schema,
        )

    async def run(self) -> None:
        """Send what is queued and every few minutes read the edits, until cancelled.

        No failure ends it.
        """
        polled_at: datetime | None = None
        while True:
            try:
                await self.run_once()
            except Exception as error:  # noqa: BLE001 - the text may quote a task
                logger.error(
                    "notion queue failed: %s", type(error).__name__, extra={"action": "notion"}
                )
            try:
                await self.send_reports()
            except Exception as error:  # noqa: BLE001 - the text may quote a task
                logger.error(
                    "notion reports failed: %s", type(error).__name__, extra={"action": "notion"}
                )
            await self.carry_out_deletions()
            now = self._clock.now()
            if polled_at is None or (now - polled_at).total_seconds() >= NOTION_POLL_INTERVAL_S:
                polled_at = now
                try:
                    await self.poll()
                except Exception as error:  # noqa: BLE001 - the text may quote a task
                    logger.error(
                        "notion poll failed: %s", type(error).__name__, extra={"action": "notion"}
                    )
            await self.warn_schema()
            await self.tell_refusals()
            await self.ask_deletions()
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
        paused: dict[int, bool] = {}
        for user_id, entity_type, entity_id in due:
            try:
                if user_id not in paused:
                    paused[user_id] = await self._is_paused(user_id)
                if paused[user_id]:
                    continue
                await self._send(user_id, entity_type, entity_id)
            except _NotDue:
                continue
            except SchemaBroken:
                paused[user_id] = True
            except Exception as error:  # noqa: BLE001 - noted by `_send`
                if _outage(error):
                    self._outages += 1
                    pause = max(_delay(self._outages), _asked(error))
                    self._paused_until = self._clock.now() + pause
                    break
            else:
                self._outages = 0
                sent += 1
        return sent

    async def send_reports(self) -> int:
        """Make the pages of the reports that are due; how many.

        None while Notion does not serve or the sync is paused. A report that fails is put
        off alone; only the wait Notion asks for holds the queue too.
        """
        parent = self._parent_page
        if parent is None or (
            self._paused_until is not None and self._clock.now() < self._paused_until
        ):
            return 0
        async with self._session_factory() as session:
            users = await connected_users(session)
        made = 0
        for user_id in users:
            if await self._is_paused(user_id):
                continue
            try:
                while await self._send_report(user_id, parent):
                    made += 1
            except Exception as error:  # noqa: BLE001 - the text may quote a task
                logger.warning(
                    "notion report not made: %s",
                    _reason(error),
                    extra={"user_id": user_id, "action": "notion"},
                )
                if _asked(error):
                    self._paused_until = self._clock.now() + _asked(error)
                    break
        return made

    async def _send_report(self, user_id: int, parent: str) -> bool:
        """Make one page; False if no report is due. A failure puts it off and is raised."""
        async with self._uow(user_id) as uow:
            job = await reports.take(uow)
            await uow.commit()
        if job is None:
            return False
        try:
            root = await reports.root_page(self._client, job.root_id, parent)
            if root != job.root_id:
                async with self._uow(user_id) as uow:
                    await reports.record_root(uow, root)
                    await uow.commit()
            made = await reports.make_page(self._client, job, root)
        except Exception as error:
            longest = NOTION_RETRY_MAX_S if _outage(error) else NOTION_RETRY_REFUSED_MAX_S
            async with self._uow(user_id) as uow:
                await reports.put_off(uow, job, max(_delay(job.attempts, longest), _asked(error)))
                await uow.commit()
            raise
        async with self._uow(user_id) as uow:
            await reports.finish(uow, job, made)
            await uow.commit()
        return True

    async def poll(self) -> int:
        """Apply what was edited in Notion since the last time; how many records changed.

        A failure leaves the time of the last sync, so the next poll asks again.
        """
        return await self._for_connected(self._reader.read)

    async def carry_out_deletions(self) -> int:
        """Archive the tasks the owner has just agreed to delete; how many.

        It does not wait for the next poll. After a failure it is tried again. No failure is
        raised.
        """
        try:
            return await self._for_connected(self._reader.carry_out)
        except Exception as error:  # noqa: BLE001 - the text may quote a task
            logger.error(
                "notion deletions failed: %s", type(error).__name__, extra={"action": "notion"}
            )
            return 0

    async def _for_connected(self, read: Callable[[int], Awaitable[int]]) -> int:
        """Run it for every user with Notion; when Notion does not serve, all of it waits."""
        if self._paused_until is not None and self._clock.now() < self._paused_until:
            return 0
        async with self._session_factory() as session:
            users = await connected_users(session)
        changed = 0
        for user_id in users:
            try:
                changed += await read(user_id)
            except Exception as error:  # noqa: BLE001 - the text may quote a task
                logger.warning(
                    "notion poll failed: %s",
                    _reason(error),
                    extra={"user_id": user_id, "action": "notion"},
                )
                if _outage(error):
                    self._poll_failures += 1
                    pause = max(_delay(self._poll_failures), _asked(error))
                    self._paused_until = self._clock.now() + pause
                    break
            else:
                self._poll_failures = 0
        return changed

    async def tell_refusals(self) -> None:
        """Tell the owner once of what Notion has been refusing for a day.

        If that fails, it is tried again later, after a growing delay.
        """
        now = self._clock.now()
        if self._tell is None or (self._tell_after is not None and now < self._tell_after):
            return
        try:
            async with self._session_factory() as session:
                users = await connected_users(session)
            for user_id in users:
                if user_id not in self._unnoted:
                    if await self._is_paused(user_id):
                        continue  # the owner knows what stops everything
                    async with self._uow(user_id) as uow:
                        refusals = await refusals_to_tell(uow)
                    if not refusals:
                        continue
                    await self._tell(user_id, refusals)
                    self._unnoted[user_id] = refusals
                async with self._uow(user_id) as uow:
                    await mark_told(uow, self._unnoted[user_id])
                    await uow.commit()
                del self._unnoted[user_id]
        except Exception as error:  # noqa: BLE001 - the text may quote a task
            self._tell_failures += 1
            self._tell_after = now + _delay(self._tell_failures)
            logger.warning(
                "notion refusals not told: %s", type(error).__name__, extra={"action": "notion"}
            )
        else:
            self._tell_failures = 0
            self._tell_after = None

    async def ask_deletions(self) -> None:
        """Ask the owner whether to delete the tasks of many pages in the trash, once.

        If that fails, it is tried again later, after a growing delay.
        """
        now = self._clock.now()
        if self._ask is None or (self._ask_after is not None and now < self._ask_after):
            return
        try:
            async with self._session_factory() as session:
                users = await connected_users(session)
            for user_id in users:
                if user_id not in self._unmarked:
                    async with self._uow(user_id) as uow:
                        question = await deletions.question_to_ask(uow)
                        await uow.commit()
                    if question is None:
                        continue
                    await self._ask(user_id, question)
                    self._unmarked[user_id] = question.pending_id
                async with self._uow(user_id) as uow:
                    await deletions.mark_asked(uow, self._unmarked[user_id])
                    await uow.commit()
                del self._unmarked[user_id]
        except Exception as error:  # noqa: BLE001 - the text may quote a task
            self._ask_failures += 1
            self._ask_after = now + _delay(self._ask_failures)
            logger.warning(
                "notion deletion not asked: %s", type(error).__name__, extra={"action": "notion"}
            )
        else:
            self._ask_failures = 0
            self._ask_after = None

    async def warn_schema(self) -> None:
        """Tell the owner once why the sync is paused.

        If that fails, it is tried again later, after a growing delay.
        """
        now = self._clock.now()
        if self._warn is None or (self._warn_after is not None and now < self._warn_after):
            return
        try:
            async with self._session_factory() as session:
                users = await connected_users(session)
            for user_id in users:
                if user_id not in self._unwarned:
                    async with self._uow(user_id) as uow:
                        found = await break_to_tell(uow)
                    if found is None:
                        continue
                    await self._warn(user_id, found)
                    self._unwarned[user_id] = found.keys
                async with self._uow(user_id) as uow:
                    await mark_break_told(uow, self._unwarned[user_id])
                    await uow.commit()
                del self._unwarned[user_id]
        except Exception as error:  # noqa: BLE001 - the text may quote a task
            self._warn_failures += 1
            self._warn_after = now + _delay(self._warn_failures)
            logger.warning(
                "notion pause not told: %s", type(error).__name__, extra={"action": "notion"}
            )
        else:
            self._warn_failures = 0
            self._warn_after = None

    async def _check_schema(self, user_id: int, only: str | None = None) -> bool:
        """Look at the fields of the databases (F-53); whether the sync is paused now."""
        return await check_schema(
            self._session_factory,
            self._client,
            user_id,
            clock=self._clock,
            source_of=self._source_of,
            sources_known=self._sources,
            forget=self._forget_source,
            only=only,
        )

    async def _is_paused(self, user_id: int) -> bool:
        async with self._uow(user_id) as uow:
            return await is_paused(uow)

    def _uow(self, user_id: int) -> UnitOfWork:
        return UnitOfWork(self._session_factory, user_id, origin="notion", clock=self._clock)

    async def _send(self, user_id: int, entity_type: str, entity_id: int) -> None:
        """Send one record; what failed is put off, and the failure is raised."""
        job = await self._load(user_id, entity_type, entity_id)
        if job is None:
            return
        try:
            if await self._came_back(job):
                return
            if self._waited(job):
                await self._settle(job)
            await self._deliver(job)
        except Exception as error:
            try:
                await self._stop_if_broken(job, error)
            except SchemaBroken as broken:
                await self._store(job, broken)
                raise
            await self._store(job, error)
            raise
        await self._store(job)

    async def _stop_if_broken(self, job: _Job, error: Exception) -> None:
        """Raise `SchemaBroken` if Notion refused because the fields are changed.

        Looked at on the first refusal only: a value refused for another reason is tried
        for days, and the poll looks at the fields anyway.
        """
        if isinstance(error, SchemaBroken):
            raise error
        if not (isinstance(error, NotionError) and error.status == 400):
            return
        if job.checked or any(row.tried and row.note.refused for row in job.rows):
            return
        job.checked = True
        try:
            paused = await self._check_schema(job.user_id, job.entity_type)
        except Exception:  # noqa: BLE001 - the failure of the record is the one to note
            return  # the refusal is noted; the poll will look
        if paused:
            raise SchemaBroken

    async def _load(self, user_id: int, entity_type: str, entity_id: int) -> _Job | None:
        """Read the record and store that it is being tried; None if there is nothing to do.

        A project is also sent without queued rows, when a task needs its page.
        """
        now = self._clock.now()
        async with self._uow(user_id) as uow:
            # Locked first: a change of the time zone moves the dates of the tasks, and both
            # must be read either before it or after it.
            settings = await uow.settings.lock()
            rows = await uow.outbox.rows(entity_type, entity_id)
            database_id = _database_id(settings, entity_type)
            entity: Task | Project | None = (
                await uow.tasks.get(entity_id)
                if entity_type == "task"
                else await uow.projects.get(entity_id)
            )
            if entity is None:  # removed for good: nothing is left to show
                await uow.outbox.delete([row.id for row in rows])
                await uow.commit()
                return None
            if database_id is None:
                return None
            logged = await uow.outbox.logged(entity_type, entity_id)
            fields = {row.id: queued.unsent(row, rows, logged, self._left) for row in rows}
            creating = entity.notion_page_id is None
            if creating:
                tried = rows if _may_create(rows, now) else []
            else:
                # While the page is in the trash, a value to be written again waits.
                away = _archived(entity) or any(queued.TRASH in each for each in fields.values())
                tried = [
                    row
                    for row in rows
                    if row.next_attempt_at <= now and not (away and queued.refilled(row))
                ]
            if rows and not tried:
                raise _NotDue
            ids = {row.id for row in tried}
            title = "title" if entity_type == "task" else "name"
            deletion = queued.deletion(logged)
            job = _Job(
                user_id=user_id,
                entity_type=entity_type,
                entity_id=entity_id,
                database_id=database_id,
                zone=await user_timezone(uow),
                categories={c.id: c.name for c in await uow.categories.list_all()},
                entity=entity,
                rows=[
                    _Row(
                        id=row.id,
                        attempts=row.attempts + 1,
                        fields=fields[row.id],
                        tried=row.id in ids,
                        queued_at=row.created_at,
                        note=Note.read(row.last_error),
                        refill=queued.refilled(row) is not None,
                    )
                    for row in rows
                ],
                page_id=entity.notion_page_id,
                queued_at=rows[0].created_at if rows else entity.created_at,
                # Without rows it is unknown whether a page was asked for: look for it.
                may_exist=not rows or any(row.attempts for row in rows),
                titles={log.after[title] for log in logged if log.after},
                relinking=any(row.operation == RELINK for row in rows),
                deletion_id=deletion.id if deletion else None,
                was_trashed=queued.was_trashed(deletion),
            )
            job.titles.add(entity.title if isinstance(entity, Task) else entity.name)
            if entity_type == "task":
                job.project_ids = await uow.tasks.project_ids(entity_id)
            # If the process stops before the answer, a new page is not looked for at once.
            await uow.outbox.note_attempt(
                sorted(ids), next_attempt_at=now + FIND_AFTER if creating else None
            )
            await uow.commit()
        return job

    def _waited(self, job: _Job) -> bool:
        """Whether the owner may have edited the page after a change that is still queued.

        Notion shows the time of an edit cut to the minute, so within the minute of the change
        nothing can be later. A page on its way to the trash or back is not asked about, nor is
        one whose change Notion has refused before: that is tried for days, and the poll sees
        what the owner does meanwhile. Before a property is written again (F-53), the page is
        always read: the owner may have filled the field.
        """
        if job.page_id is None or not job.rows or _archived(job.entity):
            return False
        if any(queued.TRASH in row.fields for row in job.rows):
            return False
        now = _minute(self._clock.now())
        return any(
            row.tried and (row.refill or (not row.note.refused and _minute(row.queued_at) < now))
            for row in job.rows
        )

    async def _came_back(self, job: _Job) -> bool:
        """Whether the owner took the page out of the trash after a move whose answer was lost.

        The move is not repeated then: the task is brought back. The page was in the trash if
        someone else than the bot edited it in a later minute than that of the move. The rows
        stay queued: the next pass sends them for the task as it is then.
        """
        if job.page_id is None or not _archived(job.entity):
            return False
        moves = [
            # Without a note the bot was stopped before the answer.
            row.note.moved_at or (None if row.note.error else row.queued_at)
            for row in job.rows
            if queued.TRASH in row.fields and row.attempts > 1
        ]
        moved_at = max((at for at in moves if at is not None), default=None)
        if moved_at is None:
            return False
        try:
            page = await pages.read_page(self._client, job.page_id)
        except NotionError as error:
            if error.status not in (400, 404):
                raise
            return False
        edited = page.get("last_edited_time")
        if page.get("in_trash") or edited is None:
            return False
        if _minute(datetime.fromisoformat(edited)) <= _minute(moved_at):
            return False
        editor = (page.get("last_edited_by") or {}).get("id")
        if editor is not None and await self._reader.is_bot(editor):
            return False
        return await self._reader.bring_back(
            job.user_id, job.database_id, job.entity_id, job.page_id, lost=True
        )

    async def _settle(self, job: _Job) -> None:
        """Take the later edits of the page and read the record again."""
        assert job.page_id is not None
        settled = await self._reader.settle(
            job.user_id, job.entity_type, job.entity_id, job.database_id, job.page_id
        )
        if settled.deleted:  # the queued changes are gone with the task
            job.accepted = set().union(*(row.fields for row in job.rows))
            job.rows = []
            return
        if not settled.read:
            await self._put_off_refills(job)
        for row in job.rows:
            if row.refill:  # filled by the owner, though not in a way the bot understands
                row.fields = row.fields - set(settled.unknown)
        async with self._uow(job.user_id) as uow:
            entity: Task | Project | None = (
                await uow.tasks.get(job.entity_id)
                if job.entity_type == "task"
                else await uow.projects.get(job.entity_id)
            )
            if entity is None:
                return
            job.entity = entity
            if job.entity_type == "task":
                job.project_ids = await uow.tasks.project_ids(job.entity_id)
            await uow.commit()  # nothing to store: a rollback would expire the record

    async def _put_off_refills(self, job: _Job) -> None:
        """The page is in the trash or not found: that is no refusal of a value.

        The owner has changed nothing in the bot. The values are written when the page is back.
        """
        refills = [row for row in job.rows if row.tried and row.refill]
        for row in refills:
            row.tried = False
        async with self._uow(job.user_id) as uow:
            await uow.outbox.take_back_attempt(
                [row.id for row in refills], next_attempt_at=self._clock.now() + PAGE_AWAY
            )
            await uow.commit()

    async def _store(self, job: _Job, error: Exception | None = None) -> None:
        """Remember the page, drop the changes that are done and put the others off."""
        paused = isinstance(error, SchemaBroken)  # no refusal, and nothing is put off
        if error is not None and not paused:
            logger.warning(
                "notion queue: %s %s not sent: %s",
                job.entity_type,
                job.entity_id,
                _reason(error),
                extra={"user_id": job.user_id, "action": "notion"},
            )
        now = self._clock.now()
        done = []
        async with self._uow(job.user_id) as uow:
            settings = await uow.settings.lock()
            if _database_id(settings, job.entity_type) != job.database_id:
                return  # replaced meanwhile: the record is queued anew for the new database
            if job.page_is_new and job.page_id is not None:
                await uow.outbox.set_page(job.entity_type, job.entity_id, job.page_id)
            sent = job.accepted - {queued.TRASH}
            if sent:
                await note_sent(uow, job.entity_type, job.entity_id, job.database_id, sent)
            if job.trashed and job.deletion_id is not None:
                await uow.outbox.note_trashed(job.deletion_id)
            for row in job.rows:
                left = row.fields - job.accepted
                if (row.tried and error is None) or (job.page_id is not None and not left):
                    done.append(row.id)
                    self._left.pop(row.id, None)
                    continue
                if job.page_id is not None:
                    self._left[row.id] = left
                if not row.tried or error is None or paused:
                    continue
                # A row with several refused properties is tried as soon as one may be taken.
                if queued.TRASH in left:
                    row.note.moved_at = job.moved_at or row.note.moved_at
                errors = [job.refusals[name] for name in left if name in job.refusals]
                if not errors or not _refused(error):
                    errors = [error]
                lost = job.page_id is None and not _nothing_done(error)
                wait, row.note.error = min(
                    (_retry_delay(each, row.attempts), _reason(each)) for each in errors
                )
                if _refused(error):
                    row.note.refuse(_refused_now(job, left, error), now)
                    # Once more when it is a day old: only then the owner is told.
                    wait = min(wait, row.note.next_check(now) or wait)
                await uow.outbox.postpone(
                    row.id,
                    now + wait + (FIND_AFTER if lost else timedelta()),
                    error=row.note.write(),
                )
            if paused:
                # Notion has carried out nothing of it, so no answer was lost.
                tried = [row.id for row in job.rows if row.tried and row.id not in done]
                await uow.outbox.take_back_attempt(tried)
            await uow.outbox.delete(done)
            await uow.commit()

    async def _deliver(self, job: _Job) -> None:
        """Bring the page up to date and note in the job what was done.

        A deleted task gets no new page; the one it has goes to the trash.
        """
        if job.page_id is None:
            if job.may_exist:
                job.page_id = await self._find(job)
            if job.page_id is None:
                if _archived(job.entity):
                    return
                await self._create(job)
                return
            job.page_is_new = True
        changed = job.changed
        if queued.TRASH not in changed:
            await self._send_changes(job, job.page_id, changed)
        elif _archived(job.entity):
            await self._send_and_trash(job, job.page_id, changed - {queued.TRASH})
        else:  # the deletion is undone: the page takes changes only out of the trash
            try:
                await self._move(job, job.page_id, to_trash=False)
            except NotionError as error:
                if error.status != 404 or not await self._removed_for_good(job, job.page_id):
                    raise
                await self._forget_page(job)
                return
            await self._send_changes(job, job.page_id, changed - {queued.TRASH})

    async def _removed_for_good(self, job: _Job, page_id: str) -> bool:
        """Whether the page of a deletion undone was removed from the trash.

        A page the bot has no access to is not found either. But this one was seen in the
        trash, where the access to it is not changed, and the database itself is there.
        """
        return (
            job.was_trashed
            and await pages.is_gone(self._client, page_id) is None
            and not await pages.database_gone(self._client, job.database_id)
        )

    async def _forget_page(self, job: _Job) -> None:
        """Let the next pass of the queue make a new page, as for a record that never had one.

        The old page is forgotten first, so that whatever is interrupted then, the new one
        is looked for before another is made.
        """
        async with self._uow(job.user_id) as uow:
            settings = await uow.settings.lock()
            if _database_id(settings, job.entity_type) == job.database_id:
                await uow.outbox.set_page(job.entity_type, job.entity_id, None)
                await uow.outbox.try_afresh([row.id for row in job.rows])
                await uow.commit()
        for row in job.rows:
            self._left.pop(row.id, None)
        job.rows = []

    async def _send_and_trash(self, job: _Job, page_id: str, changed: set[str]) -> None:
        """Send what was changed before the deletion, then move the page to the trash.

        A refused value does not keep the page: it stays queued for the return.
        """
        refusal: Exception | None = None
        try:
            await self._send_changes(job, page_id, changed)
        except Exception as error:
            if not _refused(error):
                raise
            refusal = error
        await self._move(job, page_id, to_trash=True)
        if refusal is not None:
            raise refusal

    async def _move(self, job: _Job, page_id: str, *, to_trash: bool) -> None:
        asked_at = self._clock.now()
        try:
            job.trashed = await pages.move_page(self._client, page_id, to_trash=to_trash)
        except Exception as error:
            if not _refused(error):
                if to_trash and not _nothing_done(error):
                    job.moved_at = asked_at
                raise
            gone = await pages.is_gone(self._client, page_id) if to_trash else False
            if gone is False:
                job.refusals[queued.TRASH] = error
                raise
            # In the trash already, or not there at all: nothing is left to remove.
            job.trashed = bool(gone)
        job.accepted.add(queued.TRASH)

    async def _send_changes(self, job: _Job, page_id: str, changed: set[str]) -> None:
        """Change the properties of a page; if Notion refuses them, each on its own."""
        if not changed:
            return
        try:
            await self._update(job, page_id, changed)
        except Exception as error:
            if not _refused(error):
                raise
            await self._stop_if_broken(job, error)
            if len(changed) == 1:
                job.refusals = dict.fromkeys(changed, error)
                raise
        else:
            return
        # One value may be the reason: each is sent on its own, so that only it is left.
        for name in sorted(changed):
            try:
                await self._update(job, page_id, {name})
            except Exception as error:
                if not _refused(error):
                    raise
                job.refusals[name] = error
        if job.refusals:
            raise next(iter(job.refusals.values()))

    async def _create(self, job: _Job) -> None:
        names = TASK_PROPERTIES if job.entity_type == "task" else PROJECT_PROPERTIES
        wanted = set(names.values()) - {queued.TRASH}
        if job.entity_type == "task":
            wanted.add(mapping.CREATED)
        properties = await self._properties(job, wanted)
        source = await self._source_of(job.database_id, job.entity_type)
        job.page_id = await pages.create_page(self._client, source, properties)
        job.page_is_new = True
        job.accepted = wanted

    async def _update(self, job: _Job, page_id: str, wanted: set[str]) -> None:
        properties = await self._properties(job, wanted)
        # A relation holds pages of one database: links from before the new one lead nowhere.
        if job.entity_type == "task" and mapping.PROJECTS in wanted and not job.relinking:
            await self._keep_unknown_links(job.user_id, page_id, properties)
        await pages.update_page(self._client, page_id, properties)
        job.accepted |= wanted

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
            try:
                await self._send(job.user_id, "project", project_id)
            except Exception as error:
                if not _refused(error):
                    raise
                # The refusal is of the project: the task only waits for it.
                raise _NotDue from None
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

    async def _source_of(self, database_id: str, entity_type: str) -> str:
        if database_id not in self._sources:
            source = await data_source(self._client, database_id, SOURCE_FIELDS[entity_type])
            self._sources[database_id] = str(source["id"])
        return self._sources[database_id]

    def _forget_source(self, database_id: str) -> None:
        self._sources.pop(database_id, None)

    async def _find(self, job: _Job) -> str | None:
        """The page an earlier attempt created and could not record.

        It was made after the change was queued, belongs to no other record and shows a title
        the record has had; a task's page also shows the minute the task was created.
        """
        source = await self._source_of(job.database_id, job.entity_type)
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


def _archived(entity: Task | Project) -> bool:
    return isinstance(entity, Task) and entity.archived_at is not None


def _database_id(settings: UserSettings, entity_type: str) -> str | None:
    if entity_type == "task":
        return settings.notion_tasks_db_id
    return settings.notion_projects_db_id


def _may_create(rows: list[NotionOutbox], now: datetime) -> bool:
    """Whether a record without a page is due.

    The oldest row holds back the later ones: the page may exist and not be found yet. A
    newer change waits only for that long, for it may correct what Notion refused.
    """
    if not rows or rows[0].next_attempt_at <= now:
        return True
    return any(not row.attempts and row.next_attempt_at <= now - FIND_AFTER for row in rows)


def _delay(failures: int, longest: int = NOTION_RETRY_MAX_S) -> timedelta:
    # The exponent is capped: the count grows for as long as Notion is down.
    return timedelta(seconds=min(NOTION_RETRY_FIRST_S * 2 ** min(failures - 1, 30), longest))


def _asked(error: Exception) -> timedelta:
    """The wait Notion asked for."""
    asked = error.retry_after if isinstance(error, NotionError) else None
    return timedelta(seconds=min(asked or 0, NOTION_RETRY_REFUSED_MAX_S))


def _retry_delay(error: Exception, attempts: int) -> timedelta:
    hopeless = _refused(error) and not isinstance(error, _NotDue)
    longest = NOTION_RETRY_REFUSED_MAX_S if hopeless else NOTION_RETRY_MAX_S
    return max(_delay(attempts, longest), _asked(error))


def _refused(error: Exception) -> bool:
    """Whether these very values cannot be sent, while others of the record may be."""
    if isinstance(error, NotionError):
        return error.status in (400, 404)
    return isinstance(error, mapping.MappingError | _NotDue)


def _refused_now(job: _Job, left: set[str], error: Exception) -> set[str]:
    """What of the row Notion does not take, for the owner; waiting for a project is nothing."""
    if job.page_id is not None:
        errors = {name: job.refusals[name] for name in left if name in job.refusals}
    else:
        name = str(error).split(":")[0]  # as every `MappingError` of a property begins
        known = queued.NAMES[job.entity_type].values()
        errors = {name if name in known else REFUSED_PAGE: error}
    return {
        MISSING_PAGE if isinstance(each, NotionError) and each.status == 404 else name
        for name, each in errors.items()
        if not isinstance(each, _NotDue)
    }


def _nothing_done(error: Exception) -> bool:
    """Whether the failed attempt has surely created no page."""
    if isinstance(error, NotionError):
        status = error.status
        return status is not None and (status < 500 or status in NOT_PROCESSED)
    return _refused(error)


def _reason(error: Exception) -> str:
    # Only our own messages are known to quote nothing of a task.
    if isinstance(error, mapping.MappingError | NotionError):
        return str(error)
    return "waiting for a project" if isinstance(error, _NotDue) else type(error).__name__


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
