"""Full-text search over the user's tasks (PostgreSQL, `russian`).

`tasks.search_vector` holds the stemmed title and description, so «отчёт»
finds «отчёта»; «отчет» without «ё» finds it too. The query is
plain text: every word must match, operators like `&` or `!` mean nothing.
The query may come from the model, so its bounds are checked here.
"""

from app.config import SEARCH_LIMIT, SEARCH_MAX_QUERY_LENGTH
from app.db.models import Task
from app.services.errors import InvalidInput
from app.services.uow import UnitOfWork


async def search_text(uow: UnitOfWork, query: str, *, limit: int = SEARCH_LIMIT) -> list[Task]:
    """The user's active tasks matching `query`, best match first, at most `limit`."""
    if not 1 <= limit <= SEARCH_LIMIT:
        raise InvalidInput(f"limit must be from 1 to {SEARCH_LIMIT}")
    if len(query) > SEARCH_MAX_QUERY_LENGTH:
        raise InvalidInput(f"query is longer than {SEARCH_MAX_QUERY_LENGTH} characters")
    # PostgreSQL text cannot hold NUL: without this check the database fails.
    if "\x00" in query:
        raise InvalidInput("query contains a NUL character")
    if not query.strip():
        return []
    return await uow.tasks.search(query, limit)
