"""Users, user settings and the 10 MVP categories.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-16
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CATEGORIES = [
    ("Teaching", "Преподавание"),
    ("Team Management", "Управление командой"),
    ("Development", "Программирование и IT-развитие"),
    ("Education Projects", "Разработка курсов и образовательных проектов"),
    ("Startup & Business", "Стартапы и бизнес"),
    ("Family", "Семья, жена, родители, домашние дела"),
    ("Finance", "Зарплата, расходы, кредиты, накопления"),
    ("Health & Fitness", "Здоровье, спорт, питание, сон"),
    ("Self-development", "Книги, английский, AI, личностный рост"),
    ("Personal", "Личные дела, документы, покупки, встречи, отдых"),
]


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("telegram_id", sa.BigInteger(), nullable=False, unique=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_table(
        "user_settings",
        sa.Column(
            "user_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("timezone", sa.Text(), server_default="Asia/Dushanbe", nullable=False),
        sa.Column("storage_language", sa.Text(), server_default="ru", nullable=False),
        sa.Column(
            "morning_briefing_enabled", sa.Boolean(), server_default=sa.true(), nullable=False
        ),
        sa.Column("morning_briefing_time", sa.Time(), server_default="08:00", nullable=False),
        sa.Column(
            "evening_briefing_enabled", sa.Boolean(), server_default=sa.true(), nullable=False
        ),
        sa.Column("evening_briefing_time", sa.Time(), server_default="20:00", nullable=False),
        sa.Column("weekly_report_enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("weekly_report_weekday", sa.SmallInteger(), server_default="7", nullable=False),
        sa.Column("weekly_report_time", sa.Time(), server_default="19:00", nullable=False),
        sa.Column("monthly_report_enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("monthly_report_day", sa.SmallInteger(), server_default="1", nullable=False),
        sa.Column("monthly_report_time", sa.Time(), server_default="09:00", nullable=False),
        sa.Column("default_reminder_minutes", sa.Integer(), server_default="30", nullable=False),
        sa.Column("notion_enabled", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("notion_tasks_db_id", sa.Text()),
        sa.Column("notion_projects_db_id", sa.Text()),
        sa.Column("notion_reports_page_id", sa.Text()),
        sa.Column("notion_last_sync_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("weekly_report_weekday BETWEEN 1 AND 7", name="weekly_report_weekday"),
        sa.CheckConstraint("monthly_report_day BETWEEN 1 AND 28", name="monthly_report_day"),
    )
    categories = op.create_table(
        "categories",
        sa.Column("id", sa.Integer(), primary_key=True),
        # No FK: system categories (user_id NULL) must survive user cleanup.
        # Per-user categories (SaaS) will add the constraint.
        sa.Column("user_id", sa.BigInteger()),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text()),
        sa.Column("sort_order", sa.Integer(), server_default="0", nullable=False),
    )
    op.bulk_insert(
        categories,
        [
            {"name": name, "description": description, "sort_order": order}
            for order, (name, description) in enumerate(CATEGORIES, start=1)
        ],
    )


def downgrade() -> None:
    op.drop_table("categories")
    op.drop_table("user_settings")
    op.drop_table("users")
