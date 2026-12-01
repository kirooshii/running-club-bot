"""Admin commands. Accessible only to users in ADMIN_IDS."""
from __future__ import annotations

import asyncio

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import Command, CommandObject, Filter
from aiogram.types import CallbackQuery, Message

from ..config import config
from ..db import (
    clear_announced_week,
    delete_text_photo,
    get_batch_messages,
    get_capacity,
    get_last_batch,
    get_subscribed_users,
    get_text_photo,
    get_users_by_status,
    is_registration_open,
    is_week_canceled,
    set_canceled_week,
    set_capacity,
    set_text_photo,
    set_text_video,
    VIDEO_PREFIX,
    count_subscribed,
    week_stats,
)
from ..keyboards import broadcast_confirm_kb, cancel_week_confirm_kb
from ..scheduler import open_registration, send_reminders
from ..texts import DEFAULT_TEXTS, get_text, reset_text, set_text
from ..utils import broadcast, broadcast_photo, notify_waiting
from ..weeks import current_week_key

router = Router()

# Pending photo broadcast per admin: {admin_id: {"file_id", "caption"}}.
_pending_photo: dict[int, dict] = {}
# Pending setphoto: {admin_id: text_key}.
_pending_setphoto: dict[int, str] = {}


class IsAdmin(Filter):
    async def __call__(self, obj) -> bool:
        return obj.from_user.id in config.admin_ids


HELP_TEXT = (
    "📊 Админ-панель\n\n"
    "Команды:\n"
    "/capacity — текущая вместимость\n"
    "/setcapacity N — изменить вместимость\n"
    "/broadcast текст — рассылка по подписчикам\n"
    "(или отправь фото с подписью — разошлём по кнопке)\n"
    "/last_broadcast — показать последний batch_id + кол-во получателей\n"
    "/delete_broadcast <batch_id> — удалить рассылку по записанному batch_id\n"
    "/texts — список редактируемых текстов\n"
    "/settext ключ текст — переопределить текст\n"
    "/resettext ключ — сбросить текст\n"
    "/setphoto ключ — прикрепить фото или видео к тексту (затем отправь его)\n"
    "/resetphoto ключ — удалить прикреплённое фото/видео\n"
    "/trigger_open — открыть запись (рассылка понедельника)\n"
    "/trigger_close — закрыть запись (без новых заявок)\n"
    "/cancel_week — отменить неделю (закрыть запись + пропустить напоминания)\n"
    "/trigger_reminder — запустить напоминания\n"
)


@router.message(Command("admin"), IsAdmin())
async def cmd_admin(message: Message) -> None:
    week = current_week_key()
    stats = await week_stats(week)
    cap = await get_capacity()
    subs = await count_subscribed()
    status = "открыта" if await is_registration_open(week) else "закрыта"
    if await is_week_canceled(week):
        status += " (отменена)"
    info = (
        f"📊 Текущая неделя: {week}\n"
        f"📝 Запись: {status}\n"
        f"👥 Подписчиков: {subs}\n"
        f"🔢 Вместимость: {cap}\n\n"
        f"✅ Записано: {stats['registered']}\n"
        f"⏳ Лист ожидания: {stats['waiting']}\n"
        f"❌ Отказались: {stats['declined']}\n"
        f"🚫 Отменили: {stats['cancelled']}\n"
    )
    await message.answer(info + "\n" + HELP_TEXT)


@router.message(Command("capacity"), IsAdmin())
async def cmd_capacity(message: Message) -> None:
    await message.answer(f"Текущая вместимость: {await get_capacity()}")


@router.message(Command("setcapacity"), IsAdmin())
async def cmd_setcapacity(message: Message, command: CommandObject) -> None:
    arg = (command.args or "").strip()
    if not arg.isdigit():
        await message.answer("Использование: /setcapacity N (положительное число)")
        return
    new_cap, old_cap = int(arg), await get_capacity()
    await set_capacity(new_cap)
    await message.answer(f"Вместимость изменена: {old_cap} → {new_cap}.")

    if new_cap > old_cap:
        week = current_week_key()
        waiters = await get_users_by_status(week, "waiting")
        if waiters:
            await notify_waiting(message.bot, week)
            await message.answer(f"Уведомление отправлено {len(waiters)} ждущим.")


@router.message(Command("broadcast"), IsAdmin())
async def cmd_broadcast(message: Message, command: CommandObject) -> None:
    text = (command.args or "").strip()
    if not text:
        await message.answer("Использование: /broadcast <текст>")
        return
    users = await get_subscribed_users()
    sent = await broadcast(message.bot, users, text)
    await message.answer(f"Отправлено {sent}/{len(users)} подписчикам.")


