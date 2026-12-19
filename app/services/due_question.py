"""The one question about a missing due date (ADR-004, ADR-018, ADR-020).

A task the model created without a due date is saved at once; the bot then asks
«к какому сроку?» and marks the task, so it is never asked about again. Only a
message that created exactly one dateless task gets the question: several
questions at once would be noise, the cards show «без срока».
The question is open for the next message only: while it is open,
`build_ai_context` names the task and the model turns the answer into
`update_task` for it; the next message the model answered closes it, whatever
it said.
"""

from collections.abc import Sequence

from app.services.assistant import CallOutcome
from app.services.context import AwaitingDue
from app.services.results import Result
from app.services.uow import UnitOfWork


async def ask_due_question(uow: UnitOfWork, outcomes: Sequence[CallOutcome]) -> AwaitingDue | None:
    """Mark the one created task without a due date and return it, else None."""
    dateless = []
    for outcome in outcomes:
        if outcome.tool != "create_task" or not isinstance(outcome.result, Result):
            continue
        for task_id in outcome.result.entity_ids:
            task = await uow.tasks.get(task_id)
            if task is not None and task.due_at is None and task.due_asked_at is None:
                dateless.append(task)
    if len(dateless) != 1:
        return None
    [task] = dateless
    await uow.tasks.mark_due_asked(task.id, uow.clock.now())
    return AwaitingDue(task_id=task.id, title=task.title)


async def ask_due(uow: UnitOfWork, outcomes: Sequence[CallOutcome]) -> int | None:
    """Like `ask_due_question`, but only the asked task's ID."""
    asked = await ask_due_question(uow, outcomes)
    return asked.task_id if asked is not None else None


async def close_due_question(uow: UnitOfWork, task_id: int) -> None:
    """Close the open question about the task; the user's next message was handled."""
    await uow.tasks.close_due_question(task_id, uow.clock.now())
