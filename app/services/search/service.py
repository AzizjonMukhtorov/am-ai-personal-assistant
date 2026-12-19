"""Full-text search over the user's tasks (PostgreSQL, `russian`).

`tasks.search_vector` holds the stemmed title and description, so «отчёт»
finds «отчёта»; «отчет» without «ё» finds it too. The query is
plain text: every word must match, operators like `&` or `!` mean nothing.
"""

from app.config import SEARCH_LIMIT
from app.db.models import Task
from app.services.errors import InvalidInput
from app.services.uow import UnitOfWork


async def search_text(uow: UnitOfWork, query: str, *, limit: int = SEARCH_LIMIT) -> list[Task]:
    """The user's active tasks matching `query`, best match first, at most `limit`."""
    if limit < 1:
        raise InvalidInput("limit must be positive")
    if not query.strip():
        return []
    return await uow.tasks.search(query, limit)
