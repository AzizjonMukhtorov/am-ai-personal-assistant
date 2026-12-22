"""Inline keyboards. Callback prefixes are listed in docs/API.md."""

from collections.abc import Sequence
from uuid import UUID

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.bot import texts
from app.db.models import Project
from app.services.results import TaskBrief


def task_card_keyboard(*, task_id: int, action_log_id: int | None) -> InlineKeyboardMarkup:
    """Buttons under a task card: "Отменить" (if there is something to undo) and "Изменить"."""
    row: list[InlineKeyboardButton] = []
    if action_log_id is not None:
        row.append(
            InlineKeyboardButton(text=texts.BUTTON_UNDO, callback_data=f"undo:{action_log_id}")
        )
    row.append(InlineKeyboardButton(text=texts.BUTTON_EDIT, callback_data=f"edit:{task_id}"))
    return InlineKeyboardMarkup(inline_keyboard=[row])


def confirm_keyboard(pending_id: UUID) -> InlineKeyboardMarkup:
    """Buttons under a pending action: confirm or reject it."""
    confirm = InlineKeyboardButton(text=texts.BUTTON_CONFIRM, callback_data=f"confirm:{pending_id}")
    reject = InlineKeyboardButton(text=texts.BUTTON_REJECT, callback_data=f"reject:{pending_id}")
    return InlineKeyboardMarkup(inline_keyboard=[[confirm, reject]])


def unknown_project_keyboard(
    pending_id: UUID, name: str, *, can_create: bool = True
) -> InlineKeyboardMarkup:
    """«Создать проект X / Выбрать из существующих / Без проекта», one per row.

    The pending ID is sent as 32 hex digits so `proj:set:` with a project ID fits 64 bytes.
    Without `can_create` the first button is left out.
    """
    rows = [
        (texts.BUTTON_PICK_PROJECT, f"proj:pick:{pending_id.hex}"),
        (texts.BUTTON_NO_PROJECT, f"proj:none:{pending_id.hex}"),
    ]
    if can_create:
        create = texts.BUTTON_CREATE_PROJECT.format(name=_short(name))
        rows.insert(0, (create, f"proj:new:{pending_id.hex}"))
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d)] for t, d in rows]
    )


def project_choice_keyboard(pending_id: UUID, projects: Sequence[Project]) -> InlineKeyboardMarkup:
    """One button per project, then «Без проекта»."""
    rows = [
        [
            InlineKeyboardButton(
                text=_short(project.name), callback_data=f"proj:set:{pending_id.hex}:{project.id}"
            )
        ]
        for project in projects
    ]
    rows.append(
        [
            InlineKeyboardButton(
                text=texts.BUTTON_NO_PROJECT, callback_data=f"proj:none:{pending_id.hex}"
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def task_pick_keyboard(pending_id: UUID, candidates: Sequence[TaskBrief]) -> InlineKeyboardMarkup:
    """One button per candidate task, `pick:<pending hex>:<task_id>` (fits 64 bytes)."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=_short(task.title), callback_data=f"pick:{pending_id.hex}:{task.id}"
                )
            ]
            for task in candidates
        ]
    )


def _short(name: str) -> str:
    if len(name) <= texts.BUTTON_NAME_MAX:
        return name
    return name[: texts.BUTTON_NAME_MAX - 1] + "…"
