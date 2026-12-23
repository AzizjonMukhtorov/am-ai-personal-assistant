"""F-38c: buttons of a task card.

«Изменить» turns the card's buttons into a menu: due date, priority, category, project.
A choice changes that field only and redraws the card, whose «Отменить» reverts it.
«Выполнено» acts at once, «Удалить» asks first. The model is never involved.
"""

from datetime import date, datetime, timedelta
from typing import Any

import pytest
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageReplyMarkup,
    EditMessageText,
    SendMessage,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.client import AIReply
from app.bot.keyboards import calendar_keyboard, task_card_keyboard
from app.db.models import (
    ActionLog,
    Project,
    ProjectStatus,
    Task,
    TaskKind,
    TaskPriority,
    TaskProject,
    TaskStatus,
)
from tests.test_search import stranger_id
from tests.test_search_tasks import add
from tests.test_text_message import (  # noqa: F401 - pytest fixtures
    DUSHANBE,
    FakeAI,
    Harness,
    all_tasks,
    calls_reply,
    create,
    make_project,
    migrated,
    session_factory,
)
from tests.test_whitelist import OWNER_ID

Factory = async_sessionmaker[AsyncSession]
BIGGEST = 2**63 - 1


def day(offset: int) -> date:
    return datetime.now(DUSHANBE).date() + timedelta(days=offset)


def local(task: Task) -> datetime:
    assert task.due_at is not None
    return task.due_at.astimezone(DUSHANBE)


class Card:
    """A task card in the chat: presses its buttons and follows the edits of the message."""

    def __init__(self, factory: Factory, task_id: int, *, can_complete: bool = True) -> None:
        self.harness = Harness(factory, FakeAI(AIReply(ok=False, error="модель недоступна")))
        self.text = "card"
        self.markup: InlineKeyboardMarkup | None = task_card_keyboard(
            task_id=task_id, action_log_id=None, can_complete=can_complete
        )

    @classmethod
    def sent(cls, harness: Harness, message: SendMessage) -> "Card":
        card = cls.__new__(cls)
        card.harness, card.text = harness, message.text
        assert isinstance(message.reply_markup, InlineKeyboardMarkup)
        card.markup = message.reply_markup
        return card

    def buttons(self) -> list[InlineKeyboardButton]:
        return [b for row in self.markup.inline_keyboard for b in row] if self.markup else []

    def labels(self) -> list[str]:
        return [button.text for button in self.buttons()]

    async def press(self, *labels: str) -> None:
        """Press buttons one after another by label; «✓ » before a label does not matter."""
        for label in labels:
            [data] = [b.callback_data for b in self.buttons() if b.text.removeprefix("✓ ") == label]
            assert data is not None
            await self.press_data(data)

    async def press_data(self, data: str) -> None:
        requests = self.harness.telegram.requests
        seen = len(requests)
        message: dict[str, Any] = {
            "message_id": 1,
            "date": 1_700_000_000,
            "chat": {"id": OWNER_ID, "type": "private"},
            "from": {"id": 1, "is_bot": True, "first_name": "Bot"},
            "text": self.text,
        }
        if self.markup is not None:
            message["reply_markup"] = self.markup.model_dump(exclude_none=True)
        await self.harness.dispatcher.feed_raw_update(
            self.harness.bot,
            {
                "update_id": 1000 + seen,
                "callback_query": {
                    "id": "cb",
                    "from": {"id": OWNER_ID, "is_bot": False, "first_name": "Test"},
                    "chat_instance": "ci-1",
                    "data": data,
                    "message": message,
                },
            },
        )
        new = requests[seen:]
        # Telegram shows a spinner until the press is answered.
        assert len([r for r in new if isinstance(r, AnswerCallbackQuery)]) == 1
        for request in new:
            if isinstance(request, EditMessageText):
                self.text = request.text
            if isinstance(request, EditMessageText | EditMessageReplyMarkup):
                self.markup = request.reply_markup

    def toast(self) -> str:
        answers = [r for r in self.harness.telegram.requests if isinstance(r, AnswerCallbackQuery)]
        return answers[-1].text or ""


