"""Users, their settings and the categories they can use."""

from collections.abc import Sequence

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import DEFAULT_TIMEZONE
from app.db.models import Category, User, UserSettings


async def get_or_create_user(
    session: AsyncSession, telegram_id: int, timezone: str = DEFAULT_TIMEZONE
) -> User:
    """Return the user for a Telegram ID, creating it with default settings.

    `timezone` is only used for a new user; an existing one keeps their own.
    """
    await session.execute(
        insert(User)
        .values(telegram_id=telegram_id)
        .on_conflict_do_nothing(index_elements=[User.telegram_id])
    )
    user = (await session.execute(select(User).where(User.telegram_id == telegram_id))).scalar_one()
    await session.execute(
        insert(UserSettings)
        .values(user_id=user.id, timezone=timezone)
        .on_conflict_do_nothing(index_elements=[UserSettings.user_id])
    )
    await session.commit()
    return user


async def list_categories(session: AsyncSession, user_id: int) -> Sequence[Category]:
    """System categories plus the user's own, in display order."""
    result = await session.execute(
        select(Category)
        .where(or_(Category.user_id.is_(None), Category.user_id == user_id))
        .order_by(Category.sort_order, Category.id)
    )
    return result.scalars().all()


async def get_user(session: AsyncSession, user_id: int) -> User | None:
    return await session.get(User, user_id)


async def find_user_id(session: AsyncSession, telegram_id: int) -> int | None:
    found: int | None = await session.scalar(select(User.id).where(User.telegram_id == telegram_id))
    return found


async def list_users(session: AsyncSession) -> Sequence[User]:
    """Everyone the scheduled jobs work for."""
    return (await session.scalars(select(User).order_by(User.id))).all()
