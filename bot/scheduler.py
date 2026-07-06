"""Scheduled jobs: Monday registration open + Friday reminder."""
from __future__ import annotations

import logging

from aiogram import Bot
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from .config import config
from .db import (
    REGISTERED,
    get_subscribed_users,
    get_users_by_status,
    is_week_canceled,
    set_announced_week,
)
from .keyboards import cancel_kb, monday_kb
from .texts import get_text
from .utils import broadcast, resolve_message
from .weeks import current_week_key

log = logging.getLogger(__name__)


async def open_registration(bot: Bot) -> int:
    """Broadcast the Monday "registration is open" message to subscribers."""
    week = current_week_key()
    await set_announced_week(week)
    text, photo = await resolve_message("monday_open", week)
    kb = monday_kb(week)
    users = await get_subscribed_users()
    sent = await broadcast(bot, users, text, reply_markup=kb, photo=photo)
    log.info("open_registration week=%s sent=%s/%s", week, sent, len(users))
    return sent


async def send_reminders(bot: Bot) -> int:
    """Send the Friday reminder to currently registered users only."""
    week = current_week_key()
    if await is_week_canceled(week):
        log.info("send_reminders week=%s skipped (week is cancelled)", week)
        return 0
    text, photo = await resolve_message("reminder", week)
    kb = cancel_kb(week)
    users = await get_users_by_status(week, REGISTERED)
    sent = await broadcast(bot, users, text, reply_markup=kb, photo=photo)
    log.info("send_reminders week=%s sent=%s/%s", week, sent, len(users))
    return sent


def schedule_jobs(scheduler: AsyncIOScheduler, bot: Bot) -> None:
    # Times are kept so the jobs below can be re-enabled by just uncommenting.
    mon_h, mon_m = config.monday_time
    fri_h, fri_m = config.friday_time

    # Disabled 2026-07-06: no more automatic Monday/Friday broadcasts.
    # To re-enable, uncomment the add_job block below.
    # scheduler.add_job(
    #     open_registration,
    #     CronTrigger(
    #         day_of_week="mon", hour=mon_h, minute=mon_m, timezone=config.timezone
    #     ),
    #     args=[bot],
    #     id="open_registration",
    #     replace_existing=True,
    # )

    # Disabled 2026-07-06: no more automatic Monday/Friday broadcasts.
    # To re-enable, uncomment the add_job block below.
    # scheduler.add_job(
    #     send_reminders,
    #     CronTrigger(
    #         day_of_week="fri", hour=fri_h, minute=fri_m, timezone=config.timezone
    #     ),
    #     args=[bot],
    #     id="send_reminders",
    #     replace_existing=True,
    # )

    log.info(
        "no cron jobs scheduled: automatic Monday/Friday broadcasts are disabled "
        "(manual /trigger_open, /trigger_reminder, /trigger_close still work)"
    )
