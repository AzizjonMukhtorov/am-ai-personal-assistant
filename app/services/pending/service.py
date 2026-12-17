"""Pending actions: irreversible steps wait for a button. The entry point commits."""

from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any
from uuid import UUID

from app.config import PENDING_TTL_MINUTES
from app.db.models import PendingAction as PendingRow
from app.services.errors import InvalidInput, NotFound, PendingExpired
from app.services.results import PendingAction, Result
from app.services.uow import UnitOfWork

Executor = Callable[[UnitOfWork, dict[str, Any]], Awaitable[Result]]

# tool_name -> function that runs the saved arguments. Tool modules register here;
# the executor validates the arguments again, they may be stale by confirm time.
EXECUTORS: dict[str, Executor] = {}


def register_tool(tool_name: str, executor: Executor) -> None:
    EXECUTORS[tool_name] = executor


async def create_pending(
    uow: UnitOfWork, tool_name: str, arguments: dict[str, Any], *, summary: str
) -> PendingAction:
    """Save an action for confirmation; nothing is executed."""
    if tool_name not in EXECUTORS:
        raise InvalidInput(f"unknown tool {tool_name}")
    row = PendingRow(
        user_id=uow.user_id,
        tool_name=tool_name,
        arguments=arguments,
        expires_at=uow.clock.now() + timedelta(minutes=PENDING_TTL_MINUTES),
    )
    uow.pending.add(row)
    await uow.session.flush()
    await uow.session.refresh(row)
    return PendingAction(id=row.id, tool_name=tool_name, summary=summary, expires_at=row.expires_at)


async def confirm_pending(uow: UnitOfWork, pending_id: UUID) -> Result:
    """Run the saved action once. A repeated confirm changes nothing."""
    row = await uow.pending.get(pending_id)
    if row is None:
        raise NotFound(f"pending action {pending_id}")
    if row.resolved_at is not None:
        return Result(ok=True, message="Действие уже выполнено")
    now = uow.clock.now()
    if row.expires_at <= now:
        raise PendingExpired(f"pending action {pending_id}")
    executor = EXECUTORS.get(row.tool_name)
    if executor is None:
        raise InvalidInput(f"unknown tool {row.tool_name}")
    result = await executor(uow, row.arguments)
    row.resolved_at = now
    await uow.session.flush()
    return result


async def reject_pending(uow: UnitOfWork, pending_id: UUID) -> Result:
    """Drop an unconfirmed action without running it; an executed one stays as it is."""
    row = await uow.pending.get(pending_id)
    if row is None:
        raise NotFound(f"pending action {pending_id}")
    if row.resolved_at is not None:
        return Result(ok=True, message="Действие уже выполнено")
    await uow.pending.delete(row)
    return Result(ok=True, message="Действие отклонено")
