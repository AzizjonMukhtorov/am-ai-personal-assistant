"""F-26 review: an archived namesake and over-long names do not break the buttons.

An archived project with the offered name cannot be created again: «Создать»
answers with `PROJECT_ARCHIVED` and keeps the offer open for «Выбрать» / «Без
проекта». A service error on any button gets an answer instead of escaping the
handler. A name longer than `PROJECT_NAME_MAX` is offered without «Создать», and
every button answer fits Telegram's 200 characters.
"""

from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot import texts
from app.config import PROJECT_NAME_MAX
from app.db.models import PendingAction, Project, ProjectStatus
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    callback_data,
    make_project,
    migrated,
    project_links,
    session_factory,
)
from tests.test_unknown_project import (
    ProjectHarness,
    all_projects,
    offered,
    only_task,
    pending_count,
)

# Telegram's limit for answerCallbackQuery text.
CALLBACK_ANSWER_MAX = 200


async def archive(factory: async_sessionmaker[AsyncSession], project_id: int) -> None:
    async with factory() as session:
        await session.execute(
            update(Project).where(Project.id == project_id).values(status=ProjectStatus.ARCHIVED)
        )
        await session.commit()


async def offer_row(factory: async_sessionmaker[AsyncSession]) -> PendingAction:
    async with factory() as session:
        [row] = (await session.scalars(select(PendingAction))).all()
        return row


def pending_hex(data: str) -> str:
    return data.split(":")[2]


# --- archived namesake --------------------------------------------------------------------------


async def test_create_press_with_an_archived_namesake_says_so_and_keeps_the_offer(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    old = await make_project(session_factory, "Юпитер")
    await archive(session_factory, old)
    harness = await offered(session_factory, "Юпитер")

    await harness.press(harness.button("proj:new:"))

    assert harness.answers()[-1] == texts.PROJECT_ARCHIVED
    assert [project.id for project in await all_projects(session_factory)] == [old]
    task = await only_task(session_factory)
    assert await project_links(session_factory, task.id) == []
    assert (await offer_row(session_factory)).resolved_at is None
    assert harness.edits() == []


async def test_offer_with_an_archived_namesake_still_takes_none(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    old = await make_project(session_factory, "Юпитер")
    await archive(session_factory, old)
    harness = await offered(session_factory, "Юпитер")
    await harness.press(harness.button("proj:new:"))

    await harness.press(harness.button("proj:none:"))

    assert await pending_count(session_factory) == 0
    assert harness.edits()[-1].reply_markup is None


async def test_confirm_button_on_a_failing_offer_gets_an_answer(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    old = await make_project(session_factory, "Юпитер")
    await archive(session_factory, old)
    harness = await offered(session_factory, "Юпитер")
    pending_id = UUID(hex=pending_hex(harness.button("proj:new:")))

    await harness.press(f"confirm:{pending_id}")

    assert harness.answers()[-1] == texts.BUTTON_FAILED
    assert [project.id for project in await all_projects(session_factory)] == [old]
    assert (await offer_row(session_factory)).resolved_at is None


# --- name length --------------------------------------------------------------------------------


async def test_too_long_name_is_offered_without_create(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    name = "Ю" * (PROJECT_NAME_MAX + 1)

    harness = await offered(session_factory, name)

    task = await only_task(session_factory)
    assert task.title == "Лого"
    [offer] = harness.offers()
    actions = {d.split(":")[1] for d in callback_data(offer)}
    assert actions == {"pick", "none"}
    assert name not in offer.text


async def test_forged_create_of_a_too_long_name_creates_nothing(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    harness = await offered(session_factory, "Ю" * (PROJECT_NAME_MAX + 1))
    forged = f"proj:new:{pending_hex(harness.button('proj:none:'))}"

    await harness.press(forged)

    assert await all_projects(session_factory) == []
    assert harness.answers()[-1] == texts.BUTTON_FAILED
    assert await pending_count(session_factory) == 1


async def test_longest_allowed_name_is_created_and_answers_fit_telegram(
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    name = "Ю" * PROJECT_NAME_MAX
    harness: ProjectHarness = await offered(session_factory, name)

    await harness.press(harness.button("proj:new:"))

    [project] = await all_projects(session_factory)
    assert project.name == name
    task = await only_task(session_factory)
    assert await project_links(session_factory, task.id) == [project.id]
    assert all(len(answer) <= CALLBACK_ANSWER_MAX for answer in harness.answers())
