"""Sending helpers: safe per-user send, broadcast, waiting-list notification."""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter

from .db import (
    VIDEO_PREFIX,
    WAITING,
    get_announced_week,
    get_text_photo,
    get_users_by_status,
    record_sent_message,
    set_subscribed,
    start_batch,
)
from .keyboards import monday_kb, take_spot_kb
from .texts import get_text
from .weeks import current_week_key

log = logging.getLogger(__name__)


async def safe_send(
    bot: Bot, user_id: int, text: str, reply_markup=None, photo: str | None = None,
    *, kind: str = "safe_send", batch_id: int | None = None,
) -> bool:
    """Send a message (or photo/video+keyboard with caption); on ``Forbidden``
    mark the user unsubscribed. ``photo`` is the text's attached media: a photo
    file_id, or ``VIDEO_PREFIX + file_id`` for a video.

    On success the sent message is recorded in ``sent_messages`` (with
    ``batch_id`` when part of a broadcast) so it can later be deleted
    explicitly — never by guessing a message_id.
    """
    async def _send():
        if photo and photo.startswith(VIDEO_PREFIX):
            return await bot.send_video(
                user_id, photo[len(VIDEO_PREFIX):], caption=text,
                reply_markup=reply_markup, parse_mode="HTML", supports_streaming=True,
            )
        if photo:
            return await bot.send_photo(
                user_id, photo, caption=text, reply_markup=reply_markup, parse_mode="HTML"
            )
        return await bot.send_message(
            user_id, text, reply_markup=reply_markup, parse_mode="HTML"
        )

    try:
        msg = await _send()
    except TelegramForbiddenError:
        await set_subscribed(user_id, False)
        return False
    except TelegramRetryAfter as exc:
        await asyncio.sleep(exc.retry_after)
        try:
            msg = await _send()
        except Exception:
            log.warning("safe_send retry failed for user %s", user_id, exc_info=True)
            return False
    except Exception:
        log.warning("safe_send failed for user %s", user_id, exc_info=True)
        return False
    await record_sent_message(user_id, msg.message_id, kind=kind, batch_id=batch_id)
    return True


async def broadcast(
    bot: Bot,
    user_ids,
    text: str,
    reply_markup=None,
    delay: float = 0.05,
    photo: str | None = None,
    *,
    kind: str = "broadcast",
) -> int:
    """Send ``text`` to each user id; returns the number of successful sends.

    Every successful send is recorded under one fresh ``batch_id`` (allocated
    up front) so the whole broadcast can later be deleted explicitly via
    ``/delete_broadcast <batch_id>`` — no offsets, no guessing.
    """
    batch_id = await start_batch()
    sent = 0
    for uid in user_ids:
        if await safe_send(
            bot, uid, text, reply_markup, photo=photo, kind=kind, batch_id=batch_id
        ):
            sent += 1
        if delay:
            await asyncio.sleep(delay)
    return sent


async def resolve_message(key: str, week: str | None = None) -> tuple[str, str | None]:
    """Return ``(text, photo_file_id_or_None)`` for a text key."""
    text = await get_text(key, week)
    photo = await get_text_photo(key)
    return text, photo


async def notify_waiting(bot: Bot, week: str) -> int:
    """Notify every waiting user that a spot opened (first-click wins)."""
    waiters = await get_users_by_status(week, WAITING)
    if not waiters:
        return 0
    text, photo = await resolve_message("spot_freed", week)
    return await broadcast(
        bot, waiters, text, reply_markup=take_spot_kb(week), photo=photo,
        kind="notify_waiting",
    )


async def safe_send_photo(
    bot: Bot, user_id: int, photo: str, caption: str | None = None, reply_markup=None,
    *, kind: str = "safe_send_photo", batch_id: int | None = None,
) -> bool:
    """Send a photo; on ``Forbidden`` mark the user unsubscribed.

    On success the sent message is recorded in ``sent_messages`` so it can be
    deleted explicitly later (never by guessing a message_id).
    """
    async def _send():
        return await bot.send_photo(
            user_id, photo, caption=caption, reply_markup=reply_markup, parse_mode="HTML"
        )

    try:
        msg = await _send()
    except TelegramForbiddenError:
        await set_subscribed(user_id, False)
        return False
    except TelegramRetryAfter as exc:
        await asyncio.sleep(exc.retry_after)
        try:
            msg = await _send()
        except Exception:
            log.warning("safe_send_photo retry failed for user %s", user_id, exc_info=True)
            return False
    except Exception:
        log.warning("safe_send_photo failed for user %s", user_id, exc_info=True)
        return False
    await record_sent_message(user_id, msg.message_id, kind=kind, batch_id=batch_id)
    return True


async def broadcast_photo(
    bot: Bot, user_ids, photo: str, caption: str | None = None,
    delay: float = 0.05, reply_markup=None, *, kind: str = "broadcast",
) -> int:
    """Send a photo to each user id; returns the number of successful sends.

    Every successful send is recorded under one fresh ``batch_id`` so the whole
    broadcast can later be deleted explicitly via ``/delete_broadcast <batch_id>``.
    """
    batch_id = await start_batch()
    sent = 0
    for uid in user_ids:
        if await safe_send_photo(
            bot, uid, photo, caption, reply_markup=reply_markup,
            kind=kind, batch_id=batch_id,
        ):
            sent += 1
        if delay:
            await asyncio.sleep(delay)
    return sent


async def maybe_relay_announcement(bot: Bot, user_id: int) -> bool:
    """If the current week's run is already announced, send its Да/Нет card.

    Used right after a user subscribes so mid-week joiners don't miss the
    currently open registration. Returns whether the card was sent.
    """
    week = current_week_key()
    if await get_announced_week() != week:
        return False
    text, photo = await resolve_message("monday_open", week)
    return await safe_send(bot, user_id, text, reply_markup=monday_kb(week), photo=photo)