async def load(factory: Factory, task_id: int) -> dict[str, Any]:
    """The task's columns and projects, without the time of the last change."""
    async with factory() as session:
        task = (await session.scalars(select(Task).where(Task.id == task_id))).one()
        columns = {c.key: getattr(task, c.key) for c in Task.__mapper__.column_attrs}
        links = await session.scalars(
            select(TaskProject.project_id).where(TaskProject.task_id == task_id)
        )
        columns["projects"] = sorted(links)
    columns.pop("updated_at")
    return columns


async def get(factory: Factory, task_id: int) -> Task:
    async with factory() as session:
        return (await session.scalars(select(Task).where(Task.id == task_id))).one()


async def log_count(factory: Factory) -> int:
    async with factory() as session:
        return await session.scalar(select(func.count()).select_from(ActionLog)) or 0


def changed(before: dict[str, Any], after: dict[str, Any]) -> set[str]:
    return {name for name in before if before[name] != after[name]}


# --- the card ---------------------------------------------------------------------------------


async def test_new_task_card_has_all_buttons(session_factory: Factory) -> None:  # noqa: F811
    harness = Harness(session_factory, FakeAI(calls_reply(create("Хлеб"))))
    await harness.say("купить хлеб")

    card = Card.sent(harness, harness.cards()[0])

    assert card.labels() == ["Отменить", "Изменить", "Выполнено", "Удалить"]


async def test_closed_task_card_cannot_be_completed_again(
    session_factory: Factory,  # noqa: F811
) -> None:
    card = Card(session_factory, await add(session_factory, "Хлеб"))

    await card.press("Выполнено")

    assert card.labels() == ["Отменить", "Изменить", "Удалить"]
    assert "выполнена" in card.text


async def test_menu_and_back(session_factory: Factory) -> None:  # noqa: F811
    harness = Harness(session_factory, FakeAI(calls_reply(create("Хлеб"))))
    await harness.say("купить хлеб")
    card = Card.sent(harness, harness.cards()[0])
    before = card.markup

    await card.press("Изменить")
    assert card.labels() == ["Срок", "Приоритет", "Категория", "Проект", "Назад"]
    await card.press("Приоритет", "Назад")

    # «Отменить» of the creation survives a look into the menu.
    assert card.markup == before
    assert "Хлеб" in card.text


# --- one field at a time ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("menu", "choice", "field"),
    [
        ("Срок", "Завтра", "due_at"),
        ("Приоритет", "высокий", "priority"),
        ("Категория", "Teaching", "category_id"),
        ("Проект", "Школа", "projects"),
    ],
)
async def test_choice_changes_only_its_field_and_is_undone(
    session_factory: Factory,  # noqa: F811
    menu: str,
    choice: str,
    field: str,
) -> None:
    other = await make_project(session_factory, "Дом")
    await make_project(session_factory, "Школа", category="Teaching")
    task_id = await add(
        session_factory, "Отчёт", due=f"{day(3)}T15:00", projects=[other], description="детали"
    )
    before = await load(session_factory, task_id)
    card = Card(session_factory, task_id)

    await card.press("Изменить", menu, choice)

    assert changed(before, await load(session_factory, task_id)) == {field}
    assert card.labels() == ["Отменить", "Изменить", "Выполнено", "Удалить"]
    assert "Отчёт" in card.text
    if menu != "Срок":
        assert choice in card.text

    await card.press("Отменить")

    assert await load(session_factory, task_id) == before
    assert card.labels() == ["Изменить", "Выполнено", "Удалить"]
    assert choice not in card.text
    assert card.harness.ai.requests == []


@pytest.mark.parametrize(("label", "offset"), [("Сегодня", 0), ("Завтра", 1), ("Через неделю", 7)])
@pytest.mark.parametrize("time", ["15:00", None])
async def test_due_shortcuts_keep_the_time(
    session_factory: Factory,  # noqa: F811
    label: str,
    offset: int,
    time: str | None,
) -> None:
    due = f"{day(3)}T{time}" if time else None
    task_id = await add(session_factory, "Отчёт", due=due)
    card = Card(session_factory, task_id)

    await card.press("Изменить", "Срок", label)

    task = await get(session_factory, task_id)
    assert local(task).date() == day(offset)
    assert task.due_has_time is (time is not None)
    assert f"{local(task):%H:%M}" == (time or "23:59")


