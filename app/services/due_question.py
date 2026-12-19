"""The one question about a missing due date (ADR-004, ADR-018).

A task the model created without a due date is saved at once; the bot then asks
«к какому сроку?» and marks the task, so it is never asked about again. Only a
message that created exactly one dateless task gets the question: several
questions at once would be noise, the cards show «без срока» and «Изменить».
While the question is open, `build_ai_context` names the task, and the model
turns the answer into `update_task` for it.
"""

from collections.abc import Sequence

from app.services.assistant import CallOutcome
from app.services.results import Result
from app.services.uow import UnitOfWork


async def ask_due(uow: UnitOfWork, outcomes: Sequence[CallOutcome]) -> int | None:
    """Mark the one created task without a due date and return its ID, else None."""
    dateless = []
    for outcome in outcomes:
        if outcome.tool != "create_task" or not isinstance(outcome.result, Result):
            continue
        for task_id in outcome.result.entity_ids:
            task = await uow.tasks.get(task_id)
            if task is not None and task.due_at is None and task.due_asked_at is None:
                dateless.append(task.id)
    if len(dateless) != 1:
        return None
    await uow.tasks.mark_due_asked(dateless[0], uow.clock.now())
    return dateless[0]
