"""Project queries, always limited to one user."""

from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Project, ProjectStatus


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

    async def list_active(self) -> list[Project]:
        """The user's active projects, in no particular order."""
        result = await self._session.scalars(
            select(Project).where(
                Project.user_id == self._user_id, Project.status == ProjectStatus.ACTIVE
            )
        )
        return list(result)

    async def get_by_name(self, name: str) -> Project | None:
        """The user's project with this name in any status, ignoring case."""
        result = await self._session.execute(
            select(Project).where(
                Project.user_id == self._user_id, func.lower(Project.name) == name.lower()
            )
        )
        return result.scalar_one_or_none()
