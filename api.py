"""HTTP API Mini App. Вынесено из main.py.

Контракт для main.py:
    import api
    app = web.Application(middlewares=[api.gzip_middleware, api.api_middleware])
    api.register_api(app)

Внутри:
- authenticate(request, write) — проверка X-Init-Data + rate limit
- ApiError — единый формат ошибок
- middleware: api_middleware (rev/CSP/CORS/errors) + gzip_middleware
- register_api(app) — регистрирует все роуты
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
import re
import time
from collections import deque
from datetime import date as date_cls, datetime, timezone
from urllib.parse import urlsplit

from aiogram.utils.web_app import safe_parse_webapp_init_data  # type: ignore[import-not-found]
from aiohttp import web  # type: ignore[import-not-found]

import db
from common import (
    BOT_TOKEN,
    CATEGORIES,
    CATEGORY_TITLES,
    TIME_RE,
    WEBAPP_URL,
    fmt_range,
    get_zone,
    notify,
    valid_date,
)

# ---------- Константы ----------

MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
INIT_DATA_MAX_AGE = int(os.getenv("INIT_DATA_MAX_AGE", str(6 * 3600)))
RATE_LIMIT_READ = int(os.getenv("RATE_LIMIT_READ", "90"))
RATE_LIMIT_WRITE = int(os.getenv("RATE_LIMIT_WRITE", "40"))
RATE_WINDOW = 60

ALLOWED_REACTIONS = ["❤️", "🔥", "😍", "😂", "👍", "🎉", "😮", "🥰"]
ALLOWED_REMIND_BEFORE = {0, 5, 15, 30, 60, 120, 180, 360, 720, 1440, 2880}

SHOW_TITLES = os.getenv("NOTIFY_SHOW_TITLES", "0") == "1"


def _origin(url: str) -> str:
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}"


ALLOWED_ORIGINS = {_origin(WEBAPP_URL)} | {
    o.strip().rstrip("/")
    for o in os.getenv("ALLOWED_ORIGINS", "").split(",")
    if o.strip()
}


def _title_part(title: str) -> str:
    return f" «{title}»" if SHOW_TITLES else ""


# ---------- Ошибки ----------

class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


# ---------- Rate limit ----------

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
        stale = [k for k, v in _rate_hits.items() if not v or now - v[-1] > RATE_WINDOW * 2]
        for k in stale:
            del _rate_hits[k]


# ---------- Аутентификация ----------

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


# ---------- Парсинг payload ----------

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
        if color not in db.TODO_COLORS:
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


# ---------- Сериализация события ----------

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


# ---------- Middleware ----------

def add_cors(request: web.Request, response: web.StreamResponse) -> None:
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
        response = web.json_response(
            {"error": "Сервис временно недоступен, попробуйте позже"}, status=503
        )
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

    add_cors(request, response)
    return response


# ---------- Хелперы ----------

async def _safe(coro, log_msg: str, default):
    try:
        return await coro
    except Exception:
        logging.exception(log_msg)
        return default


# ====================================================================
# ЭНДПОИНТЫ
# ====================================================================

# ---------- state / config / health ----------

async def health_check(_: web.Request) -> web.Response:
    return web.json_response({"status": "ok"})


async def api_config(request: web.Request) -> web.Response:
    authenticate(request)
    body = json.dumps({
        "todo_colors": db.TODO_COLORS,
        "allowed_reactions": ALLOWED_REACTIONS,
        "allowed_remind_before": sorted(ALLOWED_REMIND_BEFORE),
    }, ensure_ascii=False)
    return web.Response(
        text=body,
        content_type="application/json",
        headers={"Cache-Control": "private, max-age=3600"},
    )


async def api_state(request: web.Request) -> web.Response:
    tg_user = authenticate(request)
    user = await db.get_or_create_user(tg_user.id)
    tz = request.headers.get("X-TZ", "").strip()
    if tz and tz != user["tz"] and get_zone(tz):
        await db.set_timezone(tg_user.id, tz)
        user = await db.get_user(tg_user.id) or user

    has_partner = bool(user["partner_id"])
    pk = db.pair_key(tg_user.id, user["partner_id"]) if has_partner else ""

    etag_in = request.headers.get("If-None-Match")

    if has_partner and etag_in:
        rev = await db.get_pair_rev(pk)
        etag = f'"{rev}"'
        if etag_in == etag:
            return web.Response(
                status=304, headers={"ETag": etag, "Cache-Control": "no-store"}
            )
    else:
        rev = None

    start, end = parse_month(request.query.get("month"))
    link = ""
    if not has_partner:
        user = await db.ensure_invite(user)
        link = _invite_link(user["invite_code"])

    tz_obj = get_zone(user["tz"]) or timezone.utc
    local_now = datetime.now(timezone.utc).astimezone(tz_obj)
    today_local = local_now.strftime("%Y-%m-%d")

    async def _stats():
        if not has_partner:
            return None
        return await _safe(
            db.pair_stats(tg_user.id, user["partner_id"]),
            "Не удалось получить статистику", None,
        )

    async def _moods_raw():
        if not has_partner:
            return []
        return await _safe(
            db.get_moods(pk, today_local), "Не удалось получить настроение", [],
        )

    async def _sex_ideas():
        return await _safe(
            db.get_sex_ideas(tg_user.id, user["partner_id"] if has_partner else None),
            "Не удалось получить идеи", [],
        )

    async def _has_new():
        hit = _new_cache.get(tg_user.id)
        if hit and time.monotonic() - hit[0] < NEW_ACTIVITY_TTL:
            return hit[1]
        val = await _safe(
            db.has_new_activity(tg_user.id), "Не удалось получить флаг активности", False,
        )
        _new_cache_put(tg_user.id, val)
        return val

    tasks = [
        db.list_events_range(tg_user.id, start, end),
        _stats(),
        db.get_user_balance(tg_user.id),
        _moods_raw(),
        _sex_ideas(),
        _has_new(),
    ]
    if rev is None:
        tasks.append(db.get_pair_rev(pk) if has_partner else asyncio.sleep(0, 0))

    results = await asyncio.gather(*tasks)
    events, stats, balance, moods_raw, sex_ideas, has_new = results[:6]
    if rev is None:
        rev = results[6]

    etag = f'"{rev}"'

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

    return web.Response(
        text=body,
        content_type="application/json",
        headers={"ETag": etag, "Cache-Control": "no-store"},
    )


def _invite_link(code: str) -> str:
    """Ссылка-приглашение. bot_username выставляет main.py через set_bot_username."""
    from common import _bot_username  # type: ignore[attr-defined]
    if not _bot_username:
        return WEBAPP_URL
    return f"https://t.me/{_bot_username}?start=ref_{code}"


# ---------- события: CRUD ----------

async def api_create_event(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    user = await db.get_or_create_user(tg_user.id)
    data = parse_event_payload(await read_json(request))
    if data["category"] != "personal" and not user["partner_id"]:
        raise ApiError("Сначала свяжитесь с партнёром", 409)
    if await db.count_events_created(tg_user.id) >= db.MAX_EVENTS_PER_USER:
        raise ApiError("Достигнут лимит событий", 409)
    is_private_personal = data["category"] == "personal" and data["visibility"] == "private"
    target_user = tg_user.id if is_private_personal else (user["partner_id"] or tg_user.id)
    event = await db.create_event(
        tg_user.id, target_user, data["title"], data["description"],
        data["date"], data["time"], data["category"], data["items"],
        data["color"], data["remind_before"], data["date_end"], data["visibility"],
    )
    if data["category"] in ("rest", "sex") and not is_private_personal:
        notify(
            target_user,
            f"📅 Новое событие {fmt_range(data['date'], data['date_end'])}"
            f"{_title_part(data['title'])}. Открой календарь, чтобы ответить.",
        )
    return web.json_response(event_to_dict(event, tg_user.id))


async def api_update_event(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    event = await member_event(request, tg_user.id)
    if event["created_by"] != tg_user.id and event["category"] not in ("todo",):
        raise ApiError("Нет доступа на редактирование", 403)
    data = parse_event_payload(await read_json(request))
    reset_status = event["category"] in ("rest", "sex") and event["status"] == "accepted"
    updated = await db.update_event(
        event["id"], data["title"], data["description"], data["date"], data["time"],
        data["category"], reset_status, data["color"], data["remind_before"],
        data["date_end"], data["visibility"], reset_reminders=True,
    )
    return web.json_response(event_to_dict(updated, tg_user.id))


async def api_delete_event(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    event = await member_event(request, tg_user.id)
    if event["created_by"] != tg_user.id and event["category"] not in ("todo",):
        raise ApiError("Нет доступа", 403)
    await db.delete_event(event["id"])
    return web.json_response({"ok": True})


async def api_event_action(request: web.Request) -> web.Response:
    """accept / decline / done / alt_time для события."""
    tg_user = authenticate(request, write=True)
    event = await member_event(request, tg_user.id)
    body = await read_json(request)
    action = str(body.get("action", ""))
    pk = db.pair_key(event["created_by"], event["target_user"])

    if action in ("accept", "decline"):
        if tg_user.id != event["target_user"]:
            raise ApiError("Отвечать может только приглашённый", 403)
        if event["status"] != "pending":
            raise ApiError("Событие уже обработано", 409)
        status = "accepted" if action == "accept" else "declined"
        await db.set_status(event["id"], status)
        await db.bump_pair_rev(pk)
        icon = "✅" if status == "accepted" else "❌"
        notify(
            event["created_by"],
            f"{icon} {tg_user.first_name} ответил(а) на событие "
            f"{fmt_range(event['date'], event.get('date_end', ''))}"
            f"{_title_part(event['title'])}.",
        )
        return web.json_response({"ok": True, "status": status})

    if action == "done":
        if not await db.mark_event_done(event["id"], tg_user.id):
            raise ApiError("Нельзя отметить это событие выполненным", 409)
        await db.bump_pair_rev(pk)
        return web.json_response({"ok": True, "status": "done"})

    if action == "alt_time":
        date = str(body.get("date", "")).strip()
        tm = str(body.get("time", "")).strip()
        if not valid_date(date):
            raise ApiError("Некорректная дата")
        if tm and not TIME_RE.match(tm):
            raise ApiError("Некорректное время")
        await db.set_alt_time(event["id"], date, tm)
        await db.bump_pair_rev(pk)
        return web.json_response({"ok": True})

    raise ApiError("Неизвестное действие")


async def api_decline_comment(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    event = await member_event(request, tg_user.id)
    body = await read_json(request)
    comment = str(body.get("comment", "")).strip()[:500]
    slot = "creator" if tg_user.id == event["created_by"] else "target"
    await db.set_decline_comment_slot(event["id"], slot, comment)
    await db.bump_pair_rev(db.pair_key(event["created_by"], event["target_user"]))
    return web.json_response({"ok": True})


# ---------- чеклист ----------

async def _shop_event(request: web.Request, uid: int) -> dict:
    event = await member_event(request, uid)
    if event["category"] != "shop":
        raise ApiError("Чеклист только для магазина", 400)
    return event


async def api_checklist_add(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    event = await _shop_event(request, tg_user.id)
    body = await read_json(request)
    text = str(body.get("text", "")).strip()[:200]
    if not text:
        raise ApiError("Пустой текст")
    ok = await db.add_item(event["id"], text)
    if not ok:
        raise ApiError("Достигнут лимит пунктов", 409)
    await db.bump_pair_rev(db.pair_key(event["created_by"], event["target_user"]))
    return web.json_response({"ok": True})


async def api_checklist_add_many(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    event = await _shop_event(request, tg_user.id)
    body = await read_json(request)
    raw = body.get("texts", [])
    if not isinstance(raw, list):
        raise ApiError("texts должен быть списком")
    texts = [str(t).strip()[:200] for t in raw if str(t).strip()][: db.MAX_ITEMS_PER_EVENT]
    n = await db.add_items(event["id"], texts)
    if n:
        await db.bump_pair_rev(db.pair_key(event["created_by"], event["target_user"]))
    return web.json_response({"added": n})


async def api_checklist_check(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    event = await _shop_event(request, tg_user.id)
    body = await read_json(request)
    try:
        item_id = int(body.get("item_id", 0))
    except (TypeError, ValueError):
        raise ApiError("Некорректный item_id")
    checked = bool(body.get("checked", False))
    ok = await db.set_item_checked(event["id"], item_id, checked)
    if not ok:
        raise ApiError("Пункт не найден", 404)
    return web.json_response({"ok": True})


async def api_checklist_delete(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    event = await _shop_event(request, tg_user.id)
    body = await read_json(request)
    try:
        item_id = int(body.get("item_id", 0))
    except (TypeError, ValueError):
        raise ApiError("Некорректный item_id")
    ok = await db.delete_item(event["id"], item_id)
    if not ok:
        raise ApiError("Пункт не найден", 404)
    return web.json_response({"ok": True})


async def api_checklist_move(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    event = await _shop_event(request, tg_user.id)
    body = await read_json(request)
    try:
        item_id = int(body.get("item_id", 0))
        new_pos = int(body.get("position", 0))
    except (TypeError, ValueError):
        raise ApiError("Некорректные параметры")
    ok = await db.move_item(event["id"], item_id, new_pos)
    if not ok:
        raise ApiError("Пункт не найден", 404)
    return web.json_response({"ok": True})


# ---------- реакции ----------

async def api_reaction(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    event = await member_event(request, tg_user.id)
    body = await read_json(request)
    emoji = str(body.get("emoji", ""))
    if emoji and emoji not in ALLOWED_REACTIONS:
        raise ApiError("Недопустимая реакция")
    await db.set_reaction(event["id"], emoji, tg_user.id)
    return web.json_response({"ok": True})


# ---------- идеи внутри события (sex) ----------

async def api_idea_response(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    event = await member_event(request, tg_user.id)
    if event["category"] != "sex":
        raise ApiError("Только для категории sex", 400)
    body = await read_json(request)
    try:
        idx = int(body.get("idx", -1))
    except (TypeError, ValueError):
        raise ApiError("Некорректный idx")
    status = str(body.get("status", ""))
    if status not in ("accepted", "declined"):
        raise ApiError("Некорректный статус")
    if idx < 0:
        raise ApiError("Некорректный idx")
    await db.set_idea_response(event["id"], idx, status, tg_user.id)
    return web.json_response({"ok": True})


# ---------- комментарии события ----------

async def api_comments_list(request: web.Request) -> web.Response:
    tg_user = authenticate(request)
    event = await member_event(request, tg_user.id)
    comments = await db.get_event_comments(event["id"])
    return web.json_response({"comments": comments})


async def api_comments_add(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    event = await member_event(request, tg_user.id)
    body = await read_json(request)
    text = str(body.get("text", "")).strip()[:1000]
    photo_id = str(body.get("photo_id", "")).strip()[:500]
    if not text and not photo_id:
        raise ApiError("Пустой комментарий")
    pk = db.pair_key(event["created_by"], event["target_user"])
    comment, rev = await db.add_event_comment(
        event["id"], tg_user.id, text, photo_id, pk
    )
    return web.json_response({"comment": comment, "rev": rev})


async def api_comments_delete(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    event = await member_event(request, tg_user.id)
    cid = _int_param(request, "comment_id")
    pk = db.pair_key(event["created_by"], event["target_user"])
    ok, rev = await db.delete_event_comment(cid, event["id"], tg_user.id, pk)
    if not ok:
        raise ApiError("Комментарий не найден", 404)
    return web.json_response({"ok": True, "rev": rev})


# ---------- настроение ----------

async def api_set_mood(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    user = await db.get_or_create_user(tg_user.id)
    if not user["partner_id"]:
        raise ApiError("Нужен партнёр", 409)
    body = await read_json(request)
    emoji = str(body.get("emoji", ""))
    text = str(body.get("text", ""))
    tz_obj = get_zone(user["tz"]) or timezone.utc
    today = datetime.now(timezone.utc).astimezone(tz_obj).strftime("%Y-%m-%d")
    pk = db.pair_key(tg_user.id, user["partner_id"])
    mood = await db.set_mood(pk, tg_user.id, today, emoji, text)
    return web.json_response({"mood": mood})


# ---------- идеи (sex_ideas, глобальные) ----------

async def api_ideas_add(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    user = await db.get_or_create_user(tg_user.id)
    body = await read_json(request)
    category = str(body.get("category", "")).strip()[:100]
    text = str(body.get("text", "")).strip()[:500]
    if not text:
        raise ApiError("Пустой текст")
    idea_id = await db.add_sex_idea(tg_user.id, category, text)
    return web.json_response({"id": idea_id})


async def api_ideas_hide(request: web.Request) -> web.Response:
    """Скрыть встроенную идею для пары (или кастомную — через /delete)."""
    tg_user = authenticate(request, write=True)
    user = await db.get_or_create_user(tg_user.id)
    body = await read_json(request)
    idea_key = str(body.get("idea_key", "")).strip()
    if not idea_key:
        raise ApiError("Пустой idea_key")
    await db.hide_json_idea_for_pair(tg_user.id, user["partner_id"], idea_key)
    await db.bump_pair_rev(
        db.pair_key(tg_user.id, user["partner_id"])
        if user["partner_id"] else ""
    )
    return web.json_response({"ok": True})


async def api_ideas_delete(request: web.Request) -> web.Response:
    """Удалить кастомную идею (source='sex') и убрать в архив."""
    tg_user = authenticate(request, write=True)
    idea_id = _int_param(request, "idea_id")
    ok = await db.delete_sex_idea(idea_id, archived_by=tg_user.id)
    if not ok:
        raise ApiError("Идея не найдена", 404)
    return web.json_response({"ok": True})


# ---------- магазин (витрина) ----------

async def api_shop_items(request: web.Request) -> web.Response:
    authenticate(request)
    items = db.get_shop_items_json()
    return web.json_response({"items": items})


# ---------- челленджи: список из JSON ----------

async def api_challenges_catalog(request: web.Request) -> web.Response:
    authenticate(request)
    data = await db.get_challenges_json()
    return web.json_response({"categories": data})


# ---------- челленджи: активные между парой ----------

async def _challenge_pair(request: web.Request, tg_user) -> tuple[dict, int, str]:
    """Возвращает (user, partner_id, pair_key). Партнёр обязателен."""
    user = await db.get_or_create_user(tg_user.id)
    if not user["partner_id"]:
        raise ApiError("Нужен партнёр", 409)
    return user, user["partner_id"], db.pair_key(tg_user.id, user["partner_id"])


async def api_challenges_list(request: web.Request) -> web.Response:
    tg_user = authenticate(request)
    await _challenge_pair(request, tg_user)
    challenges = await db.get_all_user_challenges(tg_user.id)
    return web.json_response({"challenges": challenges})


async def api_challenges_create(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    user, partner_id, pk = await _challenge_pair(request, tg_user)
    body = await read_json(request)
    category = str(body.get("category", "")).strip()[:50]
    text = str(body.get("text", "")).strip()[:500]
    reward = int(body.get("reward", 10))
    deadline = int(body.get("deadline", 0) or 0)
    target_id = int(body.get("target_id", partner_id))
    if target_id not in (tg_user.id, partner_id):
        raise ApiError("Некорректный target_id")
    if target_id == tg_user.id:
        raise ApiError("Нельзя назначить челлендж самому себе")
    if not text:
        raise ApiError("Пустой текст")
    if not 1 <= reward <= 100:
        raise ApiError("reward должен быть 1..100")
    if await db.count_active_challenges_today(tg_user.id) >= 20:
        raise ApiError("Слишком много активных челленджей сегодня", 429)
    challenge = await db.create_user_challenge(
        tg_user.id, target_id, category, text, reward, deadline
    )
    notify(
        target_id,
        f"⚔️ Новый челлендж: «{text}»\nНаграда: {reward} очков.",
        challenge_deeplink_keyboard(challenge["id"]),
    )
    return web.json_response({"challenge": challenge})


async def api_challenge_get(request: web.Request) -> web.Response:
    tg_user = authenticate(request)
    cid = _int_param(request, "id")
    ch = await db.get_user_challenge(cid)
    if ch is None:
        raise ApiError("Челлендж не найден", 404)
    if tg_user.id not in (ch["creator_id"], ch["target_id"]):
        raise ApiError("Нет доступа", 403)
    return web.json_response({"challenge": ch})


async def api_challenge_submit(request: web.Request) -> web.Response:
    """Принять челлендж (target) — статус submitted с фото."""
    tg_user = authenticate(request, write=True)
    cid = _int_param(request, "id")
    ch = await db.get_user_challenge(cid)
    if ch is None:
        raise ApiError("Челлендж не найден", 404)
    if tg_user.id != ch["target_id"]:
        raise ApiError("Только исполнитель может сдать челлендж", 403)
    body = await read_json(request)
    photo_id = str(body.get("photo_id", "")).strip()[:500]
    if not photo_id:
        raise ApiError("Нужно фото")
    ok = await db.transition_challenge(cid, ("pending",), "submitted", photo_id)
    if not ok:
        raise ApiError("Челлендж уже не в статусе pending", 409)
    notify(
        ch["creator_id"],
        f"📸 Партнёр сдал челлендж «{ch['text']}». Проверь и подтверди.",
        challenge_deeplink_keyboard(cid),
    )
    return web.json_response({"ok": True})


async def api_challenge_approve(request: web.Request) -> web.Response:
    """Создатель подтверждает — начисляем баллы target."""
    tg_user = authenticate(request, write=True)
    cid = _int_param(request, "id")
    ch = await db.get_user_challenge(cid)
    if ch is None:
        raise ApiError("Челлендж не найден", 404)
    if tg_user.id != ch["creator_id"]:
        raise ApiError("Только создатель может подтвердить", 403)
    ok = await db.transition_challenge(cid, ("submitted",), "accepted")
    if not ok:
        raise ApiError("Челлендж не в статусе submitted", 409)
    await db.add_balance(ch["target_id"], ch["reward"])
    notify(
        ch["target_id"],
        f"✅ Челлендж «{ch['text']}» принят! +{ch['reward']} очков.",
        challenge_deeplink_keyboard(cid),
    )
    return web.json_response({"ok": True})


async def api_challenge_reject(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    cid = _int_param(request, "id")
    ch = await db.get_user_challenge(cid)
    if ch is None:
        raise ApiError("Челлендж не найден", 404)
    if tg_user.id != ch["creator_id"]:
        raise ApiError("Только создатель может отклонить", 403)
    ok = await db.transition_challenge(cid, ("submitted",), "rejected")
    if not ok:
        raise ApiError("Челлендж не в статусе submitted", 409)
    notify(
        ch["target_id"],
        f"❌ Челлендж «{ch['text']}» отклонён.",
        challenge_deeplink_keyboard(cid),
    )
    return web.json_response({"ok": True})


async def api_challenge_delete(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    cid = _int_param(request, "id")
    ok = await db.delete_user_challenge(cid, tg_user.id)
    if not ok:
        raise ApiError("Нельзя удалить (не создатель или не pending)", 409)
    return web.json_response({"ok": True})


async def api_challenge_messages_list(request: web.Request) -> web.Response:
    tg_user = authenticate(request)
    cid = _int_param(request, "id")
    ch = await db.get_user_challenge(cid)
    if ch is None:
        raise ApiError("Челлендж не найден", 404)
    if tg_user.id not in (ch["creator_id"], ch["target_id"]):
        raise ApiError("Нет доступа", 403)
    after = request.query.get("after", "0")
    try:
        after_id = int(after)
    except ValueError:
        after_id = 0
    messages = await db.get_challenge_messages(cid, after=after_id)
    return web.json_response({"messages": messages})


async def api_challenge_messages_add(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    cid = _int_param(request, "id")
    ch = await db.get_user_challenge(cid)
    if ch is None:
        raise ApiError("Челлендж не найден", 404)
    if tg_user.id not in (ch["creator_id"], ch["target_id"]):
        raise ApiError("Нет доступа", 403)
    body = await read_json(request)
    text = str(body.get("text", "")).strip()[:1000]
    photo_id = str(body.get("photo_id", "")).strip()[:500]
    if not text and not photo_id:
        raise ApiError("Пустое сообщение")
    pk = db.pair_key(ch["creator_id"], ch["target_id"])
    msg = await db.add_challenge_message(cid, tg_user.id, text, photo_id, pk)
    return web.json_response({"message": msg})


async def api_challenge_messages_delete(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    cid = _int_param(request, "id")
    ch = await db.get_user_challenge(cid)
    if ch is None:
        raise ApiError("Челлендж не найден", 404)
    if tg_user.id not in (ch["creator_id"], ch["target_id"]):
        raise ApiError("Нет доступа", 403)
    mid = _int_param(request, "message_id")
    pk = db.pair_key(ch["creator_id"], ch["target_id"])
    ok = await db.delete_challenge_message(mid, cid, tg_user.id, pk)
    if not ok:
        raise ApiError("Сообщение не найдено", 404)
    return web.json_response({"ok": True})


# ---------- магазин: покупка ----------

async def api_shop_buy(request: web.Request) -> web.Response:
    tg_user = authenticate(request, write=True)
    body = await read_json(request)
    title = str(body.get("title", "")).strip()[:200]
    cost = int(body.get("cost", 0))
    if not title:
        raise ApiError("Пустое название")
    if cost <= 0 or cost > 100000:
        raise ApiError("Некорректная цена")
    if not await db.spend_balance(tg_user.id, cost):
        raise ApiError("Недостаточно очков", 409)
    notify(
        tg_user.id,
        f"🎁 Покупка: «{title}» за {cost} очков. Не забудь забрать!",
    )
    return web.json_response({"ok": True, "balance": await db.get_user_balance(tg_user.id)})


# ---------- архив ----------

async def api_archived_todos(request: web.Request) -> web.Response:
    tg_user = authenticate(request)
    items = await db.list_archived_todos(tg_user.id, limit=500)
    return web.json_response({"items": [event_to_dict(e, tg_user.id) for e in items]})


async def api_archived_ideas(request: web.Request) -> web.Response:
    authenticate(request)
    items = await db.get_archived_ideas(limit=2000)
    return web.json_response({"items": items})


# ---------- dump (диагностика) ----------

async def api_dump(request: web.Request) -> web.Response:
    """Служебный дамп. Отдаём только если явно разрешено ENV."""
    if os.getenv("ALLOW_DUMP", "0") != "1":
        raise ApiError("Недоступно", 404)
    authenticate(request)
    data = await db.dump_all_tables()
    return web.json_response(data)


# ====================================================================
# РЕГИСТРАЦИЯ
# ====================================================================

def register_api(app: web.Application) -> None:
    """Регистрирует все API-роуты. Вызывается из main.py."""
    # health — до catch-all статики
    app.router.add_get("/health", health_check)

    # state / config
    app.router.add_get("/api/config", api_config)
    app.router.add_get("/api/state", api_state)

    # события
    app.router.add_post("/api/events", api_create_event)
    app.router.add_put("/api/events/{id}", api_update_event)
    app.router.add_delete("/api/events/{id}", api_delete_event)
    app.router.add_post("/api/events/{id}/action", api_event_action)
    app.router.add_post("/api/events/{id}/decline_comment", api_decline_comment)

    # чеклист (shop)
    app.router.add_post("/api/events/{id}/checklist", api_checklist_add)
    app.router.add_post("/api/events/{id}/checklist/bulk", api_checklist_add_many)
    app.router.add_post("/api/events/{id}/checklist/check", api_checklist_check)
    app.router.add_post("/api/events/{id}/checklist/delete", api_checklist_delete)
    app.router.add_post("/api/events/{id}/checklist/move", api_checklist_move)

    # реакции и идеи события
    app.router.add_post("/api/events/{id}/reaction", api_reaction)
    app.router.add_post("/api/events/{id}/idea", api_idea_response)

    # комментарии события
    app.router.add_get("/api/events/{id}/comments", api_comments_list)
    app.router.add_post("/api/events/{id}/comments", api_comments_add)
    app.router.add_delete(
        "/api/events/{id}/comments/{comment_id}", api_comments_delete
    )

    # настроение
    app.router.add_post("/api/mood", api_set_mood)

    # идеи (глобальные)
    app.router.add_post("/api/ideas", api_ideas_add)
    app.router.add_post("/api/ideas/hide", api_ideas_hide)
    app.router.add_delete("/api/ideas/{idea_id}", api_ideas_delete)

    # магазин (витрина + покупка)
    app.router.add_get("/api/shop/items", api_shop_items)
    app.router.add_post("/api/shop/buy", api_shop_buy)

    # челленджи: каталог
    app.router.add_get("/api/challenges/catalog", api_challenges_catalog)

    # челленджи: активные / CRUD
    app.router.add_get("/api/challenges", api_challenges_list)
    app.router.add_post("/api/challenges", api_challenges_create)
    app.router.add_get("/api/challenges/{id}", api_challenge_get)
    app.router.add_delete("/api/challenges/{id}", api_challenge_delete)
    app.router.add_post("/api/challenges/{id}/submit", api_challenge_submit)
    app.router.add_post("/api/challenges/{id}/approve", api_challenge_approve)
    app.router.add_post("/api/challenges/{id}/reject", api_challenge_reject)

    # челленджи: сообщения
    app.router.add_get(
        "/api/challenges/{id}/messages", api_challenge_messages_list
    )
    app.router.add_post(
        "/api/challenges/{id}/messages", api_challenge_messages_add
    )
    app.router.add_delete(
        "/api/challenges/{id}/messages/{message_id}",
        api_challenge_messages_delete,
    )

    # архив
    app.router.add_get("/api/archived/todos", api_archived_todos)
    app.router.add_get("/api/archived/ideas", api_archived_ideas)

    # служебное
    app.router.add_get("/api/dump", api_dump)