"""Remembering the dialog for the next message. The entry point commits.

One turn is the owner's text, one `tool` message with the results of the calls
(task IDs and titles, so the model can refer to «её» by ID next time) and the
model's text reply. A `pick:` press adds only the `tool` message with the result
of the call it ran (`remember_results`). Every write deletes the user's messages
that left the window or the last DIALOG_HISTORY_LIMIT.
"""

from collections.abc import Sequence
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.config import DIALOG_HISTORY_LIMIT, DIALOG_HISTORY_WINDOW_MINUTES
from app.db.models import DialogMessage
from app.services.assistant import CallOutcome
from app.services.prayer.marks import MarkResult
from app.services.prayer.preferences import JamaatSaved
from app.services.prayer.wait import PrayerWait
from app.services.results import (
    Ambiguous,
    Draft,
    PendingAction,
    RecipientChoice,
    Result,
    Scheduled,
    TaskList,
)
from app.services.uow import UnitOfWork

# Longest task title written into a result line.
TITLE_MAX = 100
# The same in a list of up to TASK_LIST_LIMIT tasks: with their IDs all of them must fit
# HISTORY_TOOL_LINE_MAX of `app.ai.prompts`, or the model would not see the last ones.
LIST_TITLE_MAX = 60


async def remember_turn(
    uow: UnitOfWork,
    text: str,
    *,
    outcomes: Sequence[CallOutcome] = (),
    reply: str | None = None,
    forwarded: bool = False,
) -> None:
    """Save the message, the results of its calls and the reply; drop old messages."""
    now = uow.clock.now()
    messages = [DialogMessage(role="user", content=text, forwarded=forwarded, created_at=now)]
    if outcomes:
        lines = [await _describe(uow, outcome) for outcome in outcomes]
        messages.append(DialogMessage(role="tool", content="\n".join(lines), created_at=now))
    if reply:
        messages.append(DialogMessage(role="assistant", content=reply, created_at=now))
    await _save(uow, messages)


async def remember_results(uow: UnitOfWork, outcomes: Sequence[CallOutcome]) -> None:
    """Save the results of calls run without a new message, e.g. by a `pick:` press."""
    lines = [await _describe(uow, outcome) for outcome in outcomes]
    await _save(
        uow, [DialogMessage(role="tool", content="\n".join(lines), created_at=uow.clock.now())]
    )


async def _save(uow: UnitOfWork, messages: Sequence[DialogMessage]) -> None:
    for message in messages:
        uow.dialog.add(message)
    await uow.session.flush()
    window = timedelta(minutes=DIALOG_HISTORY_WINDOW_MINUTES)
    await uow.dialog.prune(uow.clock.now() - window, DIALOG_HISTORY_LIMIT)


def _delayed(run_at: datetime, timezone: str) -> str:
    """When a delayed message comes, and that no function can take it back."""
    local = run_at.astimezone(ZoneInfo(timezone))
    return (
        f"придёт владельцу {local:%Y-%m-%d %H:%M}, отменить можно только кнопкой "
        "«Отменить отправку»"
    )


async def _describe(uow: UnitOfWork, outcome: CallOutcome) -> str:
    result = outcome.result
    if outcome.error is not None or result is None:
        return f"{outcome.tool}: не выполнено"
    if isinstance(result, Draft):
        how = " дословно" if result.verbatim else ""
        return (
            f"{outcome.tool}: черновик{how} для {result.recipient} показан владельцу, "
            f"отправляет он сам; текст: {' '.join(result.text.split())}"
        )
    if isinstance(result, RecipientChoice):
        names = ", ".join(candidate.name for candidate in result.candidates)
        when = ""
        if result.run_at is not None:
            when = f"отложенное {_delayed(result.run_at, result.timezone)}; "
        return (
            f"{outcome.tool}: {when}ждёт выбора получателя кнопкой ({names}); "
            f"текст: {' '.join(result.text.split())}"
        )
    if isinstance(result, Scheduled):
        how = " дословно" if result.verbatim else ""
        return (
            f"{outcome.tool}: отложенное сообщение{how} для {result.recipient} "
            f"{_delayed(result.run_at, result.timezone)}; текст: {' '.join(result.text.split())}"
        )
    if isinstance(result, Ambiguous):
        tasks = ", ".join(_task(c.id, c.title) for c in result.candidates)
        if result.similar:
            return (
                f"{outcome.tool}: точного совпадения нет, предложены похожие задачи ({tasks}), "
                "ждёт выбора кнопкой"
            )
        return f"{outcome.tool}: подходят несколько задач ({tasks}), ждёт выбора кнопкой"
    if isinstance(result, TaskList):
        if not result.tasks:
            return f"{outcome.tool}: ничего не найдено"
        tasks = ", ".join(_task(t.id, t.title, LIST_TITLE_MAX) for t in result.tasks)
        return f"{outcome.tool}: показан список; задачи: {tasks}"
    if isinstance(result, PendingAction):
        task_ids = await _pending_task_ids(uow, result)
        summary = " ".join(result.summary.split())
        line = f"{outcome.tool}: ждёт подтверждения кнопкой — {summary}"
        return line + await _tasks_suffix(uow, task_ids)
    if isinstance(result, MarkResult):
        return (
            f"{outcome.tool}: отмечен намаз {result.prayer} за {result.day.on.isoformat()} "
            f"({result.status}), {result.day.count} из 5"
        )
    if isinstance(result, JamaatSaved):
        return f"{outcome.tool}: сохранено время джамаата, намаз {result.key}"
    if isinstance(result, PrayerWait):
        return f"{outcome.tool}: показано, сколько осталось до намаза {result.prayer}"
    assert isinstance(result, Result)
    return f"{outcome.tool}: {result.message}" + await _tasks_suffix(uow, result.entity_ids)


async def _pending_task_ids(uow: UnitOfWork, pending: PendingAction) -> list[int]:
    row = await uow.pending.get(pending.id)
    task_id = row.arguments.get("task_id") if row is not None else None
    return [task_id] if isinstance(task_id, int) and not isinstance(task_id, bool) else []


async def _tasks_suffix(uow: UnitOfWork, task_ids: Sequence[int]) -> str:
    named = []
    for task_id in task_ids:
        task = await uow.tasks.get(task_id)
        if task is not None:
            named.append(_task(task.id, task.title))
    return f"; задачи: {', '.join(named)}" if named else ""


def _task(task_id: int, title: str, limit: int = TITLE_MAX) -> str:
    title = " ".join(title.split())
    if len(title) > limit:
        title = title[: limit - 1] + "…"
    return f"#{task_id} «{title}»"
