"""Task queries, always limited to one user."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Task


class TaskRepository:
    def __init__(self, session: AsyncSession, user_id: int) -> None:
        self._session = session
        self._user_id = user_id

    def add(self, task: Task) -> None:
        if task.user_id is None:
            task.user_id = self._user_id
        elif task.user_id != self._user_id:
            raise ValueError("task belongs to another user")
        self._session.add(task)

    async def get(self, task_id: int) -> Task | None:
        """The user's task, archived ones included; None if missing or foreign."""
        result = await self._session.execute(
            select(Task).where(Task.id == task_id, Task.user_id == self._user_id)
        )
        return result.scalar_one_or_none()
