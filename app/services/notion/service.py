"""The databases in the owner's Notion and their IDs in the settings.

`connect_notion` makes or checks them. `offer_recreation` and `recreate_notion` replace those
that were deleted from Notion for good, once the owner has confirmed it (ADR-028).
"""

from datetime import timedelta
from typing import Any
from uuid import UUID

from app.config import NOTION_FIND_AFTER_S, PENDING_TTL_MINUTES
from app.db.models import PendingAction, UserSettings
from app.notion.connect import (
    PROJECTS_TITLE,
    TASKS_TITLE,
    Bases,
    NotionSetup,
    ensure_databases,
)
from app.services.errors import NotFound, NotionNotConfigured, PendingExpired
from app.services.notion import reports
from app.services.results import NotionConnection, NotionProblem
from app.services.uow import UnitOfWork

# Not in `EXECUTORS`: it asks Notion and so runs only through `recreate_notion`.
RECREATE_TOOL = "recreate_notion"


async def connect_notion(uow: UnitOfWork, setup: NotionSetup | None) -> NotionConnection:
    """Create what is missing and switch the synchronisation on.

    A failure is returned, not raised, so that the caller commits and the databases made
    before it stay recorded. `setup` is None without NOTION_TOKEN or the parent page.

    Call it in a Unit of Work of its own: no transaction is kept open while Notion answers,
    so what was not committed before is dropped. If the IDs are not stored in the end, the
    next run finds the databases on the page.
    """
    if setup is None:
        raise NotionNotConfigured("no NOTION_TOKEN or NOTION_PARENT_PAGE_ID")
    async with setup.lock:
        before = _recorded(await uow.settings.row())
        bases = await _ensure(uow, setup)
        row = await uow.settings.row()  # read again: other settings may have changed
        # Only what this run has changed: new databases may have been recorded meanwhile.
        if bases.projects_id != before["projects"]:
            row.notion_projects_db_id = bases.projects_id
        if bases.tasks_id != before["tasks"]:
            row.notion_tasks_db_id = bases.tasks_id
        if bases.problem is None:
            row.notion_enabled = True
            # What Notion refused may have waited for this: a base or the access is back.
            moment = uow.clock.now() + timedelta(seconds=NOTION_FIND_AFTER_S)
            await uow.outbox.hurry(moment)
            await reports.hurry(uow, moment)
        await uow.session.flush()
        return _outcome(uow, setup, bases)


async def offer_recreation(uow: UnitOfWork) -> UUID:
    """Save the question whether to replace the databases; the ID of the pending action."""
    question = PendingAction(
        user_id=uow.user_id,
        tool_name=RECREATE_TOOL,
        arguments=_recorded(await uow.settings.row()),
        expires_at=uow.clock.now() + timedelta(minutes=PENDING_TTL_MINUTES),
    )
    uow.pending.add(question)
    await uow.session.flush()
    await uow.session.refresh(question)
    return question.id


async def open_question(uow: UnitOfWork, pending_id: UUID) -> PendingAction:
    """The question `offer_recreation` saved, answered or not.

    `PendingExpired` if its time is over or other databases are recorded by now.
    """
    question = await uow.pending.get(pending_id)
    if question is None or question.tool_name != RECREATE_TOOL:
        raise NotFound(f"pending action {pending_id}")
    if question.resolved_at is None and (
        question.expires_at <= uow.clock.now()
        or question.arguments != _recorded(await uow.settings.row())
    ):
        raise PendingExpired(f"pending action {pending_id}")
    return question


async def recreate_notion(
    uow: UnitOfWork, setup: NotionSetup | None, pending_id: UUID
) -> NotionConnection:
    """Make the databases that are gone anew and queue what they are to hold.

    Notion is checked again first; what is there by now is kept. The new IDs, the forgotten
    pages and the queue are stored in one transaction and the question is closed in it. After
    a failure nothing of it is stored: the same question may be confirmed again, and the
    databases already made are found on the page.

    Like `connect_notion`, it needs a Unit of Work of its own and returns a failure.
    """
    if setup is None:
        raise NotionNotConfigured("no NOTION_TOKEN or NOTION_PARENT_PAGE_ID")
    async with setup.lock:
        if (await open_question(uow, pending_id)).resolved_at is not None:
            return NotionConnection(created=[])  # already done
        before = _recorded(await uow.settings.row())
        bases = await _ensure(uow, setup, replace=True)
        if bases.problem is not None:
            return _outcome(uow, setup, bases)
        row = await uow.settings.lock()
        row.notion_projects_db_id = bases.projects_id
        row.notion_tasks_db_id = bases.tasks_id
        # Compared by ID: a database made by a run that was broken off is only found now.
        new = []
        if bases.projects_id != before["projects"]:
            new.append(PROJECTS_TITLE)
            await uow.outbox.start_over("project")
        if bases.tasks_id != before["tasks"]:
            new.append(TASKS_TITLE)
            await uow.outbox.start_over("task")
        elif new:
            await uow.outbox.relink_tasks()
        await uow.outbox.hurry(uow.clock.now() + timedelta(seconds=NOTION_FIND_AFTER_S))
        question = await uow.pending.get(pending_id)
        if question is not None:
            question.resolved_at = uow.clock.now()
        await uow.session.flush()
        bases.created, bases.gone = new, []
        return _outcome(uow, setup, bases)


async def _ensure(uow: UnitOfWork, setup: NotionSetup, *, replace: bool = False) -> Bases:
    """`ensure_databases` with what is stored; the transaction is closed while it runs."""
    row = await uow.settings.row()
    ids, connected = _recorded(row), row.notion_enabled
    categories = [category.name for category in await uow.categories.list_all()]
    await uow.rollback()
    return await ensure_databases(
        setup,
        projects_id=ids["projects"],
        tasks_id=ids["tasks"],
        connected=connected,
        categories=categories,
        replace=replace,
    )


def _recorded(row: UserSettings) -> dict[str, Any]:
    return {"projects": row.notion_projects_db_id, "tasks": row.notion_tasks_db_id}


def _outcome(uow: UnitOfWork, setup: NotionSetup, bases: Bases) -> NotionConnection:
    if bases.gone:
        setup.gone.add(uow.user_id)
    elif bases.problem is None or bases.problem is NotionProblem.BASE_MISSING:
        setup.gone.discard(uow.user_id)  # after another problem it is not known
    return NotionConnection(
        created=bases.created, problem=bases.problem, base=bases.base, gone=bases.gone
    )
