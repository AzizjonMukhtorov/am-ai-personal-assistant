"""F-18: task card text and inline keyboard (pure functions, no database)."""

from datetime import UTC, datetime

from aiogram.types import InlineKeyboardMarkup

from app.bot.keyboards import task_card_keyboard
from app.bot.render import render_task_card
from app.db.models import Task, TaskKind, TaskPriority, TaskStatus

DUSHANBE = "Asia/Dushanbe"
MAX_CALLBACK_BYTES = 64


def make_task(**overrides: object) -> Task:
    fields: dict[str, object] = {
        "id": 7,
        "user_id": 1,
        "title": "Позвонить Алишеру",
        "status": TaskStatus.TODO,
        "priority": TaskPriority.MEDIUM,
        "kind": TaskKind.TASK,
        "due_at": None,
        "due_has_time": False,
        "category_id": 1,
    }
    fields.update(overrides)
    return Task(**fields)


def buttons(markup: InlineKeyboardMarkup) -> dict[str, str]:
    return {b.text: b.callback_data or "" for row in markup.inline_keyboard for b in row}


def test_card_shows_title_category_and_projects() -> None:
    card = render_task_card(
        make_task(), category="Работа", projects=["SoftClub", "Сайт"], timezone=DUSHANBE
    )
    assert "Позвонить Алишеру" in card
    assert "Работа" in card
    assert "SoftClub" in card
    assert "Сайт" in card


def test_due_time_is_shown_in_user_timezone_in_russian() -> None:
    # 22:00 UTC on 18 Dec is 03:00 on 19 Dec in Asia/Dushanbe (UTC+5).
    task = make_task(due_at=datetime(2026, 12, 18, 22, 0, tzinfo=UTC), due_has_time=True)
    card = render_task_card(task, category="Работа", timezone=DUSHANBE)
    assert "19 декабря 2026" in card
    assert "03:00" in card
    assert "18 декабря" not in card
    assert "December" not in card


def test_weekday_is_in_russian() -> None:
    # 2026-12-18 is a Friday.
    task = make_task(due_at=datetime(2026, 12, 18, 10, 0, tzinfo=UTC), due_has_time=True)
    card = render_task_card(task, category="Работа", timezone=DUSHANBE)
    assert "пятница" in card.lower() or "пт" in card.lower()
    assert "15:00" in card


def test_date_without_time_has_no_time() -> None:
    # A date-only deadline is stored as the end of the local day (23:59 local).
    task = make_task(due_at=datetime(2026, 12, 18, 18, 59, tzinfo=UTC), due_has_time=False)
    card = render_task_card(task, category="Работа", timezone=DUSHANBE)
    assert "18 декабря 2026" in card
    assert "23:59" not in card
    assert "00:00" not in card
    assert ":" not in card.split("18 декабря 2026", 1)[1].split("\n", 1)[0]


def test_task_without_due_says_so() -> None:
    card = render_task_card(make_task(), category="Работа", timezone=DUSHANBE)
    assert "без срока" in card.lower()


def test_meeting_is_marked_as_meeting() -> None:
    task = make_task(
        kind=TaskKind.MEETING,
        due_at=datetime(2026, 12, 18, 10, 0, tzinfo=UTC),
        due_has_time=True,
    )
    card = render_task_card(task, category="Работа", timezone=DUSHANBE)
    assert "встреча" in card.lower()


def test_html_in_title_is_escaped() -> None:
    card = render_task_card(make_task(title="<b>x</b> & y"), category="Работа", timezone=DUSHANBE)
    assert "<b>x</b>" not in card
    assert "&lt;b&gt;x&lt;/b&gt; &amp; y" in card


def test_keyboard_has_undo_and_edit_buttons() -> None:
    markup = task_card_keyboard(task_id=7, action_log_id=42)
    assert buttons(markup) == {"Отменить": "undo:42", "Изменить": "edit:7"}


def test_keyboard_without_action_log_has_only_edit() -> None:
    markup = task_card_keyboard(task_id=7, action_log_id=None)
    assert buttons(markup) == {"Изменить": "edit:7"}


def test_callback_data_fits_telegram_limit_for_largest_ids() -> None:
    biggest = 2**63 - 1
    markup = task_card_keyboard(task_id=biggest, action_log_id=biggest)
    for data in buttons(markup).values():
        assert 0 < len(data.encode()) <= MAX_CALLBACK_BYTES
