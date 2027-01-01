"""SQLAlchemy models. Schema reference: docs/DATABASE.md."""

import uuid
from datetime import date, datetime, time
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Computed,
    Date,
    DateTime,
    Double,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class TaskStatus(StrEnum):
    TODO = "todo"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    CANCELLED = "cancelled"


class TaskPriority(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class TaskKind(StrEnum):
    TASK = "task"
    MEETING = "meeting"


class TaskSource(StrEnum):
    TEXT = "text"
    VOICE = "voice"
    FORWARDED = "forwarded"


class ProjectStatus(StrEnum):
    ACTIVE = "active"
    ARCHIVED = "archived"


class RecipientKind(StrEnum):
    PERSON = "person"
    GROUP = "group"


class EventKind(StrEnum):
    REMINDER = "reminder"
    BRIEFING_MORNING = "briefing_morning"
    BRIEFING_EVENING = "briefing_evening"
    REPORT_WEEKLY = "report_weekly"
    REPORT_MONTHLY = "report_monthly"
    DELAYED_MESSAGE = "delayed_message"


class EventStatus(StrEnum):
    SCHEDULED = "scheduled"
    DONE = "done"
    CANCELLED = "cancelled"


class MarkStatus(StrEnum):
    ON_TIME = "on_time"
    QAZA = "qaza"


def pg_enum(enum: type[StrEnum], name: str) -> Enum:
    """Native PostgreSQL enum stored by value; the type is created by migrations."""
    return Enum(
        enum,
        name=name,
        values_callable=lambda members: [member.value for member in members],
        create_type=False,
    )


def user_fk() -> ForeignKey:
    return ForeignKey("users.id", ondelete="CASCADE")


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
    prayer_enabled: Mapped[bool] = mapped_column(server_default=text("false"))
    # When the prayers were last switched on: counting starts with the next Fajr.
    prayer_enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # A key of `PLACES`, or «geo<id>» of `prayer_places`.
    prayer_place: Mapped[str] = mapped_column(Text, server_default="dushanbe")
    # The day of the first Fajr after the switch on: counting starts with it. NULL for a
    # switch on made before F-63.
    prayer_counted_from: Mapped[date | None] = mapped_column(Date)
    # Prayers with no reminders.
    prayer_muted: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'"))


class Category(Base):
    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(primary_key=True)
    # NULL = system category shared by all users in the MVP. No FK yet, so
    # deleting users never touches system categories.
    user_id: Mapped[int | None] = mapped_column(BigInteger)
    name: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    sort_order: Mapped[int] = mapped_column(server_default=text("0"))


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (
        Index("uq_projects_user_lower_name", "user_id", func.lower(text("name")), unique=True),
        UniqueConstraint("id", "user_id", name="uq_projects_id_user"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, user_fk())
    name: Mapped[str] = mapped_column(Text)
    aliases: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'"))
    default_category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id"))
    status: Mapped[ProjectStatus] = mapped_column(
        pg_enum(ProjectStatus, "project_status"), server_default=ProjectStatus.ACTIVE.value
    )
    description: Mapped[str | None] = mapped_column(Text)
    notion_page_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        CheckConstraint(
            "kind <> 'meeting' OR (due_at IS NOT NULL AND due_has_time)", name="meeting_has_time"
        ),
        CheckConstraint("NOT due_has_time OR due_at IS NOT NULL", name="due_time_needs_date"),
        UniqueConstraint("id", "user_id", name="uq_tasks_id_user"),
        # Composite keys keep links within one user; see ADR-012.
        ForeignKeyConstraint(
            ["recurrence_parent_id", "user_id"],
            ["tasks.id", "tasks.user_id"],
            name="fk_tasks_recurrence_parent",
            ondelete="SET NULL (recurrence_parent_id)",
        ),
        Index("ix_tasks_search_vector", "search_vector", postgresql_using="gin"),
        Index(
            "ix_tasks_user_status_due",
            "user_id",
            "status",
            "due_at",
            postgresql_where=text("archived_at IS NULL"),
        ),
        Index("ix_tasks_user_updated", "user_id", "updated_at"),
        Index(
            "uq_tasks_notion_page_id",
            "notion_page_id",
            unique=True,
            postgresql_where=text("notion_page_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, user_fk())
    title: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[TaskStatus] = mapped_column(
        pg_enum(TaskStatus, "task_status"), server_default=TaskStatus.TODO.value
    )
    priority: Mapped[TaskPriority] = mapped_column(
        pg_enum(TaskPriority, "task_priority"), server_default=TaskPriority.MEDIUM.value
    )
    kind: Mapped[TaskKind] = mapped_column(
        pg_enum(TaskKind, "task_kind"), server_default=TaskKind.TASK.value
    )
    # A date without a time is stored as the end of that day in the user's TZ.
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    due_has_time: Mapped[bool] = mapped_column(server_default=text("false"))
    # When the bot asked for the missing due date; it asks about a task once.
    due_asked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When the next message closed that question, answered or not.
    due_question_closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id"))
    # RFC 5545 RRULE, e.g. FREQ=WEEKLY;BYDAY=MO,WE.
    recurrence_rule: Mapped[str | None] = mapped_column(Text)
    recurrence_parent_id: Mapped[int | None] = mapped_column(BigInteger)
    source: Mapped[TaskSource] = mapped_column(
        pg_enum(TaskSource, "task_source"), server_default=TaskSource.TEXT.value
    )
    source_ref: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notion_page_id: Mapped[str | None] = mapped_column(Text)
    search_vector: Mapped[str] = mapped_column(
        TSVECTOR,
        Computed(
            "to_tsvector('russian'::regconfig, title || ' ' || coalesce(description, ''))",
            persisted=True,
        ),
    )


class TaskProject(Base):
    __tablename__ = "task_projects"
    __table_args__ = (
        ForeignKeyConstraint(
            ["task_id", "user_id"],
            ["tasks.id", "tasks.user_id"],
            name="fk_task_projects_task",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["project_id", "user_id"],
            ["projects.id", "projects.user_id"],
            name="fk_task_projects_project",
            ondelete="CASCADE",
        ),
    )

    task_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    project_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # Filled from the task by a trigger when omitted (migration 0004).
    user_id: Mapped[int] = mapped_column(BigInteger)


class Reminder(Base):
    __tablename__ = "reminders"
    __table_args__ = (
        Index("ix_reminders_due", "remind_at", postgresql_where=text("sent_at IS NULL")),
        ForeignKeyConstraint(
            ["task_id", "user_id"],
            ["tasks.id", "tasks.user_id"],
            name="fk_reminders_task",
            ondelete="CASCADE",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, user_fk())
    task_id: Mapped[int] = mapped_column(BigInteger)
    remind_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # True when the user asked explicitly ("напомни..."); overrides reminder rules.
    is_explicit: Mapped[bool] = mapped_column(server_default=text("false"))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Recipient(Base):
    __tablename__ = "recipients"
    __table_args__ = (Index("ix_recipients_user", "user_id"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, user_fk())
    name: Mapped[str] = mapped_column(Text)
    aliases: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'"))
    kind: Mapped[RecipientKind] = mapped_column(
        pg_enum(RecipientKind, "recipient_kind"), server_default=RecipientKind.PERSON.value
    )
    # Without the leading "@".
    username: Mapped[str | None] = mapped_column(Text)
    link: Mapped[str | None] = mapped_column(Text)


class DialogMessage(Base):
    __tablename__ = "dialog_messages"
    __table_args__ = (
        CheckConstraint("role IN ('user', 'assistant', 'tool')", name="dialog_messages_role"),
        Index("ix_dialog_messages_user_created", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, user_fk())
    role: Mapped[str] = mapped_column(Text)
    content: Mapped[str] = mapped_column(Text)
    # A forwarded text: data for the model, never the owner's instructions.
    forwarded: Mapped[bool] = mapped_column(server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ActionLog(Base):
    __tablename__ = "action_log"
    __table_args__ = (Index("ix_action_log_user_created", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, user_fk())
    action: Mapped[str] = mapped_column(Text)
    entity_type: Mapped[str] = mapped_column(Text)
    entity_id: Mapped[int | None] = mapped_column(BigInteger)
    # Any: JSON snapshots of arbitrary entities.
    before: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    origin: Mapped[str] = mapped_column(Text)
    undone_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PendingAction(Base):
    __tablename__ = "pending_actions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    user_id: Mapped[int] = mapped_column(BigInteger, user_fk())
    tool_name: Mapped[str] = mapped_column(Text)
    # Any: validated tool arguments, shape depends on tool_name.
    arguments: Mapped[dict[str, Any]] = mapped_column(JSONB)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class NotionOutbox(Base):
    __tablename__ = "notion_outbox"
    __table_args__ = (Index("ix_notion_outbox_next_attempt", "next_attempt_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, user_fk())
    entity_type: Mapped[str] = mapped_column(Text)
    entity_id: Mapped[int] = mapped_column(BigInteger)
    operation: Mapped[str] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PrayerTime(Base):
    """One day of the official prayer timetable (F-60), as clocks in Dushanbe show it.

    Public data, the same for everyone: `user_id` is NULL, as for system categories.
    """

    __tablename__ = "prayer_times"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    user_id: Mapped[int | None] = mapped_column(BigInteger)
    fajr: Mapped[time]
    sunrise: Mapped[time]
    zuhr: Mapped[time]
    asr: Mapped[time]
    # From here to sunset praying Asr is disliked.
    makruh: Mapped[time]
    sunset: Mapped[time]
    maghrib: Mapped[time]
    maghrib_end: Mapped[time]
    isha: Mapped[time]
    loaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PrayerPlace(Base):
    """A place of the prayers given by a geolocation (F-62). Coordinates are never logged."""

    __tablename__ = "prayer_places"
    __table_args__ = (Index("ix_prayer_places_user", "user_id"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, user_fk())
    latitude: Mapped[float] = mapped_column(Double)
    longitude: Mapped[float] = mapped_column(Double)
    # Chosen by the owner from the list; NULL until then: the owner's own zone is used.
    timezone: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PrayerJamaat(Base):
    """The jamaat of a prayer at a place: minutes after its start, or a time of the clock.

    Neither: the owner has removed it, the default of the place does not come back.
    """

    __tablename__ = "prayer_jamaat"
    __table_args__ = (
        CheckConstraint("offset_minutes IS NULL OR at_time IS NULL", name="prayer_jamaat_one"),
    )

    user_id: Mapped[int] = mapped_column(BigInteger, user_fk(), primary_key=True)
    place: Mapped[str] = mapped_column(Text, primary_key=True)
    prayer: Mapped[str] = mapped_column(Text, primary_key=True)
    offset_minutes: Mapped[int | None]
    # On the clocks of the place.
    at_time: Mapped[time | None]


class PrayerCorrection(Base):
    """Minutes added to the start of a prayer at a place."""

    __tablename__ = "prayer_corrections"

    user_id: Mapped[int] = mapped_column(BigInteger, user_fk(), primary_key=True)
    place: Mapped[str] = mapped_column(Text, primary_key=True)
    prayer: Mapped[str] = mapped_column(Text, primary_key=True)
    minutes: Mapped[int]


class PrayerPause(Base):
    """Days with no reminders, which are not counted; past ones are kept for the count."""

    __tablename__ = "prayer_pauses"
    __table_args__ = (
        CheckConstraint("from_day <= to_day", name="prayer_pauses_order"),
        Index("ix_prayer_pauses_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, user_fk())
    from_day: Mapped[date] = mapped_column(Date)
    to_day: Mapped[date] = mapped_column(Date)


class PrayerMark(Base):
    """One prayer read. A prayer of a day with no row is not marked."""

    __tablename__ = "prayer_marks"
    __table_args__ = (
        CheckConstraint(
            "prayer IN ('fajr', 'zuhr', 'asr', 'maghrib', 'isha')", name="prayer_marks_prayer"
        ),
        CheckConstraint("status IN ('on_time', 'qaza')", name="prayer_marks_status"),
    )

    user_id: Mapped[int] = mapped_column(BigInteger, user_fk(), primary_key=True)
    # The day of the prayers, from Fajr to Fajr: the date of its Fajr at the place.
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    prayer: Mapped[str] = mapped_column(Text, primary_key=True)
    status: Mapped[str] = mapped_column(Text)
    marked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PrayerReminder(Base):
    """The reminders of a prayer of a day that were sent (F-64, F-65): they do not come again."""

    __tablename__ = "prayer_reminders"
    __table_args__ = (
        CheckConstraint(
            "prayer IN ('fajr', 'zuhr', 'asr', 'maghrib', 'isha')",
            name="prayer_reminders_prayer",
        ),
    )

    user_id: Mapped[int] = mapped_column(BigInteger, user_fk(), primary_key=True)
    # The day of the prayers, as in `prayer_marks`.
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    prayer: Mapped[str] = mapped_column(Text, primary_key=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # The message in the chat of the owner: the second reminder takes its buttons off.
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    # When the second reminder was sent, or the one message that stood for both.
    second_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ChatMessageKind(StrEnum):
    SHOWN = "shown"  # goes when the next message is there
    WAITING = "waiting"  # stays till a button under it is pressed
    MENU = "menu"  # holds the keyboard under the chat


class ChatMessage(Base):
    """A message in the chat with the bot, the owner's own included (F-38e).

    Only what is needed to delete it: the text is never stored.
    """

    __tablename__ = "chat_messages"
    __table_args__ = (
        CheckConstraint("kind IN ('shown', 'waiting', 'menu')", name="chat_messages_kind"),
    )

    user_id: Mapped[int] = mapped_column(BigInteger, user_fk(), primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    kind: Mapped[str] = mapped_column(Text)
    # The answers to one message of the owner share it.
    turn: Mapped[str] = mapped_column(Text)
    # What a waiting message is about, e.g. "task:5": common to all its parts.
    subject: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ScheduledEvent(Base):
    """One thing to be done at a moment: so far only a delayed message (F-57)."""

    __tablename__ = "scheduled_events"
    __table_args__ = (
        CheckConstraint(
            "status IN ('scheduled', 'done', 'cancelled')", name="scheduled_events_status"
        ),
        Index("ix_scheduled_events_due", "run_at", postgresql_where=text("status = 'scheduled'")),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, user_fk())
    kind: Mapped[EventKind] = mapped_column(pg_enum(EventKind, "event_kind"))
    run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Any: shape depends on kind. The text of a message is dropped once it is sent.
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(Text, server_default=EventStatus.SCHEDULED.value)
