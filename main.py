"""Точка входа: бот (aiogram) + aiohttp web-сервер + cron-циклы.

API Mini App живёт в api.py — здесь только:
- бот-хендлеры (start/invite/unlink/inline-ответы)
- webhook aiogram
- отдача статики webapp/
- фоновые задачи: напоминания, архивация, истечение челленджей
- main() — сборка и запуск
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import mimetypes
import os
import re
import secrets
import time
from datetime import date as date_cls, datetime, timedelta, timezone
from pathlib import Path

from aiogram import Dispatcher, Router  # type: ignore[import-not-found]
from aiogram.filters import Command, CommandObject, CommandStart  # type: ignore[import-not-found]
from aiogram.types import (  # type: ignore[import-not-found]
    BotCommand,
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.webhook.aiohttp_server import (  # type: ignore[import-not-found]
    SimpleRequestHandler,
    setup_application,
)
from aiohttp import web  # type: ignore[import-not-found]

import api
import db
from common import (
    BOT_TOKEN,
    WEBAPP_URL,
    bot,
    challenge_deeplink_keyboard,
    event_deeplink_keyboard,
    event_reply_keyboard,
    fmt_range,
    get_zone,
    humanize_minutes as _humanize_minutes,
    notify,
    open_app_keyboard,
    safe_send,
    set_bot_username,
)
from voice import close_http as close_voice_http, router as voice_router

# ---------- Конфиг ----------

PORT = int(os.getenv("PORT", "8080"))
INDEX_FILE = Path(__file__).parent / "webapp" / "index.html"
WEBAPP_DIR = Path(__file__).parent / "webapp"

WEBHOOK_PATH = "/webhook"
_webhook_from_env = os.getenv("WEBHOOK_SECRET", "").strip()
WEBHOOK_SECRET = _webhook_from_env or secrets.token_urlsafe(32)
WEBHOOK_URL = f"{WEBAPP_URL}{WEBHOOK_PATH}"

REMINDER_HOUR = int(os.getenv("REMINDER_HOUR", "9"))
SHOW_TITLES = os.getenv("NOTIFY_SHOW_TITLES", "0") == "1"

# ---------- Aiogram ----------

dp = Dispatcher()
router = Router()
dp.include_router(router)
dp.include_router(voice_router)

bot_username: str = ""


def title_part(title: str) -> str:
    return f" «{title}»" if SHOW_TITLES else ""


def invite_link(code: str) -> str:
    return f"https://t.me/{bot_username}?start=ref_{code}"


# ---------- Бот: команды ----------

@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject):
    me = message.from_user
    user = await db.get_or_create_user(me.id)
    notice = ""
    args = command.args or ""
    if args.startswith("ref_"):
        inviter = await db.get_user_by_code(args[4:])
        if inviter is None or inviter["telegram_id"] == me.id:
            notice = "⚠️ Эта пригласительная ссылка недействительна.\n\n"
        elif user["partner_id"] == inviter["telegram_id"]:
            notice = "Вы уже связаны с этим партнёром 💞\n\n"
        elif user["partner_id"] or inviter["partner_id"]:
            notice = "⚠️ У одного из вас уже есть пара, связать не получилось.\n\n"
        elif inviter["invite_expires"] < time.time():
            notice = "⚠️ Срок действия ссылки истёк. Попросите партнёра прислать новую (/invite).\n\n"
        elif await db.link_partners(me.id, inviter["telegram_id"]):
            notice = "💞 Готово! Вы связаны с партнёром.\n\n"
            await safe_send(
                inviter["telegram_id"],
                f"💞 {me.full_name} принял(а) ваше приглашение. Теперь у вас общий календарь!",
            )
        else:
            notice = "⚠️ Не получилось связать вас (кто-то уже занят). Попробуйте ещё раз.\n\n"
    await message.answer(
        f"{notice}Привет, {me.first_name}! Это общий календарь на двоих: "
        f"планируйте даты и встречи и отвечайте на них в пару касаний.",
        reply_markup=open_app_keyboard(),
    )


@router.message(Command("invite"))
async def cmd_invite(message: Message):
    user = await db.get_or_create_user(message.from_user.id)
    if user["partner_id"]:
        await message.answer("У вас уже есть партнёр 💞", reply_markup=open_app_keyboard())
        return
    user = await db.ensure_invite(user)
    days = db.INVITE_TTL // 86400
    await message.answer(
        f"Отправьте эту ссылку второму человеку — после перехода по ней вы будете связаны "
        f"(действует {days} дн.):\n\n" + invite_link(user["invite_code"])
    )


@router.message(Command("unlink"))
async def cmd_unlink(message: Message):
    user = await db.get_or_create_user(message.from_user.id)
    if not user["partner_id"]:
        await message.answer("У вас нет партнёра — отвязывать нечего.")
        return
    await message.answer(
        "Отвязать партнёра? Общие данные будут удалены навсегда через 24 часа. "
        "За это время вы сможете передумать и восстановить связь.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="Да, отвязать", callback_data="unlink:yes"),
                    InlineKeyboardButton(text="Отмена", callback_data="unlink:no"),
                ]
            ]
        ),
    )


@router.callback_query(lambda c: c.data == "unlink:no")
async def unlink_cancel(call: CallbackQuery):
    await call.message.edit_text("Отменено.")
    await call.answer()


@router.callback_query(lambda c: c.data == "unlink:yes")
async def unlink_confirm(call: CallbackQuery):
    partner = await db.unlink_partners(call.from_user.id)
    if partner is None:
        await call.message.edit_text("У вас нет партнёра.")
    else:
        await call.message.edit_text(
            "Готово: связь разорвана. Данные будут удалены через 24 часа."
        )
        notify(
            partner,
            "💔 Партнёр отвязал вас. У вас есть 24 часа, чтобы восстановить связь и вернуть данные.",
        )
    await call.answer()


@router.callback_query(lambda c: c.data and c.data.startswith("ev:"))
async def event_inline_action(call: CallbackQuery):
    try:
        _, action, raw_id = call.data.split(":", 2)
        event_id = int(raw_id)
    except (ValueError, AttributeError):
        await call.answer("Некорректное действие", show_alert=False)
        return
    event = await db.get_event(event_id)
    if event is None:
        await call.answer("Событие не найдено", show_alert=True)
        return
    if call.from_user.id != event["target_user"]:
        logging.warning(
            "inline respond rejected: event=%s caller=%s target=%s action=%s",
            event_id, call.from_user.id, event["target_user"], action,
        )
        await call.answer("Отвечать может только приглашённый", show_alert=True)
        return
    if event["category"] in ("shop", "todo", "personal"):
        logging.info(
            "inline respond ignored (category=%s): event=%s caller=%s action=%s",
            event["category"], event_id, call.from_user.id, action,
        )
        await call.answer("Это не требует ответа", show_alert=True)
        return
    if action == "accept":
        status = "accepted"
    elif action == "decline":
        status = "declined"
    else:
        await call.answer("Неизвестное действие", show_alert=False)
        return

    logging.info(
        "inline respond: event=%s caller=%s action=%s prev_status=%s",
        event_id, call.from_user.id, action, event["status"],
    )

    if event["status"] != "pending":
        logging.warning(
            "inline respond rejected (not pending): event=%s caller=%s prev=%s action=%s",
            event_id, call.from_user.id, event["status"], action,
        )
        await call.answer("Событие уже обработано", show_alert=True)
        return
    await db.set_status(event_id, status)
    await db.bump_pair_rev(db.pair_key(event["created_by"], event["target_user"]))

    icon = "✅" if status == "accepted" else "❌"
    who = call.from_user.first_name
    notify(
        event["created_by"],
        f"{icon} {who} ответил(а) на событие "
        f"{fmt_range(event['date'], event.get('date_end', ''))}{title_part(event['title'])}.",
    )
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await call.answer("Готово")


@router.error()
async def on_error(event: ErrorEvent):
    logging.error("Ошибка в обработчике бота", exc_info=event.exception)
    update = event.update
    msg = update.message or (update.callback_query.message if update.callback_query else None)
    if msg:
        with contextlib.suppress(Exception):
            await msg.answer("⚠️ Что-то пошло не так, попробуйте ещё раз чуть позже.")


# ---------- Статика webapp/ ----------

async def index_handler(_: web.Request) -> web.StreamResponse:
    if not INDEX_FILE.exists():
        return web.Response(text="webapp/index.html not found", status=404)
    return web.FileResponse(INDEX_FILE)


async def static_handler(request: web.Request) -> web.StreamResponse:
    rel = request.match_info.get("path", "")
    if not rel or ".." in rel.split("/"):
        raise web.HTTPNotFound()
    target = (WEBAPP_DIR / rel).resolve()
    try:
        target.relative_to(WEBAPP_DIR.resolve())
    except ValueError:
        raise web.HTTPNotFound()
    if not target.is_file():
        raise web.HTTPNotFound()
    return web.FileResponse(target)


# ---------- Cron: напоминания ----------

async def _reminder_loop() -> None:
    """Раз в минуту проверяет события, по которым пора напомнить."""
    while True:
        try:
            await _process_reminders()
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("Ошибка в reminder loop")
        await asyncio.sleep(60)


async def _process_reminders() -> None:
    now = datetime.now(timezone.utc)
    # окно: сегодня и завтра (локально у каждого своя TZ — учитываем через tz в БД)
    date_from = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    date_to = (now + timedelta(days=2)).strftime("%Y-%m-%d")
    candidates = await db.reminder_candidates(date_from, date_to)
    for c in candidates:
        try:
            await _maybe_remind(c, now)
        except Exception:
            logging.exception("Не удалось обработать напоминание event=%s", c.get("event_id"))


async def _maybe_remind(c: dict, now_utc: datetime) -> None:
    tz_obj = get_zone(c.get("tz", "")) or timezone.utc
    local_now = now_utc.astimezone(tz_obj)
    event_date = c["date"]
    event_time = c.get("time", "") or ""
    remind_before = int(c.get("remind_before") or 0)

    # Дата окончания диапазона — напоминаем в день начала
    if not event_time:
        # без времени — напоминаем в REMINDER_HOUR по локальному времени в день начала
        if event_date != local_now.strftime("%Y-%m-%d"):
            return
        if local_now.hour < REMINDER_HOUR:
            return
        await _send_reminder(c, local_now)
        return

    # со временем
    try:
        hh, mm = event_time.split(":")
        event_dt_local = datetime.fromisoformat(event_date).replace(
            hour=int(hh), minute=int(mm), tzinfo=tz_obj
        )
    except (ValueError, TypeError):
        return
    trigger = event_dt_local - timedelta(minutes=remind_before)
    if local_now < trigger:
        return
    # не напоминаем, если событие уже прошло больше чем на сутки
    if local_now > event_dt_local + timedelta(days=1):
        return
    await _send_reminder(c, local_now)


async def _send_reminder(c: dict, local_now: datetime) -> None:
    user_id = c["user_id"]
    if await db.mark_reminded(c["event_id"], user_id):
        text = (
            f"⏰ Напоминание: {fmt_range(c['date'], c.get('date_end', ''))}"
            f"{title_part(c['title'])}."
        )
        keyboard = event_deeplink_keyboard(c["event_id"], c["date"])
        notify(user_id, text, keyboard)


# ---------- Cron: архивация старых событий ----------

async def _archive_loop() -> None:
    """Раз в час: архивирует события, закончившиеся 30+ дней назад; чистит архив старше 90 дней."""
    while True:
        try:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")
            n = await db.archive_old_events(cutoff)
            if n:
                logging.info("Архивировано событий: %s", n)
            purge_cutoff = int((datetime.now(timezone.utc) - timedelta(days=90)).timestamp())
            m = await db.purge_archived_events(purge_cutoff)
            if m:
                logging.info("Удалено из архива: %s", m)
            await db.purge_old_reminders(cutoff)
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("Ошибка в archive loop")
        await asyncio.sleep(3600)


# ---------- Cron: истечение челленджей ----------

async def _challenges_loop() -> None:
    """Раз в минуту: помечает истёкшие челленджи и снимает штраф."""
    while True:
        try:
            expired = await db.process_expired_challenges()
            for c in expired:
                notify(
                    c["target_id"],
                    f"⌛ Время на челлендж «{c['text']}» истекло. Штраф: {c['penalty']} очков.",
                )
                notify(
                    c["creator_id"],
                    f"⌛ Челлендж «{c['text']}» истёк. Партнёр не выполнил его вовремя.",
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("Ошибка в challenges loop")
        await asyncio.sleep(60)


# ---------- Cron: отложенное удаление после unlink ----------

async def _unlink_cleanup_loop() -> None:
    """Раз в час: если прошло 24ч после unlink — удаляет общие данные окончательно."""
    while True:
        try:
            cutoff = int(time.time()) - 24 * 3600
            # Находим всех, кто в soft-unlink и время вышло
            rs = await db._exec(  # type: ignore[attr-defined]
                "SELECT telegram_id FROM users WHERE unlinked_at > 0 AND unlinked_at < ?",
                (cutoff,),
            )
            for (uid,) in rs.rows:
                await db.finalize_unlink(uid)
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("Ошибка в unlink cleanup loop")
        await asyncio.sleep(3600)


# ---------- Webhook ----------

async def on_startup(app: web.Application) -> None:
    global bot_username
    await db.init_db()
    me = await bot.get_me()
    set_bot_username(me.username or "")
    bot_username = (me.username or "").lstrip("@")
    webhook_url = WEBHOOK_URL
    await bot.set_webhook(
        webhook_url,
        secret_token=WEBHOOK_SECRET,
        drop_pending_updates=True,
        allowed_updates=dp.resolve_used_update_types(),
    )
    await bot.set_my_commands([
        BotCommand(command="start", description="Запустить бота"),
        BotCommand(command="invite", description="Ссылка-приглашение для партнёра"),
        BotCommand(command="unlink", description="Отвязать партнёра"),
    ])
    logging.info("Webhook установлен: %s", webhook_url)

    # Фоновые циклы
    app["bg_tasks"] = [
        asyncio.create_task(_reminder_loop()),
        asyncio.create_task(_archive_loop()),
        asyncio.create_task(_challenges_loop()),
        asyncio.create_task(_unlink_cleanup_loop()),
    ]


async def on_shutdown(app: web.Application) -> None:
    for t in app.get("bg_tasks", []):
        t.cancel()
    for t in app.get("bg_tasks", []):
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await t
    with contextlib.suppress(Exception):
        await bot.delete_webhook()
    with contextlib.suppress(Exception):
        await close_voice_http()
    await db.close_db()
    await bot.session.close()


# ---------- main ----------

def build_app() -> web.Application:
    app = web.Application(middlewares=[api.gzip_middleware, api.api_middleware])

    # API Mini App
    api.register_api(app)

    # Webhook aiogram
    handler = SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=WEBHOOK_SECRET,
    )
    handler.register(app, path=WEBHOOK_PATH)
    setup_application(app, dp, bot=bot)

    # Статика Mini App
    app.router.add_get("/", index_handler)
    app.router.add_get("/{path:.*}", static_handler)

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    mimetypes.add_type("application/javascript", ".js")
    mimetypes.add_type("text/css", ".css")
    app = build_app()
    web.run_app(app, host="0.0.0.0", port=PORT, print=None)


if __name__ == "__main__":
    main()