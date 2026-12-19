"""Close the due date question after the next message.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-19
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("due_question_closed_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("tasks", "due_question_closed_at")
