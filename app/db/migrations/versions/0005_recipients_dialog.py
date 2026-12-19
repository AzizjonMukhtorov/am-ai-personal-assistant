"""Recipients and dialog history, read by the AI context.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-19
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RECIPIENT_KIND = ("person", "group")


def user_id_column() -> sa.Column[int]:
    return sa.Column(
        "user_id",
        sa.BigInteger(),
        sa.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )


def upgrade() -> None:
    postgresql.ENUM(*RECIPIENT_KIND, name="recipient_kind").create(op.get_bind())

    op.create_table(
        "recipients",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        user_id_column(),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column(
            "aliases", postgresql.ARRAY(sa.Text()), server_default=sa.text("'{}'"), nullable=False
        ),
        sa.Column(
            "kind",
            postgresql.ENUM(*RECIPIENT_KIND, name="recipient_kind", create_type=False),
            server_default="person",
            nullable=False,
        ),
        sa.Column("username", sa.Text()),
        sa.Column("link", sa.Text()),
    )
    op.create_index("ix_recipients_user", "recipients", ["user_id"])

    op.create_table(
        "dialog_messages",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        user_id_column(),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("role IN ('user', 'assistant', 'tool')", name="dialog_messages_role"),
    )
    op.create_index("ix_dialog_messages_user_created", "dialog_messages", ["user_id", "created_at"])


def downgrade() -> None:
    op.drop_table("dialog_messages")
    op.drop_table("recipients")
    postgresql.ENUM(name="recipient_kind").drop(op.get_bind())
