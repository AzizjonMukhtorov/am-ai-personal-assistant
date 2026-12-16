"""Shared fixtures.

Database tests run against PostgreSQL: `TEST_DATABASE_URL` if set
(postgresql+asyncpg://...), otherwise a throwaway container via testcontainers.
"""

import os
from collections.abc import Iterator

import pytest


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        yield url
        return

    # The container is stopped by the context manager; the Ryuk reaper
    # would only add an extra image to pull.
    os.environ.setdefault("TESTCONTAINERS_RYUK_DISABLED", "true")
    from testcontainers.postgres import PostgresContainer

    with PostgresContainer("postgres:16-alpine", driver="asyncpg") as postgres:
        yield postgres.get_connection_url()
