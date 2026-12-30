"""The official prayer timetable (F-60).

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TIMES = (
    "fajr",
    "sunrise",
    "zuhr",
    "asr",
    "makruh",
    "sunset",
    "maghrib",
    "maghrib_end",
    "isha",
)


def upgrade() -> None:
    op.create_table(
        "prayer_times",
        sa.Column("day", sa.Date(), nullable=False),
        # NULL: public data shared by everyone.
        sa.Column("user_id", sa.BigInteger()),
        *(sa.Column(name, sa.Time(), nullable=False) for name in TIMES),
        sa.Column(
            "loaded_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("day", name="prayer_times_pkey"),
    )


def downgrade() -> None:
    op.drop_table("prayer_times")
