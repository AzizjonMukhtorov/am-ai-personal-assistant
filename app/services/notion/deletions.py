"""The question whether to delete the tasks of many pages found in the trash of Notion (F-52).

More than `BULK_CONFIRM_THRESHOLD` at once may be no wish of the owner: the page above the
databases was deleted. So nothing is archived until the owner agrees; without an answer, and
after a refusal, the tasks stay.

The question is a pending action. Its arguments hold the pages it is about, by task, and what
came of it: `asked` once the owner has got it, `declined`, and `done` when the tasks of a
confirmed one are archived. The press only confirms: Notion is asked again by the worker,
outside of a transaction. A refused question is kept, so that its pages are not asked about
again, for as long as they stay in the trash.
"""

from collections.abc import Collection, Mapping
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from app.config import NOTION_DELETION_TTL_S
from app.db.models import PendingAction
from app.services.pending.service import DECLINED, register_tool
from app.services.results import NotionDeletion, Result
from app.services.uow import UnitOfWork

DELETION_TOOL = "archive_trashed"
TTL = timedelta(seconds=NOTION_DELETION_TTL_S)
CONFIRMED = "Проверяю Notion: задачи, чьи страницы ещё в корзине, уйдут в архив"


async def is_open(uow: UnitOfWork, database_id: str) -> bool:
    """Whether the owner has yet to answer, or the answer is yet to be carried out."""
    now = uow.clock.now()
    return any(
        _is_confirmed(row) or (row.resolved_at is None and not _is_over(row, now))
        for row in await _questions(uow, database_id)
    )


async def undecided(uow: UnitOfWork, database_id: str) -> set[int]:
    """Tasks of the questions that got no answer in time."""
    now = uow.clock.now()
    return {
        task_id
        for row in await _questions(uow, database_id)
        if row.resolved_at is None and _is_over(row, now)
        for task_id in _pages(row)
    }


async def declined_pages(uow: UnitOfWork, database_id: str) -> set[str]:
    """Pages in the trash whose tasks the owner decided to keep."""
    return {
        page_id
        for row in await _questions(uow, database_id)
        if row.arguments.get(DECLINED)
        for page_id in _pages(row).values()
    }


async def forget_returned(uow: UnitOfWork, database_id: str, returned: Collection[str]) -> None:
    """Pages out of the trash again: if they are moved there once more, that is a new deletion."""
    for row in await _questions(uow, database_id):
        if row.arguments.get(DECLINED):
            pages = {task: page for task, page in _pages(row).items() if page not in returned}
            if len(pages) != len(_pages(row)):
                _change(row, pages=_stored(pages))


async def replace_question(uow: UnitOfWork, database_id: str, pages: Mapping[int, str]) -> None:
    """Drop the questions that got no answer; ask about these pages, if there are any."""
    for row in await _questions(uow, database_id):
        if row.resolved_at is None:
            await uow.pending.delete(row)
    if pages:
        uow.pending.add(
            PendingAction(
                user_id=uow.user_id,
                tool_name=DELETION_TOOL,
                arguments={"database": database_id, "pages": _stored(pages)},
                expires_at=uow.clock.now() + TTL,
            )
        )
        await uow.session.flush()


async def question_to_ask(uow: UnitOfWork) -> NotionDeletion | None:
    """The question the owner has not got yet. The entry point commits."""
    for row in await uow.pending.of_tool(DELETION_TOOL):
        if row.resolved_at is not None or row.arguments.get("asked"):
            continue
        tasks = [await uow.tasks.get(task_id) for task_id in _pages(row)]
        titles = [task.title for task in tasks if task is not None and task.archived_at is None]
        if titles:
            return NotionDeletion(pending_id=row.id, titles=titles)
        await uow.pending.delete(row)  # deleted in the bot meanwhile
    return None


async def mark_asked(uow: UnitOfWork, pending_id: UUID) -> None:
    """The owner has got the question; the time for the answer starts now."""
    row = await uow.pending.get(pending_id)
    if row is not None:
        _change(row, asked=True)
        row.expires_at = uow.clock.now() + TTL
        await uow.session.flush()


async def confirmed(uow: UnitOfWork, database_id: str) -> tuple[list[UUID], dict[int, str]]:
    """Questions the owner agreed to, and their tasks not archived yet with their pages."""
    rows = [row for row in await _questions(uow, database_id) if _is_confirmed(row)]
    active = await uow.outbox.task_pages() if rows else {}
    pages = {task_id: page_id for row in rows for task_id, page_id in _pages(row).items()}
    return [row.id for row in rows], {
        task_id: page_id for task_id, page_id in pages.items() if active.get(task_id) == page_id
    }


async def close(uow: UnitOfWork, pending_ids: Collection[UUID]) -> None:
    """The confirmed questions are carried out."""
    for pending_id in pending_ids:
        row = await uow.pending.get(pending_id)
        if row is not None:
            _change(row, done=True)


async def _confirm(uow: UnitOfWork, arguments: dict[str, Any]) -> Result:
    """Pending executor: the worker looks at the pages once more and archives the tasks."""
    return Result(ok=True, message=CONFIRMED)


register_tool(DELETION_TOOL, _confirm, keep_declined=True)


async def _questions(uow: UnitOfWork, database_id: str) -> list[PendingAction]:
    """Those about the pages of this database; the pages of a replaced one are forgotten."""
    return [
        row
        for row in await uow.pending.of_tool(DELETION_TOOL)
        if row.arguments["database"] == database_id
    ]


def _is_confirmed(row: PendingAction) -> bool:
    answered = row.resolved_at is not None and not row.arguments.get(DECLINED)
    return answered and not row.arguments.get("done")


def _is_over(row: PendingAction, now: datetime) -> bool:
    """Whether the time for the answer is over; it does not run before the owner is asked."""
    return bool(row.arguments.get("asked")) and row.expires_at <= now


def _pages(row: PendingAction) -> dict[int, str]:
    return {int(task_id): page_id for task_id, page_id in row.arguments["pages"].items()}


def _stored(pages: Mapping[int, str]) -> dict[str, str]:
    return {str(task_id): page_id for task_id, page_id in pages.items()}


def _change(row: PendingAction, **arguments: Any) -> None:
    row.arguments = {**row.arguments, **arguments}