async def test_due_can_be_cleared(session_factory: Factory) -> None:  # noqa: F811
    task_id = await add(session_factory, "Отчёт", due=f"{day(3)}T15:00")
    card = Card(session_factory, task_id)

    await card.press("Изменить", "Срок", "Без срока")

    task = await get(session_factory, task_id)
    assert task.due_at is None and task.due_has_time is False
    assert "без срока" in card.text


async def test_meeting_always_keeps_a_date(session_factory: Factory) -> None:  # noqa: F811
    task_id = await add(session_factory, "Созвон", due=f"{day(3)}T15:00", kind=TaskKind.MEETING)
    before = await load(session_factory, task_id)
    card = Card(session_factory, task_id)

    await card.press("Изменить", "Срок")
    assert "Без срока" not in card.labels()
    await card.press_data(f"card:{task_id}:due:none")

    assert await load(session_factory, task_id) == before


async def test_current_values_are_marked(session_factory: Factory) -> None:  # noqa: F811
    project = await make_project(session_factory, "Школа")
    await make_project(session_factory, "Дом")
    task_id = await add(session_factory, "Отчёт", projects=[project])
    marked = {"Приоритет": "✓ средний", "Категория": "✓ Personal", "Проект": "✓ Школа"}

    for menu, label in marked.items():
        card = Card(session_factory, task_id)
        await card.press("Изменить", menu)
        assert [text for text in card.labels() if text.startswith("✓")] == [label]


async def test_same_value_again_changes_nothing(session_factory: Factory) -> None:  # noqa: F811
    task_id = await add(session_factory, "Отчёт", due=str(day(1)))
    logged = await log_count(session_factory)

    for menu, label in [("Срок", "Завтра"), ("Приоритет", "средний"), ("Категория", "Personal")]:
        card = Card(session_factory, task_id)
        await card.press("Изменить", menu, label)
        assert card.labels() == ["Изменить", "Выполнено", "Удалить"]

    assert await log_count(session_factory) == logged


async def test_projects_are_added_and_removed(session_factory: Factory) -> None:  # noqa: F811
    home = await make_project(session_factory, "Дом")
    school = await make_project(session_factory, "Школа")
    task_id = await add(session_factory, "Отчёт")
    card = Card(session_factory, task_id)

    await card.press("Изменить", "Проект")
    assert "Без проекта" not in card.labels()
    await card.press("Дом", "Изменить", "Проект", "Школа")
    assert (await load(session_factory, task_id))["projects"] == [home, school]
    await card.press("Изменить", "Проект", "Дом")
    assert (await load(session_factory, task_id))["projects"] == [school]
    await card.press("Изменить", "Проект", "Без проекта")
    assert (await load(session_factory, task_id))["projects"] == []


async def test_no_projects_is_said(session_factory: Factory) -> None:  # noqa: F811
    card = Card(session_factory, await add(session_factory, "Отчёт"))

    await card.press("Изменить", "Проект")

    assert "роект" in card.toast()
    assert "Приоритет" in card.labels()


async def test_archived_or_foreign_project_is_refused(
    session_factory: Factory,  # noqa: F811
) -> None:
    archived = await make_project(session_factory, "Старый")
    async with session_factory() as session:
        await session.execute(
            update(Project).where(Project.id == archived).values(status=ProjectStatus.ARCHIVED)
        )
        foreign = Project(user_id=await stranger_id(session_factory), name="Чужой")
        session.add(foreign)
        await session.commit()
        foreign_id = foreign.id
    task_id = await add(session_factory, "Отчёт")
    before = await load(session_factory, task_id)
    card = Card(session_factory, task_id)

    for project_id in (archived, foreign_id, BIGGEST):
        await card.press_data(f"card:{task_id}:proj:{project_id}")

    assert await load(session_factory, task_id) == before


# --- the calendar -----------------------------------------------------------------------------


async def test_any_day_is_picked_in_the_calendar(session_factory: Factory) -> None:  # noqa: F811
    task_id = await add(session_factory, "Отчёт", due=f"{day(0)}T15:00")
    card = Card(session_factory, task_id)
    first = day(0).replace(day=1)
    following = (first + timedelta(days=32)).replace(day=1)

    await card.press("Изменить", "Срок", "Другая дата", "›", "17")

    assert local(await get(session_factory, task_id)) == datetime(
        following.year, following.month, 17, 15, 0, tzinfo=DUSHANBE
    )


