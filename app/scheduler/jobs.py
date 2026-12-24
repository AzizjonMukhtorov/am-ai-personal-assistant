"""The scheduler's jobs. A stored job holds only a function name, so the bot and the
database come from `configure`, called once at start.

Reminders have one job that looks into the `reminders` table every minute (ADR-025):
moving or closing a task changes only that table.
"""

import logging
from dataclasses import dataclass

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bot import texts
from app.bot.keyboards import task_card_keyboard
from app.bot.render import render_task_card
from app.db.models import User
from app.services.assistant import task_view
from app.services.clock import Clock
from app.services.reminders.service import due_reminders, take_reminder
from app.services.uow import UnitOfWork
from app.services.users import list_users

REMINDERS_JOB_ID = "reminders"

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class JobContext:
    bot: Bot
    session_factory: async_sessionmaker[AsyncSession]


_context: JobContext | None = None


def configure(context: JobContext) -> None:
    """Give the jobs what they work with; called before the scheduler starts."""
    global _context
    _context = context


def schedule_reminders(scheduler: AsyncIOScheduler) -> None:
    scheduler.add_job(
        reminders_job, CronTrigger(second=0), id=REMINDERS_JOB_ID, replace_existing=True
    )


async def reminders_job() -> None:
    if _context is None:
        raise RuntimeError("configure() was not called")
    await send_due_reminders(_context.bot, _context.session_factory)


async def send_due_reminders(
    bot: Bot, session_factory: async_sessionmaker[AsyncSession], *, clock: Clock | None = None
) -> None:
    """Send every reminder whose time has come; a failed one waits for the next run."""
    async with session_factory() as session:
        users = await list_users(session)
    for user in users:
        async with UnitOfWork(session_factory, user.id, origin="scheduler", clock=clock) as uow:
            reminder_ids = await due_reminders(uow)
        for reminder_id in reminder_ids:
            async with UnitOfWork(session_factory, user.id, origin="scheduler", clock=clock) as uow:
                try:
                    await _send(bot, uow, user, reminder_id)
                except TelegramAPIError as exc:  # leaving without a commit keeps it unsent
                    logger.warning(
                        "reminder not sent: %s",
                        type(exc).__name__,
                        extra={"user_id": user.id, "action": "reminder"},
                    )


async def _send(bot: Bot, uow: UnitOfWork, user: User, reminder_id: int) -> None:
    task_id = await take_reminder(uow, reminder_id)
    if task_id is None:
        return
    view = await task_view(uow, task_id)
    card = render_task_card(
        view.task, category=view.category, projects=view.projects, timezone=view.timezone
    )
    await bot.send_message(
        chat_id=user.telegram_id,
        text=f"{texts.REMINDER}\n{card}",
        reply_markup=task_card_keyboard(
            task_id=task_id, action_log_id=None, can_complete=True, can_delete=True
        ),
        parse_mode=ParseMode.HTML,
    )
    await uow.commit()
    logger.info("reminder sent", extra={"user_id": user.id, "action": "reminder"})
