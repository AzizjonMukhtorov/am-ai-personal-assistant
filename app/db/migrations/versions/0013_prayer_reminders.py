"""The sent reminders of the prayers (F-64).

Revision ID: 0013
Revises: 0012
Create Date: 2027-01-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "prayer_reminders",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("prayer", sa.Text(), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("message_id", sa.BigInteger()),
        sa.CheckConstraint(
            "prayer IN ('fajr', 'zuhr', 'asr', 'maghrib', 'isha')",
            name="prayer_reminders_prayer",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="prayer_reminders_user_id_fkey", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("user_id", "day", "prayer", name="prayer_reminders_pkey"),
    )


def downgrade() -> None:
    op.drop_table("prayer_reminders")
