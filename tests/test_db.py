"""F-03: database connection, Alembic migrations, Docker Compose layout."""

import asyncio
from pathlib import Path

import yaml
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.db.session import create_engine, create_session_factory

ROOT = Path(__file__).resolve().parent.parent


def alembic_config(database_url: str) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url)
    return config


def current_revision(database_url: str) -> str | None:
    async def read() -> str | None:
        engine = create_async_engine(database_url)
        try:
            async with engine.connect() as connection:
                return await connection.run_sync(
                    lambda sync: MigrationContext.configure(sync).get_current_revision()
                )
        finally:
            await engine.dispose()

    return asyncio.run(read())


async def test_session_connects(database_url: str) -> None:
    engine = create_engine(database_url)
    try:
        session_factory = create_session_factory(engine)
        async with session_factory() as session:
            result = await session.execute(text("SELECT 1"))
            assert result.scalar_one() == 1
    finally:
        await engine.dispose()


def test_migrations_upgrade_and_downgrade(database_url: str) -> None:
    config = alembic_config(database_url)
    head = ScriptDirectory.from_config(config).get_current_head()
    assert head is not None, "there must be at least one migration"

    command.upgrade(config, "head")
    assert current_revision(database_url) == head

    command.downgrade(config, "base")
    assert current_revision(database_url) is None

    # Leave the schema migrated for later tests.
    command.upgrade(config, "head")
    assert current_revision(database_url) == head


def test_compose_does_not_publish_database_port() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert {"app", "db"} <= set(services)
    assert "ports" not in services["db"], "PostgreSQL must stay inside the Docker network"
    assert services["db"]["image"].startswith("postgres:")
