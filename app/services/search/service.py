"""Search over the user's tasks: by words and by filters.

`tasks.search_vector` holds the stemmed title and description (PostgreSQL,
`russian`), so «отчёт» finds «отчёта»; «отчет» without «ё» finds it too. The
query is plain text: every word must match, operators like `&` or `!` mean
nothing. The query may come from the model, so its bounds are checked here.

`search_tasks` runs the filters the model made of a question. Values inside one
filter are alternatives, different filters must all match. Days of the period
are whole days of the user's time zone.
"""

from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.config import SEARCH_LIMIT, SEARCH_MAX_QUERY_LENGTH
from app.db.models import Task, TaskStatus
from app.services.dates import DATE_ONLY, parse_iso_moment, user_timezone
from app.services.errors import InvalidInput, UnknownProject
from app.services.projects.service import match_projects
from app.services.search.similar import same_title, similarity
from app.services.tasks.repository import OPEN_STATUSES, TaskFilter
from app.services.tools import Period, SearchTasksArgs
from app.services.uow import UnitOfWork

OVERDUE = "overdue"


async def search_text(
    uow: UnitOfWork, query: str, *, limit: int = SEARCH_LIMIT, title_only: bool = False
) -> list[Task]:
    """The user's active tasks matching `query`, best match first, at most `limit`."""
    if not 1 <= limit <= SEARCH_LIMIT:
        raise InvalidInput(f"limit must be from 1 to {SEARCH_LIMIT}")
    _check_query(query)
    if not query.strip():
        return []
    return await uow.tasks.search(query, limit, title_only=title_only)


async def similar_tasks(
    uow: UnitOfWork, query: str, *, limit: int, statuses: Sequence[TaskStatus] = ()
) -> list[Task]:
    """Active tasks whose titles look like `query`, closest first: a guess to ask about."""
    _check_query(query)
    scored = [
        (similarity(query, title), task_id) for task_id, title in await uow.tasks.titles(statuses)
    ]
    best = sorted((each for each in scored if each[0] > 0), reverse=True)[:limit]
    found = [await uow.tasks.get_active(task_id) for _, task_id in best]
    return [task for task in found if task is not None]


async def namesakes(uow: UnitOfWork, title: str) -> list[Task]:
    """Open tasks with this very title, newest first."""
    titles = await uow.tasks.titles(OPEN_STATUSES)
    found = [await uow.tasks.get_active(id_) for id_, each in titles if same_title(title, each)]
    return [task for task in found if task is not None]


async def search_tasks(uow: UnitOfWork, args: SearchTasksArgs) -> list[Task]:
    """The user's active tasks matching every given filter, at most `args.limit`.

    With keywords title matches come first, the best ones ahead, otherwise the soonest due date,
    tasks without one last. An unknown project or category is InvalidInput:
    ignoring it would answer another question.
    """
    if args.keywords is not None:
        _check_query(args.keywords)
    due_from, due_before = _period(args.period, await user_timezone(uow))
    projects, unknown = await match_projects(uow, args.projects)
    if unknown:
        raise UnknownProject(f"unknown projects: {len(unknown)}")
    return await uow.tasks.find(
        TaskFilter(
            due_from=due_from,
            due_before=due_before,
            statuses=[TaskStatus(status) for status in args.status if status != OVERDUE],
            overdue_at=uow.clock.now() if OVERDUE in args.status else None,
            project_ids=[project.id for project in projects],
            category_ids=await _category_ids(uow, args.categories),
            keywords=args.keywords,
            kind=args.kind,
        ),
        args.limit,
    )


def _check_query(query: str) -> None:
    if len(query) > SEARCH_MAX_QUERY_LENGTH:
        raise InvalidInput(f"query is longer than {SEARCH_MAX_QUERY_LENGTH} characters")
    # PostgreSQL text cannot hold NUL: without this check the database fails.
    if "\x00" in query:
        raise InvalidInput("query contains a NUL character")


def _period(period: Period | None, zone: ZoneInfo) -> tuple[datetime | None, datetime | None]:
    """The period as a half-open UTC range: from inclusive, before exclusive."""
    if period is None:
        return None, None
    try:
        start = _bound(period.from_, zone, end=False) if period.from_ is not None else None
        before = _bound(period.to, zone, end=True) if period.to is not None else None
    except (ValueError, OverflowError):  # a year at the edge of what datetime holds
        raise InvalidInput("period is out of range") from None
    if start is not None and before is not None and start >= before:
        raise InvalidInput("period ends before it starts")
    return start, before


def _bound(value: str, zone: ZoneInfo, *, end: bool) -> datetime:
    """One side of the period in UTC; `end` gives the first moment after it."""
    if DATE_ONLY.fullmatch(value):
        day = date.fromisoformat(value) + timedelta(days=1 if end else 0)
        return datetime.combine(day, time.min, tzinfo=zone).astimezone(UTC)
    # Due times are whole seconds, so the next second is the first one outside.
    return parse_iso_moment(value, zone) + timedelta(seconds=1 if end else 0)


async def _category_ids(uow: UnitOfWork, names: list[str]) -> list[int]:
    """Category IDs by name, ignoring case; a system and an own namesake both count."""
    if not names:
        return []
    wanted = {name.casefold() for name in names}
    found = [c for c in await uow.categories.list_all() if c.name.casefold() in wanted]
    if {category.name.casefold() for category in found} != wanted:
        raise InvalidInput("unknown category")
    return [category.id for category in found]
