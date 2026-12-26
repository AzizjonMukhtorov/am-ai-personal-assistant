"""The answer to «Подключить Notion» must not say that tasks are not carried over (F-50)."""

import pytest

from app.bot.handlers.settings import _connection_text
from app.services.results import NotionConnection


@pytest.mark.parametrize("created", [["Проекты", "Задачи"], []], ids=["created", "found"])
def test_a_new_connection_says_that_tasks_are_carried_over(created: list[str]) -> None:
    answer = _connection_text(NotionConnection(created=created), was_connected=False)

    assert "Задачи и проекты переносятся в них сами." in answer
    assert "пока не переносятся" not in answer
    assert "следующем обновлении" not in answer
