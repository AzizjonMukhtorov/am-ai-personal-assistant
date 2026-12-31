"""The settings of the prayers (F-62).

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-31
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _user_id() -> sa.Column[int]:
    return sa.Column("user_id", sa.BigInteger(), nullable=False)


def _user_key(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["user_id"], ["users.id"], name=f"{table}_user_id_fkey", ondelete="CASCADE"
    )


def upgrade() -> None:
    op.add_column(
        "user_settings",
        sa.Column("prayer_enabled", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column("user_settings", sa.Column("prayer_enabled_at", sa.DateTime(timezone=True)))
    op.add_column(
        "user_settings",
        sa.Column("prayer_place", sa.Text(), server_default="dushanbe", nullable=False),
    )
    op.add_column(
        "user_settings",
        sa.Column(
            "prayer_muted",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
    )
    op.create_table(
        "prayer_places",
        sa.Column("id", sa.BigInteger(), nullable=False),
        _user_id(),
        sa.Column("latitude", sa.Double(), nullable=False),
        sa.Column("longitude", sa.Double(), nullable=False),
        sa.Column("timezone", sa.Text()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        _user_key("prayer_places"),
        sa.PrimaryKeyConstraint("id", name="prayer_places_pkey"),
    )
    op.create_index("ix_prayer_places_user", "prayer_places", ["user_id"])
    op.create_table(
        "prayer_jamaat",
        _user_id(),
        sa.Column("place", sa.Text(), nullable=False),
        sa.Column("prayer", sa.Text(), nullable=False),
        sa.Column("offset_minutes", sa.Integer()),
        sa.Column("at_time", sa.Time()),
        sa.CheckConstraint("offset_minutes IS NULL OR at_time IS NULL", name="prayer_jamaat_one"),
        _user_key("prayer_jamaat"),
        sa.PrimaryKeyConstraint("user_id", "place", "prayer", name="prayer_jamaat_pkey"),
    )
    op.create_table(
        "prayer_corrections",
        _user_id(),
        sa.Column("place", sa.Text(), nullable=False),
        sa.Column("prayer", sa.Text(), nullable=False),
        sa.Column("minutes", sa.Integer(), nullable=False),
        _user_key("prayer_corrections"),
        sa.PrimaryKeyConstraint("user_id", "place", "prayer", name="prayer_corrections_pkey"),
    )
    op.create_table(
        "prayer_pauses",
        sa.Column("id", sa.BigInteger(), nullable=False),
        _user_id(),
        sa.Column("from_day", sa.Date(), nullable=False),
        sa.Column("to_day", sa.Date(), nullable=False),
        sa.CheckConstraint("from_day <= to_day", name="prayer_pauses_order"),
        _user_key("prayer_pauses"),
        sa.PrimaryKeyConstraint("id", name="prayer_pauses_pkey"),
    )
    op.create_index("ix_prayer_pauses_user", "prayer_pauses", ["user_id"])


def downgrade() -> None:
    for table in ("prayer_pauses", "prayer_corrections", "prayer_jamaat", "prayer_places"):
        op.drop_table(table)
    for column in ("prayer_muted", "prayer_place", "prayer_enabled_at", "prayer_enabled"):
        op.drop_column("user_settings", column)
