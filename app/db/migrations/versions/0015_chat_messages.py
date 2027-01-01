"""The messages in the chat with the bot, to delete the outdated ones (F-38e).

Revision ID: 0015
Revises: 0014
Create Date: 2027-01-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "chat_messages",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("turn", sa.Text(), nullable=False),
        sa.Column("subject", sa.Text()),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("kind IN ('shown', 'waiting', 'menu')", name="chat_messages_kind"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="chat_messages_user_id_fkey", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("user_id", "message_id", name="chat_messages_pkey"),
    )


def downgrade() -> None:
    op.drop_table("chat_messages")
