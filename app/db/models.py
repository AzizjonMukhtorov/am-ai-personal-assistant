"""SQLAlchemy models. Schema reference: docs/DATABASE.md."""

from datetime import datetime, time

from sqlalchemy import BigInteger, DateTime, ForeignKey, SmallInteger, Text, func, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class UserSettings(Base):
    __tablename__ = "user_settings"

    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    timezone: Mapped[str] = mapped_column(Text, server_default="Asia/Dushanbe")
    storage_language: Mapped[str] = mapped_column(Text, server_default="ru")
    morning_briefing_enabled: Mapped[bool] = mapped_column(server_default=text("true"))
    morning_briefing_time: Mapped[time] = mapped_column(server_default=text("'08:00'"))
    evening_briefing_enabled: Mapped[bool] = mapped_column(server_default=text("true"))
    evening_briefing_time: Mapped[time] = mapped_column(server_default=text("'20:00'"))
    weekly_report_enabled: Mapped[bool] = mapped_column(server_default=text("true"))
    # ISO weekday, 1 = Monday ... 7 = Sunday.
    weekly_report_weekday: Mapped[int] = mapped_column(SmallInteger, server_default=text("7"))
    weekly_report_time: Mapped[time] = mapped_column(server_default=text("'19:00'"))
    monthly_report_enabled: Mapped[bool] = mapped_column(server_default=text("true"))
    monthly_report_day: Mapped[int] = mapped_column(SmallInteger, server_default=text("1"))
    monthly_report_time: Mapped[time] = mapped_column(server_default=text("'09:00'"))
    default_reminder_minutes: Mapped[int] = mapped_column(server_default=text("30"))
    notion_enabled: Mapped[bool] = mapped_column(server_default=text("false"))
    notion_tasks_db_id: Mapped[str | None] = mapped_column(Text)
    notion_projects_db_id: Mapped[str | None] = mapped_column(Text)
    notion_reports_page_id: Mapped[str | None] = mapped_column(Text)
    notion_last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Category(Base):
    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(primary_key=True)
    # NULL = system category shared by all users in the MVP. No FK yet, so
    # deleting users never touches system categories.
    user_id: Mapped[int | None] = mapped_column(BigInteger)
    name: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    sort_order: Mapped[int] = mapped_column(server_default=text("0"))