@router.message(Command("last_broadcast"), IsAdmin())
async def cmd_last_broadcast(message: Message) -> None:
    """Show the most recent broadcast batch_id + recipient count.

    Deletes nothing. Run this first to see the target before
    ``/delete_broadcast <batch_id>``.
    """
    last = await get_last_batch()
    if not last:
        await message.answer(
            "Рассылок пока не записано. "
            "Бroadcast’ы, отправленные до появления трекинга, восстановить для "
            "удаления нельзя — просто отправьте новое сообщение."
        )
        return
    batch_id, count = last
    await message.answer(
        f"Последняя рассылка:\n"
        f"• batch_id: {batch_id}\n"
        f"• получателей: {count}\n\n"
        f"Чтобы удалить её, отправь:\n"
        f"/delete_broadcast {batch_id}"
    )


@router.message(Command("delete_broadcast"), IsAdmin())
async def cmd_delete_broadcast(message: Message, command: CommandObject) -> None:
    """Usage: /delete_broadcast <batch_id>

    Deletes ONLY the messages whose ``(chat_id, message_id)`` pair is on record
    for ``batch_id`` in ``sent_messages``. No scanning, no guessing, no
    offsets, no dummy-message fallback. If a delete fails for a given chat
    (already gone, blocked, >48h old, etc.), it is skipped and counted as
    failed — never guessed.
    """
    arg = (command.args or "").strip()
    if not arg.isdigit():
        await message.answer(
            "Использование: /delete_broadcast <batch_id>\n"
            "Сначала посмотри нужный batch_id: /last_broadcast"
        )
        return
    batch_id = int(arg)
    targets = await get_batch_messages(batch_id)
    if not targets:
        await message.answer(
            f"batch_id {batch_id} не найден (или для него ничего не записано). "
            "Ничего не удалено."
        )
        return

    bot = message.bot
    deleted = 0
    failed = 0
    for chat_id, msg_id in targets:
        try:
            await bot.delete_message(chat_id, msg_id)
            deleted += 1
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after)
            try:
                await bot.delete_message(chat_id, msg_id)
                deleted += 1
            except Exception:
                failed += 1
        except Exception:
            # Already deleted / blocked / too old / chat not found — skip, never guess.
            failed += 1
        await asyncio.sleep(0.05)

    await message.answer(
        f"Удалено {deleted}/{len(targets)}. "
        f"Не удалось: {failed} (пропущено, без угадываний)."
    )


@router.message(Command("texts"), IsAdmin())
async def cmd_texts(message: Message) -> None:
    lines = []
    for key in sorted(DEFAULT_TEXTS):
        media = await get_text_photo(key)
        marker = (" 🎬" if media.startswith(VIDEO_PREFIX) else " 🖼") if media else ""
        lines.append(f"{key}{marker}")
    await message.answer(
        f"Редактируемые тексты:\n" + "\n".join(lines) + "\n\n"
        "Пример: /settext welcome Привет!\n"
        "/setphoto ключ — прикрепить фото или видео"
    )


@router.message(Command("settext"), IsAdmin())
async def cmd_settext(message: Message, command: CommandObject) -> None:
    raw = (command.args or "").strip()
    parts = raw.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer(
            "Нужны ключ и текст. Пример: /settext welcome Новый текст"
        )
        return
    key, value = parts
    if key not in DEFAULT_TEXTS:
        await message.answer(f"Неизвестный ключ «{key}». Список: /texts")
        return
    await set_text(key, value)
    await message.answer(
        f"Текст «{key}» обновлён:\n\n{await get_text(key)}"
    )


@router.message(Command("resettext"), IsAdmin())
async def cmd_resettext(message: Message, command: CommandObject) -> None:
    key = (command.args or "").strip()
    if not await reset_text(key):
        await message.answer(f"Неизвестный ключ «{key}». Список: /texts")
        return
    await message.answer(f"Текст «{key}» сброшен к значению по умолчанию.")


@router.message(Command("setphoto"), IsAdmin())
async def cmd_setphoto(message: Message, command: CommandObject) -> None:
    key = (command.args or "").strip()
    if key not in DEFAULT_TEXTS:
        await message.answer(f"Неизвестный ключ «{key}». Список: /texts")
        return
    _pending_setphoto[message.from_user.id] = key
    await message.answer(f"Отправь фото или видео для текста «{key}».")


@router.message(Command("resetphoto"), IsAdmin())
async def cmd_resetphoto(message: Message, command: CommandObject) -> None:
    key = (command.args or "").strip()
    if key not in DEFAULT_TEXTS:
        await message.answer(f"Неизвестный ключ «{key}». Список: /texts")
        return
    await delete_text_photo(key)
    await message.answer(f"Фото/видео для «{key}» удалено.")


@router.message(Command("trigger_open"), IsAdmin())
async def cmd_trigger_open(message: Message) -> None:
    await message.answer("Запускаю рассылку открытия записи...")
    sent = await open_registration(message.bot)
    await message.answer(f"Готово. Отправлено: {sent}.")


