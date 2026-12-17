"""Tasks, projects, reminders, action log, pending actions and Notion outbox.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-17
"""

from collections.abc import Sequence
from datetime import datetime

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ENUMS = {
    "task_status": ("todo", "in_progress", "done", "cancelled"),
    "task_priority": ("high", "medium", "low"),
    "task_kind": ("task", "meeting"),
    "task_source": ("text", "voice", "forwarded"),
    "project_status": ("active", "archived"),
}


def enum(name: str) -> postgresql.ENUM:
    return postgresql.ENUM(*ENUMS[name], name=name, create_type=False)


def user_id_column() -> sa.Column[int]:
    return sa.Column(
        "user_id",
        sa.BigInteger(),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )


def timestamp(name: str) -> sa.Column[datetime]:
    return sa.Column(name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


def upgrade() -> None:
    bind = op.get_bind()
    for name, values in ENUMS.items():
        postgresql.ENUM(*values, name=name).create(bind)

    op.create_table(
        "projects",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        user_id_column(),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column(
            "aliases", postgresql.ARRAY(sa.Text()), server_default=sa.text("'{}'"), nullable=False
        ),
        sa.Column("default_category_id", sa.Integer(), sa.ForeignKey("categories.id")),
        sa.Column("status", enum("project_status"), server_default="active", nullable=False),
        sa.Column("description", sa.Text()),
        sa.Column("notion_page_id", sa.Text()),
        timestamp("created_at"),
        timestamp("updated_at"),
    )
    op.create_index(
        "uq_projects_user_lower_name",
        "projects",
        ["user_id", sa.text("lower(name)")],
        unique=True,
    )

    op.create_table(
        "tasks",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        user_id_column(),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("description", sa.Text()),
        sa.Column("status", enum("task_status"), server_default="todo", nullable=False),
        sa.Column("priority", enum("task_priority"), server_default="medium", nullable=False),
        sa.Column("kind", enum("task_kind"), server_default="task", nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True)),
        sa.Column("due_has_time", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("category_id", sa.Integer(), sa.ForeignKey("categories.id"), nullable=False),
        sa.Column("recurrence_rule", sa.Text()),
        sa.Column(
            "recurrence_parent_id",
            sa.BigInteger(),
            sa.ForeignKey("tasks.id", ondelete="SET NULL"),
        ),
        sa.Column("source", enum("task_source"), server_default="text", nullable=False),
        sa.Column("source_ref", sa.Text()),
        timestamp("created_at"),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        timestamp("updated_at"),
        sa.Column("archived_at", sa.DateTime(timezone=True)),
        sa.Column("notion_page_id", sa.Text()),
        sa.Column(
            "search_vector",
            postgresql.TSVECTOR(),
            sa.Computed(
                "to_tsvector('russian'::regconfig, title || ' ' || coalesce(description, ''))",
                persisted=True,
            ),
            nullable=False,
        ),
        sa.CheckConstraint("kind <> 'meeting' OR due_has_time", name="meeting_has_time"),
    )
    op.create_index("ix_tasks_search_vector", "tasks", ["search_vector"], postgresql_using="gin")
    op.create_index(
        "ix_tasks_user_status_due",
        "tasks",
        ["user_id", "status", "due_at"],
        postgresql_where=sa.text("archived_at IS NULL"),
    )
    op.create_index("ix_tasks_user_updated", "tasks", ["user_id", "updated_at"])
    op.create_index(
        "uq_tasks_notion_page_id",
        "tasks",
        ["notion_page_id"],
        unique=True,
        postgresql_where=sa.text("notion_page_id IS NOT NULL"),
    )

    op.create_table(
        "task_projects",
        sa.Column(
            "task_id",
            sa.BigInteger(),
            sa.ForeignKey("tasks.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "project_id",
            sa.BigInteger(),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            primary_key=True,
        ),
    )

    op.create_table(
        "reminders",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        user_id_column(),
        sa.Column(
            "task_id",
            sa.BigInteger(),
            sa.ForeignKey("tasks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("remind_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("is_explicit", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "ix_reminders_due", "reminders", ["remind_at"], postgresql_where=sa.text("sent_at IS NULL")
    )

    op.create_table(
        "action_log",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        user_id_column(),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("entity_type", sa.Text(), nullable=False),
        sa.Column("entity_id", sa.BigInteger()),
        sa.Column("before", postgresql.JSONB()),
        sa.Column("after", postgresql.JSONB()),
        sa.Column("origin", sa.Text(), nullable=False),
        sa.Column("undone_at", sa.DateTime(timezone=True)),
        timestamp("created_at"),
    )
    op.create_index("ix_action_log_user_created", "action_log", ["user_id", "created_at"])

    op.create_table(
        "pending_actions",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.func.gen_random_uuid(),
        ),
        user_id_column(),
        sa.Column("tool_name", sa.Text(), nullable=False),
        sa.Column("arguments", postgresql.JSONB(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
    )

    op.create_table(
        "notion_outbox",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        user_id_column(),
        sa.Column("entity_type", sa.Text(), nullable=False),
        sa.Column("entity_id", sa.BigInteger(), nullable=False),
        sa.Column("operation", sa.Text(), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        timestamp("next_attempt_at"),
        sa.Column("last_error", sa.Text()),
        timestamp("created_at"),
    )
    op.create_index("ix_notion_outbox_next_attempt", "notion_outbox", ["next_attempt_at"])


def downgrade() -> None:
    op.drop_table("notion_outbox")
    op.drop_table("pending_actions")
    op.drop_table("action_log")
    op.drop_table("reminders")
    op.drop_table("task_projects")
    op.drop_table("tasks")
    op.drop_table("projects")
    bind = op.get_bind()
    for name in reversed(ENUMS):
        postgresql.ENUM(name=name).drop(bind)
