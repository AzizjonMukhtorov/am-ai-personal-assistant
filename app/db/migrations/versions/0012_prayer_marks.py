"""The marks of the prayers (F-63).

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-31
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("user_settings", sa.Column("prayer_counted_from", sa.Date()))
    op.create_table(
        "prayer_marks",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("prayer", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("marked_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "prayer IN ('fajr', 'zuhr', 'asr', 'maghrib', 'isha')", name="prayer_marks_prayer"
        ),
        sa.CheckConstraint("status IN ('on_time', 'qaza')", name="prayer_marks_status"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="prayer_marks_user_id_fkey", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("user_id", "day", "prayer", name="prayer_marks_pkey"),
    )


def downgrade() -> None:
    op.drop_table("prayer_marks")
    op.drop_column("user_settings", "prayer_counted_from")