def test_calendar_offers_only_days_from_today() -> None:
    today = date(2026, 12, 23)

    december = calendar_keyboard(7, date(2026, 12, 1), today).inline_keyboard
    january = calendar_keyboard(7, date(2027, 1, 1), today).inline_keyboard

    assert "Декабрь 2026" in [b.text for b in december[0]]
    assert "‹" not in [b.text for b in december[0]] and "›" in [b.text for b in december[0]]
    assert "‹" in [b.text for b in january[0]]
    assert [b.text for b in december[1]] == ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
    days = [b.text for row in december[2:-1] for b in row if b.text.strip()]
    assert days == [str(n) for n in range(23, 32)]
    # The 23rd is a Wednesday: the third column.
    [week] = [row for row in december if "23" in [b.text for b in row]]
    assert len(week) == 7 and week[2].text == "23"
    # 1 January 2027 is a Friday.
    [week] = [row for row in january if "1" in [b.text for b in row]]
    assert week[4].text == "1"


def test_calendar_fits_the_message_limits() -> None:
    markup = calendar_keyboard(BIGGEST, date(2027, 5, 1), date(2026, 12, 23), undo_id=BIGGEST)
    buttons = [b for row in markup.inline_keyboard for b in row]
    assert len(buttons) <= 100
    assert all(0 < len((b.callback_data or "").encode()) <= 64 for b in buttons)
    assert all(b.text for b in buttons)


async def test_past_day_is_refused(session_factory: Factory) -> None:  # noqa: F811
    task_id = await add(session_factory, "Отчёт", due=str(day(3)))
    before = await load(session_factory, task_id)
    card = Card(session_factory, task_id)

    await card.press_data(f"card:{task_id}:day:{day(-1)}")

    assert await load(session_factory, task_id) == before


async def test_date_button_outside_a_card_opens_one(
    session_factory: Factory,  # noqa: F811
) -> None:
    """`move:<id>:pick` stands under a list, which must stay as it is."""
    task_id = await add(session_factory, "Отчёт")
    card = Card(session_factory, task_id)
    before = card.markup

    await card.press_data(f"move:{task_id}:pick")

    assert card.markup == before
    [message] = card.harness.sent()
    opened = Card.sent(card.harness, message)
    assert "Отчёт" in opened.text and message.parse_mode == "HTML"
    await opened.press("Завтра")
    assert local(await get(session_factory, task_id)).date() == day(1)


# --- done, delete, undo -----------------------------------------------------------------------


async def test_done_is_undone_from_the_card(session_factory: Factory) -> None:  # noqa: F811
    task_id = await add(session_factory, "Отчёт")
    card = Card(session_factory, task_id)

    await card.press("Выполнено")
    assert (await get(session_factory, task_id)).status == TaskStatus.DONE
    await card.press("Отменить")

    assert (await get(session_factory, task_id)).status == TaskStatus.TODO
    assert card.labels() == ["Изменить", "Выполнено", "Удалить"]


async def test_done_names_the_next_repeat(session_factory: Factory) -> None:  # noqa: F811
    harness = Harness(
        session_factory,
        FakeAI(calls_reply(create("Зарядка", recurrence="FREQ=DAILY", due=str(day(0))))),
    )
    await harness.say("каждый день зарядка")
    card = Card.sent(harness, harness.cards()[0])

    await card.press("Выполнено")

    assert "Следующая: " in card.text
    assert len(await all_tasks(session_factory)) == 2


async def test_delete_asks_first(session_factory: Factory) -> None:  # noqa: F811
    task_id = await add(session_factory, "Отчёт <важно>")
    card = Card(session_factory, task_id)

    await card.press("Удалить")

    assert (await get(session_factory, task_id)).archived_at is None
    [message] = card.harness.sent()
    assert "Удалить задачу «Отчёт &lt;важно&gt;»?" in message.text
    question = Card.sent(card.harness, message)
    assert question.labels() == ["Подтвердить", "Не надо"]

    await question.press("Подтвердить")
    assert (await get(session_factory, task_id)).archived_at is not None


