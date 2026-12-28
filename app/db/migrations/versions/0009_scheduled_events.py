"""Scheduled events: delayed messages.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

event_kind = postgresql.ENUM(
    "reminder",
    "briefing_morning",
    "briefing_evening",
    "report_weekly",
    "report_monthly",
    "delayed_message",
    name="event_kind",
    create_type=False,
)


def upgrade() -> None:
    event_kind.create(op.get_bind())
    op.create_table(
        "scheduled_events",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "user_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", event_kind, nullable=False),
        sa.Column("run_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="scheduled"),
        sa.CheckConstraint(
            "status IN ('scheduled', 'done', 'cancelled')", name="scheduled_events_status"
        ),
    )
    op.create_index(
        "ix_scheduled_events_due",
        "scheduled_events",
        ["run_at"],
        postgresql_where=sa.text("status = 'scheduled'"),
    )


def downgrade() -> None:
    op.drop_table("scheduled_events")
    event_kind.drop(op.get_bind())
