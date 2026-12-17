"""F-14: pending actions — confirm, reject, TTL, ownership."""

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import PendingAction as PendingRow
from app.db.models import Task
from app.db.session import create_engine, create_session_factory
from app.services.clock import FixedClock
from app.services.errors import InvalidInput, NotFound, PendingExpired
from app.services.pending import service as pending_service
from app.services.pending.service import confirm_pending, create_pending, reject_pending
from app.services.results import PendingAction, Result
from app.services.uow import UnitOfWork
from app.services.users import get_or_create_user

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 3, 1, 9, 30, tzinfo=UTC)
TOOL = "demo_tool"


@pytest.fixture
def migrated(database_url: str) -> Iterator[str]:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(config, "head")
    yield database_url


@pytest.fixture
async def session_factory(migrated: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(migrated)
    try:
        yield create_session_factory(engine)
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "TRUNCATE users, tasks, projects, task_projects, reminders, action_log, "
                    "pending_actions, notion_outbox RESTART IDENTITY CASCADE"
                )
            )
            await connection.execute(text("DELETE FROM categories WHERE user_id IS NOT NULL"))
    finally:
        await engine.dispose()


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Registers TOOL; every execution appends its arguments here."""
    seen: list[dict[str, Any]] = []

    async def executor(uow: UnitOfWork, arguments: dict[str, Any]) -> Result:
        seen.append(arguments)
        return Result(ok=True, message="Готово", entity_ids=[7])

    monkeypatch.setitem(pending_service.EXECUTORS, TOOL, executor)
    return seen


async def make_user(factory: async_sessionmaker[AsyncSession], telegram_id: int) -> int:
    async with factory() as session:
        return (await get_or_create_user(session, telegram_id=telegram_id)).id


async def create(
    factory: async_sessionmaker[AsyncSession],
    user_id: int,
    arguments: dict[str, Any] | None = None,
    at: datetime = NOW,
) -> PendingAction:
    async with UnitOfWork(factory, user_id, clock=FixedClock(at)) as uow:
        pending = await create_pending(
            uow, TOOL, arguments or {"task_id": 1}, summary="Удалить задачу «Логотип»?"
        )
        await uow.commit()
    return pending


async def confirm(
    factory: async_sessionmaker[AsyncSession],
    user_id: int,
    pending_id: UUID,
    at: datetime = NOW + timedelta(minutes=1),
) -> Result:
    async with UnitOfWork(factory, user_id, clock=FixedClock(at)) as uow:
        result = await confirm_pending(uow, pending_id)
        await uow.commit()
    return result


async def reject(
    factory: async_sessionmaker[AsyncSession],
    user_id: int,
    pending_id: UUID,
    at: datetime = NOW + timedelta(minutes=1),
) -> Result:
    async with UnitOfWork(factory, user_id, clock=FixedClock(at)) as uow:
        result = await reject_pending(uow, pending_id)
        await uow.commit()
    return result


async def rows(factory: async_sessionmaker[AsyncSession]) -> list[PendingRow]:
    async with factory() as session:
        return list(await session.scalars(select(PendingRow)))


async def test_create_returns_pending_action(
    session_factory: async_sessionmaker[AsyncSession], calls: list[dict[str, Any]]
) -> None:
    user_id = await make_user(session_factory, 1)

    pending = await create(session_factory, user_id, {"task_id": 5})

    assert pending.tool_name == TOOL
    assert pending.summary == "Удалить задачу «Логотип»?"
    assert pending.expires_at > NOW
    stored = await rows(session_factory)
    assert len(stored) == 1
    assert stored[0].id == pending.id
    assert stored[0].user_id == user_id
    assert stored[0].arguments == {"task_id": 5}
    assert stored[0].expires_at == pending.expires_at
    assert stored[0].resolved_at is None
    assert calls == []  # nothing runs until confirmed


async def test_create_unknown_tool_is_rejected(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id = await make_user(session_factory, 1)

    async with UnitOfWork(session_factory, user_id, clock=FixedClock(NOW)) as uow:
        with pytest.raises(InvalidInput):
            await create_pending(uow, "no_such_tool", {}, summary="?")

    assert await rows(session_factory) == []


async def test_confirm_runs_saved_action(
    session_factory: async_sessionmaker[AsyncSession], calls: list[dict[str, Any]]
) -> None:
    user_id = await make_user(session_factory, 1)
    pending = await create(session_factory, user_id, {"task_id": 5})

    result = await confirm(session_factory, user_id, pending.id)

    assert result.ok
    assert result.message == "Готово"
    assert result.entity_ids == [7]
    assert calls == [{"task_id": 5}]
    stored = await rows(session_factory)
    assert stored[0].resolved_at == NOW + timedelta(minutes=1)


async def test_second_confirm_does_not_run_again(
    session_factory: async_sessionmaker[AsyncSession], calls: list[dict[str, Any]]
) -> None:
    user_id = await make_user(session_factory, 1)
    pending = await create(session_factory, user_id)
    await confirm(session_factory, user_id, pending.id)

    again = await confirm(session_factory, user_id, pending.id, NOW + timedelta(minutes=2))

    assert again.ok
    assert again.entity_ids == []
    assert again.action_log_id is None
    assert len(calls) == 1
    stored = await rows(session_factory)
    assert stored[0].resolved_at == NOW + timedelta(minutes=1)


async def test_expired_is_not_executed(
    session_factory: async_sessionmaker[AsyncSession], calls: list[dict[str, Any]]
) -> None:
    user_id = await make_user(session_factory, 1)
    pending = await create(session_factory, user_id)

    with pytest.raises(PendingExpired):
        await confirm(session_factory, user_id, pending.id, pending.expires_at)

    assert calls == []
    assert (await rows(session_factory))[0].resolved_at is None


async def test_confirm_just_before_expiry_runs(
    session_factory: async_sessionmaker[AsyncSession], calls: list[dict[str, Any]]
) -> None:
    user_id = await make_user(session_factory, 1)
    pending = await create(session_factory, user_id)

    await confirm(session_factory, user_id, pending.id, pending.expires_at - timedelta(seconds=1))

    assert len(calls) == 1


async def test_expired_can_be_rejected_without_running(
    session_factory: async_sessionmaker[AsyncSession], calls: list[dict[str, Any]]
) -> None:
    user_id = await make_user(session_factory, 1)
    pending = await create(session_factory, user_id)

    await reject(session_factory, user_id, pending.id, pending.expires_at + timedelta(days=1))

    assert calls == []
    assert await rows(session_factory) == []


async def test_reject_deletes_without_running(
    session_factory: async_sessionmaker[AsyncSession], calls: list[dict[str, Any]]
) -> None:
    user_id = await make_user(session_factory, 1)
    pending = await create(session_factory, user_id)

    result = await reject(session_factory, user_id, pending.id)

    assert result.ok
    assert calls == []
    assert await rows(session_factory) == []


async def test_confirm_after_reject_is_not_found(
    session_factory: async_sessionmaker[AsyncSession], calls: list[dict[str, Any]]
) -> None:
    user_id = await make_user(session_factory, 1)
    pending = await create(session_factory, user_id)
    await reject(session_factory, user_id, pending.id)

    with pytest.raises(NotFound):
        await confirm(session_factory, user_id, pending.id)

    assert calls == []


async def test_reject_after_confirm_keeps_executed_record(
    session_factory: async_sessionmaker[AsyncSession], calls: list[dict[str, Any]]
) -> None:
    user_id = await make_user(session_factory, 1)
    pending = await create(session_factory, user_id)
    await confirm(session_factory, user_id, pending.id)

    await reject(session_factory, user_id, pending.id, NOW + timedelta(minutes=2))

    assert len(calls) == 1
    assert len(await rows(session_factory)) == 1


async def test_other_user_cannot_confirm(
    session_factory: async_sessionmaker[AsyncSession], calls: list[dict[str, Any]]
) -> None:
    owner = await make_user(session_factory, 1)
    stranger = await make_user(session_factory, 2)
    pending = await create(session_factory, owner)

    with pytest.raises(NotFound):
        await confirm(session_factory, stranger, pending.id)

    assert calls == []
    assert (await rows(session_factory))[0].resolved_at is None


async def test_other_user_cannot_reject(
    session_factory: async_sessionmaker[AsyncSession], calls: list[dict[str, Any]]
) -> None:
    owner = await make_user(session_factory, 1)
    stranger = await make_user(session_factory, 2)
    pending = await create(session_factory, owner)

    with pytest.raises(NotFound):
        await reject(session_factory, stranger, pending.id)

    assert len(await rows(session_factory)) == 1


async def test_unknown_id_is_not_found(
    session_factory: async_sessionmaker[AsyncSession], calls: list[dict[str, Any]]
) -> None:
    user_id = await make_user(session_factory, 1)

    with pytest.raises(NotFound):
        await confirm(session_factory, user_id, uuid4())
    with pytest.raises(NotFound):
        await reject(session_factory, user_id, uuid4())


async def test_failed_action_stays_unresolved(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing(uow: UnitOfWork, arguments: dict[str, Any]) -> Result:
        raise NotFound("task 1")

    monkeypatch.setitem(pending_service.EXECUTORS, TOOL, failing)
    user_id = await make_user(session_factory, 1)
    pending = await create(session_factory, user_id)

    with pytest.raises(NotFound):
        await confirm(session_factory, user_id, pending.id)

    assert (await rows(session_factory))[0].resolved_at is None


async def test_confirm_uses_callers_transaction(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without commit, resolved_at does not persist; the executor gets the same uow."""
    seen: list[UnitOfWork] = []

    async def executor(uow: UnitOfWork, arguments: dict[str, Any]) -> Result:
        seen.append(uow)
        return Result(ok=True, message="ok")

    monkeypatch.setitem(pending_service.EXECUTORS, TOOL, executor)
    user_id = await make_user(session_factory, 1)
    pending = await create(session_factory, user_id)

    async with UnitOfWork(session_factory, user_id, clock=FixedClock(NOW)) as uow:
        await confirm_pending(uow, pending.id)
        assert seen == [uow]

    assert (await rows(session_factory))[0].resolved_at is None
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Task)) == 0