@router.message(Command("trigger_close"), IsAdmin())
async def cmd_trigger_close(message: Message) -> None:
    week = current_week_key()
    await clear_announced_week()
    stats = await week_stats(week)
    await message.answer(
        f"🔒 Запись на неделю {week} закрыта.\n"
        f"Новые заявки и «Занять место» больше не принимаются.\n"
        f"Зарегистрировано: {stats['registered']} · в ожидании: {stats['waiting']}."
    )


@router.message(Command("cancel_week"), IsAdmin())
async def cmd_cancel_week(message: Message) -> None:
    week = current_week_key()
    stats = await week_stats(week)
    await message.answer(
        f"Вы уверены, что хотите отменить неделю {week}?\n\n"
        f"Запись будет закрыта, напоминания не будут отправлены.\n"
        f"Сейчас зарегистрировано: {stats['registered']} чел.",
        reply_markup=cancel_week_confirm_kb(),
    )


@router.callback_query(F.data == "cw:yes", IsAdmin())
async def on_cancel_week_confirm(call: CallbackQuery) -> None:
    week = current_week_key()
    await clear_announced_week()
    await set_canceled_week(week)
    stats = await week_stats(week)
    await call.message.edit_text(
        f"🚫 Неделя {week} отменена.\n"
        f"Запись закрыта, напоминания не будут отправлены.\n"
        f"Зарегистрировано: {stats['registered']} · в ожидании: {stats['waiting']}."
    )
    await call.answer()


@router.callback_query(F.data == "cw:no", IsAdmin())
async def on_cancel_week_deny(call: CallbackQuery) -> None:
    await call.message.edit_text("Отмена недели отменена.")
    await call.answer()


@router.message(Command("trigger_reminder"), IsAdmin())
async def cmd_trigger_reminder(message: Message) -> None:
    await message.answer("Запускаю напоминания...")
    sent = await send_reminders(message.bot)
    await message.answer(f"Готово. Напоминаний отправлено: {sent}.")


# photo handler: check for /setphoto caption first, then pending setphoto, then broadcast
@router.message(F.photo, IsAdmin())
async def on_admin_photo(message: Message) -> None:
    file_id = message.photo[-1].file_id
    caption = message.caption or ""
    admin_id = message.from_user.id

    # Support inline "/setphoto key" in the photo caption.
    if caption.startswith("/setphoto"):
        parts = caption.split(maxsplit=1)
        key = parts[1].strip() if len(parts) > 1 else ""
        if key in DEFAULT_TEXTS:
            await set_text_photo(key, file_id)
            await message.answer(f"Фото прикреплено к «{key}».")
        else:
            await message.answer(f"Неизвестный ключ «{key}». Список: /texts")
        return

    # Two-step flow: /setphoto <key> then send a photo.
    key = _pending_setphoto.pop(admin_id, None)
    if key:
        await set_text_photo(key, file_id)
        await message.answer(f"Фото прикреплено к «{key}».")
        return

    # Default: broadcast this photo.
    _pending_photo[admin_id] = {"file_id": file_id, "caption": caption}
    preview = (caption + "\n\n" if caption else "") + "📩 Разослать это фото всем подписчикам?"
    await message.answer(preview, reply_markup=broadcast_confirm_kb())


# video handler: only attaches a video to a text (no video broadcast flow).
@router.message(F.video, IsAdmin())
async def on_admin_video(message: Message) -> None:
    file_id = message.video.file_id
    caption = message.caption or ""
    admin_id = message.from_user.id

    # Inline "/setphoto key" in the video caption, or the two-step flow.
    if caption.startswith("/setphoto"):
        parts = caption.split(maxsplit=1)
        key = parts[1].strip() if len(parts) > 1 else ""
        _pending_setphoto.pop(admin_id, None)
    else:
        key = _pending_setphoto.pop(admin_id, None) or ""

    if not key:
        await message.answer(
            "Чтобы прикрепить видео к тексту: /setphoto ключ, затем отправь видео."
        )
        return
    if key not in DEFAULT_TEXTS:
        await message.answer(f"Неизвестный ключ «{key}». Список: /texts")
        return
    await set_text_video(key, file_id)
    await message.answer(f"Видео прикреплено к «{key}».")


@router.callback_query(F.data == "bc:yes", IsAdmin())
async def on_broadcast_photo_confirm(cb: CallbackQuery, bot: Bot) -> None:
    data = _pending_photo.pop(cb.from_user.id, None)
    if not data:
        await cb.answer("Нет ожидающего фото.", show_alert=True)
        return
    users = await get_subscribed_users()
    sent = await broadcast_photo(
        bot, users, data["file_id"], data["caption"] or None
    )
    try:
        await cb.message.edit_text(f"📸 Разослано {sent}/{len(users)} подписчикам.")
    except Exception:
        pass
    await cb.answer()


@router.callback_query(F.data == "bc:no", IsAdmin())
async def on_broadcast_photo_cancel(cb: CallbackQuery) -> None:
    _pending_photo.pop(cb.from_user.id, None)
    try:
        await cb.message.edit_text("Рассылка фото отменена.")
    except Exception:
        pass
    await cb.answer("Отменено")
