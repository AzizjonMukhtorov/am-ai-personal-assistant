"""Category queries: system categories plus the user's own."""

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Category


class CategoryRepository:
    def __init__(self, session: AsyncSession, user_id: int) -> None:
        self._session = session
        self._user_id = user_id

    async def get(self, category_id: int) -> Category | None:
        """A system category or one of the user's; None if missing or foreign."""
        result = await self._session.execute(
            select(Category).where(
                Category.id == category_id,
                or_(Category.user_id.is_(None), Category.user_id == self._user_id),
            )
        )
        return result.scalar_one_or_none()

    async def get_by_name(self, name: str) -> Category | None:
        """A system category or one of the user's by name, ignoring case; the user's wins."""
        result = await self._session.scalars(
            select(Category)
            .where(
                func.lower(Category.name) == name.casefold(),
                or_(Category.user_id.is_(None), Category.user_id == self._user_id),
            )
            .order_by(Category.user_id.is_(None), Category.id)
        )
        return result.first()

    async def names(self) -> set[str]:
        """Lower-cased names of the system categories and the user's own."""
        result = await self._session.scalars(
            select(func.lower(Category.name)).where(
                or_(Category.user_id.is_(None), Category.user_id == self._user_id)
            )
        )
        return {name.casefold() for name in result}

    async def list_all(self) -> list[Category]:
        """System categories and the user's own, by sort order."""
        result = await self._session.scalars(
            select(Category)
            .where(or_(Category.user_id.is_(None), Category.user_id == self._user_id))
            .order_by(Category.sort_order, Category.id)
        )
        return list(result)
