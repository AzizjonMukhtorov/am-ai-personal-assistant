"""Project queries, always limited to one user."""

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Project


class ProjectRepository:
    def __init__(self, session: AsyncSession, user_id: int) -> None:
        self._session = session
        self._user_id = user_id

    def add(self, project: Project) -> None:
        if project.user_id is None:
            project.user_id = self._user_id
        elif project.user_id != self._user_id:
            raise ValueError("project belongs to another user")
        self._session.add(project)

    async def get(self, project_id: int) -> Project | None:
        result = await self._session.execute(
            select(Project).where(Project.id == project_id, Project.user_id == self._user_id)
        )
        return result.scalar_one_or_none()

    async def get_many(self, project_ids: Sequence[int]) -> list[Project]:
        """The user's projects among the IDs, in no particular order."""
        if not project_ids:
            return []
        result = await self._session.execute(
            select(Project).where(Project.id.in_(project_ids), Project.user_id == self._user_id)
        )
        return list(result.scalars())
