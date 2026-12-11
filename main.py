import asyncio
import contextlib
import gzip
import hashlib
import json
import logging
import mimetypes
import os
import re
import secrets
import time
from collections import deque
from datetime import date as date_cls, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from aiogram import Dispatcher, Router
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.web_app import safe_parse_webapp_init_data
# pyright: reportMissingImports=false
import aiohttp
from aiohttp import web

from common import (
    BOT_TOKEN,
    CATEGORIES,
    CATEGORY_ICONS,
    CATEGORY_TITLES,
    TIME_RE,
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
    valid_date,
)
import db
from voice import close_http as close_voice_http, router as voice_router

PORT = int(os.getenv("PORT", "8080"))
INDEX_FILE = Path(__file__).parent / "webapp" / "index.html"

WEBHOOK_PATH = "/webhook"
_webhook_from_env = os.getenv("WEBHOOK_SECRET", "").strip()
WEBHOOK_SECRET = _webhook_from_env or secrets.token_urlsafe(32)
WEBHOOK_URL = f"{WEBAPP_URL}{WEBHOOK_PATH}"

REMINDER_HOUR = int(os.getenv("REMINDER_HOUR", "9"))
SHOW_TITLES = os.getenv("NOTIFY_SHOW_TITLES", "0") == "1"

SEX_IDEA_CATEGORIES = {
    "🔥 Страстная ночь",
    "🌹 Романтический вечер",
    "✨ Эксперименты и фантазии",
}
ALLOWED_REACTIONS = ["❤️", "🔥", "😍", "😂", "👍", "🎉", "😮", "🥰"]
ALLOWED_REMIND_BEFORE = {0, 5, 15, 30, 60, 120, 180, 360, 720, 1440, 2880}


def _origin(url: str) -> str:
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}"


ALLOWED_ORIGINS = {_origin(WEBAPP_URL)} | {
    o.strip().rstrip("/")
    for o in os.getenv("ALLOWED_ORIGINS", "").split(",")
    if o.strip()
}

MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
INIT_DATA_MAX_AGE = int(os.getenv("INIT_DATA_MAX_AGE", str(6 * 3600)))
RATE_LIMIT_READ = int(os.getenv("RATE_LIMIT_READ", "90"))
RATE_LIMIT_WRITE = int(os.getenv("RATE_LIMIT_WRITE", "40"))
RATE_WINDOW = 60

dp = Dispatcher()
router = Router()
dp.include_router(router)
dp.include_router(voice_router)

bot_username: str = ""


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def invite_link(code: str) -> str:
    return f"https://t.me/{bot_username}?start=ref_{code}"


def title_part(title: str) -> str:
    return f" «{title}»" if SHOW_TITLES else ""


_rate_hits: dict[int, deque] = {}
_new_cache: dict[int, tuple[float, bool]] = {}
_NEW_CACHE_MAX = 5000
NEW_ACTIVITY_TTL = 45


def _new_cache_put(uid: int, val: bool) -> None:
    if len(_new_cache) >= _NEW_CACHE_MAX:
        now = time.monotonic()
        stale = [k for k, v in _new_cache.items() if now - v[0] > NEW_ACTIVITY_TTL * 2]
        for k in stale:
            _new_cache.pop(k, None)
        if len(_new_cache) >= _NEW_CACHE_MAX:
            _new_cache.clear()
    _new_cache[uid] = (time.monotonic(), val)


def rate_limit(uid: int, *, write: bool = False) -> None:
    now = time.monotonic()
    q = _rate_hits.setdefault(uid, deque())
    while q and now - q[0] > RATE_WINDOW:
        q.popleft()
    limit = RATE_LIMIT_WRITE if write else RATE_LIMIT_READ
    if len(q) >= limit:
        raise ApiError("Слишком много запросов, подождите минуту", 429)
    q.append(now)
    if len(_rate_hits) > 2000:
        stale = [
            k for k, v in _rate_hits.items() if not v or now - v[-1] > RATE_WINDOW * 2
        ]
        for k in stale:
            del _rate_hits[k]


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
        f"{notice}Привет, {me.first_name}! Это общий календарь на двоих: планируйте даты и встречи и отвечайте на них в пару касаний.",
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
        f"Отправьте эту ссылку второму человеку — после перехода по ней вы будете связаны (действует {days} дн.):\n\n"
        + invite_link(user["invite_code"])
    )


