"""Task queries, always limited to one user."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Task, TaskProject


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

    async def link_projects(self, task: Task, project_ids: list[int]) -> None:
        """Link an added task to the user's projects; flushes to get the task ID."""
        if not project_ids:
            return
        await self._session.flush()
        self._session.add_all(
            TaskProject(task_id=task.id, project_id=project_id, user_id=self._user_id)
            for project_id in project_ids
        )