async def test_undone_creation_leaves_no_buttons(session_factory: Factory) -> None:  # noqa: F811
    harness = Harness(session_factory, FakeAI(calls_reply(create("Хлеб"))))
    await harness.say("купить хлеб")
    card = Card.sent(harness, harness.cards()[0])

    await card.press("Отменить")

    assert card.labels() == []
    [task] = await all_tasks(session_factory)
    assert task.archived_at is not None


# --- refusals ---------------------------------------------------------------------------------

ACTIONS = [
    "edit:{id}",
    "move:{id}:pick",
    "card:{id}:back",
    "card:{id}:done",
    "card:{id}:del",
    "card:{id}:due",
    "card:{id}:due:1",
    "card:{id}:due:none",
    "card:{id}:cal:2027-01",
    "card:{id}:day:2027-01-15",
    "card:{id}:prio",
    "card:{id}:prio:high",
    "card:{id}:cat",
    "card:{id}:cat:1",
    "card:{id}:proj",
    "card:{id}:proj:0",
]


@pytest.mark.parametrize("data", ACTIONS)
async def test_archived_foreign_or_missing_task_is_said(
    session_factory: Factory,  # noqa: F811
    data: str,
) -> None:
    archived = await add(session_factory, "Архивная", archived=True)
    foreign = await add(session_factory, "Чужая", user_id=await stranger_id(session_factory))
    logged = await log_count(session_factory)

    for task_id in (archived, foreign, BIGGEST, BIGGEST * 10):
        card = Card(session_factory, task_id)
        await card.press_data(data.format(id=task_id))
        assert card.toast() == "Задача не найдена: она удалена или недоступна."
        # The dead card's buttons go away.
        assert card.labels() == []
        assert card.harness.sent() == []

    assert await log_count(session_factory) == logged


@pytest.mark.parametrize(
    "data",
    [
        "edit:",
        "edit:x",
        "card:",
        "card:{id}",
        "card:{id}:",
        "card:{id}:bogus",
        "card:x:done",
        "card:{id}:done:1",
        "card:{id}:back:x",
        "card:{id}:due:365",
        "card:{id}:due:",
        "card:{id}:cal:2027-13",
        "card:{id}:cal:2026",
        "card:{id}:day:2027-02-30",
        "card:{id}:day:20270115",
        "card:{id}:prio:urgent",
        "card:{id}:cat:x",
        "card:{id}:proj:-1",
        "card:{id}:proj:1:2",
    ],
)
async def test_malformed_data_is_refused(session_factory: Factory, data: str) -> None:  # noqa: F811
    task_id = await add(session_factory, "Отчёт", due=str(day(3)))
    before = await load(session_factory, task_id)
    card = Card(session_factory, task_id)

    await card.press_data(data.format(id=task_id))

    assert card.toast() == "Кнопка не распознана."
    assert await load(session_factory, task_id) == before


async def test_foreign_category_is_refused(session_factory: Factory) -> None:  # noqa: F811
    task_id = await add(session_factory, "Отчёт")
    before = await load(session_factory, task_id)
    card = Card(session_factory, task_id)

    await card.press_data(f"card:{task_id}:cat:{BIGGEST}")
    await card.press_data(f"card:{task_id}:cat:99999")

    assert await load(session_factory, task_id) == before


async def test_every_button_fits_64_bytes(session_factory: Factory) -> None:  # noqa: F811
    await make_project(session_factory, "я" * 100)
    task_id = await add(session_factory, "Отчёт")

    for menu in ("Срок", "Приоритет", "Категория", "Проект"):
        card = Card(session_factory, task_id)
        await card.press("Изменить", menu)
        for button in card.buttons():
            data = (button.callback_data or "").replace(f":{task_id}:", f":{BIGGEST}:")
            assert 0 < len(data.encode()) <= 64


async def test_priority_values_match_the_model(session_factory: Factory) -> None:  # noqa: F811
    task_id = await add(session_factory, "Отчёт")
    for label, value in [
        ("высокий", TaskPriority.HIGH),
        ("низкий", TaskPriority.LOW),
        ("средний", TaskPriority.MEDIUM),
    ]:
        await Card(session_factory, task_id).press("Изменить", "Приоритет", label)
        assert (await get(session_factory, task_id)).priority == value
