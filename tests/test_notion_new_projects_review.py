"""Review of F-54: the page of a project whose answer was lost, when nothing names its author."""

import httpx
import pytest

from tests.test_notion_new_projects import projects
from tests.test_notion_poll import Polled, factory, migrated, title
from tests.test_notion_poll import world as poll_world

__all__ = ["factory", "migrated", "poll_world"]  # fixtures of other tests


@pytest.fixture
def world(poll_world: Polled) -> Polled:
    return poll_world


async def test_a_lost_page_renamed_is_not_taken_while_the_bot_looks_for_it(world: Polled) -> None:
    """Notion may leave the author out, and the title no longer tells whose page it is."""
    project_id = await world.add_project("Юпитер")
    world.fake.fail("POST", "/v1/pages", error=httpx.ReadTimeout, after=True)
    await world.sync.run_once()
    [lost] = world.fake.of("Проекты")
    world.edits.edit(lost["id"], Название=title("Сатурн"))

    for restarted in (False, True, False):
        if restarted:
            world.sync = world.worker()
        assert await world.poll() == 0
        assert [project.id for project in await projects(world)] == [project_id]

    # Then the project gets a page of its own, and only one.
    for _ in range(3):
        await world.later()
        await world.poll()
    project = await world.project(project_id)
    assert (project.name, project.notion_page_id is not None) == ("Юпитер", True)
    assert project.notion_page_id != lost["id"]
    assert len(world.fake.of("Проекты")) == 2