@router.message(Command("unlink"))
async def cmd_unlink(message: Message):
    user = await db.get_or_create_user(message.from_user.id)
    if not user["partner_id"]:
        await message.answer("У вас нет партнёра — отвязывать нечего.")
        return
    await message.answer(
        "Отвязать партнёра? Общие данные будут удалены навсегда через 24 часа. За это время вы сможете передумать и восстановить связь.",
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
        await call.message.edit_text("Готово: связь разорвана. Данные будут удалены через 24 часа.")
        notify(partner, "💔 Партнёр отвязал вас. У вас есть 24 часа, чтобы восстановить связь и вернуть данные.")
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
    if event["status"] == status:
        await call.answer("Уже отмечено")
        return
    await db.set_status(event_id, status)
    await db.bump_pair_rev(db.pair_key(event["created_by"], event["target_user"]))

    icon = "✅" if status == "accepted" else "❌"
    who = call.from_user.first_name
    notify(
        event["created_by"],
        f"{icon} {who} ответил(а) на событие {fmt_range(event['date'], event.get('date_end', ''))}{title_part(event['title'])}.",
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


def _add_cors(request: web.Request, response: web.StreamResponse) -> None:
    origin = request.headers.get("Origin")
    if origin and origin in ALLOWED_ORIGINS:
        h = response.headers
        h["Access-Control-Allow-Origin"] = origin
        h["Vary"] = "Origin"
        h["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
        h["Access-Control-Allow-Headers"] = "Content-Type, X-Init-Data, X-TZ, If-None-Match"
        h["Access-Control-Expose-Headers"] = "ETag, X-Rev"
        h["Access-Control-Max-Age"] = "86400"


@web.middleware
async def gzip_middleware(request: web.Request, handler):
    response = await handler(request)
    if (
        isinstance(response, web.Response)
        and response.status == 200
        and response.body
        and len(response.body) > 1024
        and "Content-Encoding" not in response.headers
        and request.path.startswith("/api")
        and "gzip" in request.headers.get("Accept-Encoding", "").lower()
    ):
        try:
            compressed = gzip.compress(response.body, compresslevel=4)
            response.body = compressed
            response.headers["Content-Encoding"] = "gzip"
            response.headers["Vary"] = "Accept-Encoding"
            response.headers.pop("Content-Length", None)
        except Exception as e:
            logging.error("Gzip compression failed: %s", e)
    return response


@web.middleware
async def api_middleware(request: web.Request, handler):
    rev_box: dict = {}
    db.rev_holder.set(rev_box)
    try:
        if request.method == "OPTIONS":
            response = web.Response(status=204)
        else:
            response = await handler(request)
    except ApiError as e:
        response = web.json_response({"error": e.message}, status=e.status)
    except web.HTTPException as e:
        response = e
    except db.DbError:
        logging.exception("Ошибка базы данных")
        response = web.json_response({"error": "Сервис временно недоступен, попробуйте позже"}, status=503)
    except Exception:
        logging.exception("Необработанная ошибка в API")
        response = web.json_response({"error": "Внутренняя ошибка сервера"}, status=500)

    if rev_box.get("rev") and response.status < 400:
        response.headers["X-Rev"] = str(rev_box["rev"])

    if request.path.startswith(("/css/", "/js/")):
        response.headers.setdefault("Cache-Control", "no-cache")

    if not response.headers.get("Content-Security-Policy"):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' https://telegram.org; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob: https://*.supabase.co; "
            "connect-src 'self' https://*.supabase.co; "
            "object-src 'none'; "
            "base-uri 'self'; "
            "form-action 'self'; "
            "frame-ancestors https://web.telegram.org https://*.telegram.org;"
        )
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")

    _add_cors(request, response)
    return response


def authenticate(request: web.Request, write: bool = False):
    raw = request.headers.get("X-Init-Data", "")
    try:
        data = safe_parse_webapp_init_data(BOT_TOKEN, raw)
    except ValueError:
        raise ApiError("unauthorized", 401)
    if data.user is None or time.time() - data.auth_date.timestamp() > INIT_DATA_MAX_AGE:
        raise ApiError("session expired", 401)
    rate_limit(data.user.id, write=write)
    return data.user

async def read_json(request: web.Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        raise ApiError("Некорректный запрос")
    if not isinstance(body, dict):
        raise ApiError("Некорректный запрос")
    return body


def _int_param(request: web.Request, name: str) -> int:
    try:
        return int(request.match_info[name])
    except (KeyError, ValueError):
        raise ApiError("Некорректный запрос")


def normalize_items(raw) -> list:
    if not isinstance(raw, list):
        return []
    result = []
    for item in raw[: db.MAX_ITEMS_PER_EVENT]:
        if isinstance(item, dict):
            text = str(item.get("text", "")).strip()[:200]
            checked = bool(item.get("checked", False))
        elif isinstance(item, str):
            text, checked = item.strip()[:200], False
        else:
            continue
        if text:
            result.append({"text": text, "checked": checked})
    return result


def _extract_idea_lines(description: str) -> list[str]:
    out = []
    for line in (description or "").splitlines():
        s = line.strip()
        if s.startswith("• "):
            t = s[2:].strip()
            if t:
                out.append(t)
    return out


def parse_event_payload(body: dict) -> dict:
    description = str(body.get("description", "")).strip()
    date = str(body.get("date", ""))
    date_end = str(body.get("date_end") or "").strip()
    event_time = str(body.get("time") or "").strip()
    category = str(body.get("category", "rest"))
    color = str(body.get("color", "")).strip()
    visibility = str(body.get("visibility") or "shared").strip()
    try:
        remind_before = int(body.get("remind_before", 0))
    except (TypeError, ValueError):
        remind_before = 0
    if category not in CATEGORIES:
        raise ApiError("Неизвестная категория")
    if len(description) > 2000:
        raise ApiError("Слишком длинный текст")
    if not valid_date(date):
        raise ApiError("Некорректная дата")
    if date_end:
        if not valid_date(date_end):
            raise ApiError("Некорректная дата окончания")
        if date_end < date:
            raise ApiError("Дата окончания раньше даты начала")
        try:
            span = (date_cls.fromisoformat(date_end) - date_cls.fromisoformat(date)).days
        except ValueError:
            raise ApiError("Некорректная дата окончания")
        if span > 366:
            raise ApiError("Слишком длинный диапазон (максимум 366 дней)")
    if event_time and not TIME_RE.match(event_time):
        raise ApiError("Некорректное время")
    if category in ("personal", "todo", "shop", "sex"):
        # Для этих категорий разрешаем цвета и напоминания
        if color not in db.TODO_COLORS:
            # Если цвет не передан, ставим дефолтный (например, фиолетовый)
            color = db.TODO_COLORS[6] if not color else color
            if color not in db.TODO_COLORS:
                raise ApiError("Некорректный цвет")
        
        if remind_before not in ALLOWED_REMIND_BEFORE:
            raise ApiError("Недопустимое время напоминания")
        if remind_before and not event_time:
            raise ApiError("Напоминание возможно только если указано время")
        
        if category == "personal":
            if visibility not in ("shared", "private"):
                raise ApiError("Некорректная видимость")
        else:
            visibility = "shared"
    else:
        remind_before = 0
        visibility = "shared"
        if category == "rest":
            date_end = ""
        color = ""
    if date_end == date:
        date_end = ""
    raw_title = str(body.get("title") or "").strip()[:100]
    title = (
        raw_title
        if (category in ("todo", "personal") and raw_title)
        else CATEGORY_TITLES.get(category, "Событие")
    )
    return {
        "title": title,
        "description": description,
        "date": date,
        "date_end": date_end,
        "time": event_time,
        "category": category,
        "color": color,
        "remind_before": remind_before,
        "visibility": visibility,
        "items": normalize_items(body.get("checklist")) if category == "shop" else [],
    }


def event_to_dict(e: dict, uid: int) -> dict:
    is_creator = e["created_by"] == uid
    partner_id = e["target_user"] if is_creator else e["created_by"]
    reactions = e.get("reactions", {}) or {}
    my_reaction = reactions.get(uid, "")
    partner_reaction = reactions.get(partner_id, "")
    idea_responses = e.get("idea_responses", {}) or {}
    overall = e["status"]
    visibility = e.get("visibility", "shared")
    date_end = e.get("date_end") or e["date"]
    idea_lines = _extract_idea_lines(e["description"]) if e["category"] == "sex" else []
    ideas_out = []
    for i, text in enumerate(idea_lines):
        r = idea_responses.get(i) or {}
        own = r.get("status", "")
        if own:
            effective = own
        elif overall == "accepted":
            effective = "accepted"
        elif overall == "declined":
            effective = "declined"
        else:
            effective = ""
        ideas_out.append({
            "idx": i,
            "text": text,
            "status": own,
            "effective": effective,
            "by": r.get("user_id"),
        })
    can_respond_ideas = not is_creator and overall == "pending" and len(ideas_out) > 0
    can_edit = is_creator or e["category"] in ("todo",)
    return {
        "id": e["id"],
        "title": e["title"],
        "description": e["description"],
        "date": e["date"],
        "date_end": date_end,
        "time": e["time"],
        "category": e["category"],
        "status": e["status"],
        "color": e.get("color", ""),
        "remind_before": e.get("remind_before", 0),
        "visibility": visibility,
        "is_private": visibility == "private",
        "reaction_mine": my_reaction,
        "reaction_partner": partner_reaction,
        "decline_comment_creator": e.get("decline_comment_creator", ""),
        "decline_comment_target": e.get("decline_comment_target", ""),
        "my_comment_slot": "creator" if is_creator else "target",
        "my_decline_comment": (
            e.get("decline_comment_creator", "")
            if is_creator
            else e.get("decline_comment_target", "")
        ),
        "is_creator": is_creator,
        "can_edit": can_edit,
        "checklist": e["checklist"],
        "comments": e.get("comments", []),
        "ideas": ideas_out,
        "can_respond_ideas": can_respond_ideas,
        "alt_date": e.get("alt_date", ""),
        "alt_time": e.get("alt_time", ""),
        "archived_at": e.get("archived_at", 0),
    }


async def member_event(request: web.Request, uid: int) -> dict:
    event = await db.get_event(_int_param(request, "id"))
    if event is None:
        raise ApiError("Событие не найдено", 404)
    if uid not in (event["created_by"], event["target_user"]):
        raise ApiError("Нет доступа", 403)
    return event


def parse_month(raw) -> tuple:
    if raw is None:
        now = datetime.now(timezone.utc)
        year, month = now.year, now.month
    else:
        m = MONTH_RE.match(raw)
        if not m or not 1 <= int(m.group(2)) <= 12 or not 2000 <= int(m.group(1)) <= 2100:
            raise ApiError("Некорректный месяц")
        year, month = int(m.group(1)), int(m.group(2))
    ny, nm = (year + 1, 1) if month == 12 else (year, month + 1)
    return f"{year:04d}-{month:02d}-01", f"{ny:04d}-{nm:02d}-01"


async def health_check(_: web.Request) -> web.Response:
    return web.json_response({"status": "ok"})

async def api_config(request: web.Request) -> web.Response:
    """Статичные данные (цвета, реакции, время напоминаний). Идеи — в /api/state."""
    authenticate(request)  # проверка авторизации и rate limit
    body = json.dumps({
        "todo_colors": db.TODO_COLORS,
        "allowed_reactions": ALLOWED_REACTIONS,
        "allowed_remind_before": sorted(ALLOWED_REMIND_BEFORE),
    }, ensure_ascii=False)
    return web.Response(text=body, content_type="application/json", headers={"Cache-Control": "private, max-age=3600"})


async def api_state(request: web.Request) -> web.Response:
    tg_user = authenticate(request)
    user = await db.get_or_create_user(tg_user.id)
    tz = request.headers.get("X-TZ", "").strip()
    if tz and tz != user["tz"] and get_zone(tz):
        await db.set_timezone(tg_user.id, tz)

    has_partner = bool(user["partner_id"])
    pk = db.pair_key(tg_user.id, user["partner_id"]) if has_partner else ""

    etag_in = request.headers.get("If-None-Match")

    # Быстрый путь: клиент прислал ETag → проверяем только rev (1 RTT)
    if has_partner and etag_in:
        rev = await db.get_pair_rev(pk)
        etag = f'"{rev}"'
        if etag_in == etag:
            return web.Response(status=304, headers={"ETag": etag, "Cache-Control": "no-store"})
    else:
        rev = None  # получим параллельно ниже

    start, end = parse_month(request.query.get("month"))
    link = ""
    if not has_partner:
        user = await db.ensure_invite(user)
        link = invite_link(user["invite_code"])

    # Локальная дата пользователя для moods
    tz_obj = get_zone(user["tz"]) or timezone.utc
    local_now = datetime.now(timezone.utc).astimezone(tz_obj)
    today_local = local_now.strftime("%Y-%m-%d")

    async def _safe_stats():
        if not has_partner:
            return None
        try:
            return await db.pair_stats(tg_user.id, user["partner_id"])
        except Exception:
            logging.exception("Не удалось получить статистику")
            return None

    async def _safe_moods_raw():
        if not has_partner:
            return []
        try:
            return await db.get_moods(pk, today_local)
        except Exception:
            logging.exception("Не удалось получить настроение")
            return []

    async def _safe_sex_ideas():
        try:
            return await db.get_sex_ideas(tg_user.id, user["partner_id"] if has_partner else None)
        except Exception:
            logging.exception("Не удалось получить идеи")
            return []

    async def _has_new_cached():
        hit = _new_cache.get(tg_user.id)
        if hit and time.monotonic() - hit[0] < NEW_ACTIVITY_TTL:
            return hit[1]
        val = await db.has_new_activity(tg_user.id)
        _new_cache_put(tg_user.id, val)
        return val

    # Собираем все задачи, включая get_pair_rev если он ещё не получен
    tasks = [
        db.list_events_range(tg_user.id, start, end),
        _safe_stats(),
        db.get_user_balance(tg_user.id),
        _safe_moods_raw(),
        _safe_sex_ideas(),
        _has_new_cached(),
    ]
    if rev is None:
        tasks.append(db.get_pair_rev(pk) if has_partner else asyncio.sleep(0, 0))

    results = await asyncio.gather(*tasks)
    events, stats, balance, moods_raw, sex_ideas, has_new = results[:6]
    if rev is None:
        rev = results[6]

    etag = f'"{rev}"'

    # Собираем moods в нужный формат
    moods = None
    if has_partner:
        by_user = {m["user_id"]: m for m in moods_raw}
        mine = by_user.get(tg_user.id) or {"emoji": "", "text": "", "updated_at": 0}
        partner = by_user.get(user["partner_id"]) or {"emoji": "", "text": "", "updated_at": 0}
        moods = {"date": today_local, "mine": mine, "partner": partner}

    body = json.dumps(
        {
            "has_partner": has_partner,
            "is_unlinking": bool(user.get("unlinked_at")),
            "invite_link": link,
            "month": start[:7],
            "events": [event_to_dict(e, tg_user.id) for e in events],
            "stats": stats,
            "my_id": tg_user.id,
            "balance": balance,
            "has_new_challenges": has_new,
            "moods": moods,
            "sex_ideas": sex_ideas,
        },
        ensure_ascii=False,
    )

    headers = {"ETag": etag, "Cache-Control": "no-store"}
    return web.Response(text=body, content_type="application/json", headers=headers)


async def api_create_event(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    user = await db.get_or_create_user(tg_user.id)
    data = parse_event_payload(await read_json(request))
    if data["category"] != "personal" and not user["partner_id"]:
        raise ApiError("Сначала свяжитесь с партнёром", 409)
    if await db.count_events_created(tg_user.id) >= db.MAX_EVENTS_PER_USER:
        raise ApiError("Достигнут лимит событий", 409)
    is_private_personal = data["category"] == "personal" and data["visibility"] == "private"
    if is_private_p