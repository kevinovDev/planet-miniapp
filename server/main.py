import os, json, hmac, hashlib, secrets, sqlite3, urllib.parse, time, asyncio, logging
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Optional

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:  # локальный запуск без PostgreSQL
    psycopg = None
    dict_row = None

# --- пути: server/main.py -> корень проекта, где лежат web/ и admin/ ---
BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)
WEB_DIR = os.path.join(ROOT, "web")
ADMIN_DIR = os.path.join(ROOT, "admin")

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
BOT_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

USE_SQLITE = not DATABASE_URL
SQLITE_PATH = os.getenv("SQLITE_PATH", os.path.join(ROOT, "planet.db"))

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("planet")

app = FastAPI(title="PLANET API")
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
app.mount("/admin-assets", StaticFiles(directory=ADMIN_DIR), name="admin-assets")


# --- база данных: PostgreSQL (Supabase/Neon) или SQLite для локального запуска ---
@contextmanager
def db():
    if USE_SQLITE:
        conn = sqlite3.connect(SQLITE_PATH, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    else:
        if psycopg is None:
            raise RuntimeError("psycopg не установлен: pip install psycopg[binary]")
        conn = psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def q(sql: str) -> str:
    """SQLite понимает ?, PostgreSQL — %s."""
    return sql.replace("%s", "?") if USE_SQLITE else sql


def as_dict(row):
    if row is None:
        return None
    if isinstance(row, dict):
        return dict(row)
    return {k: row[k] for k in row.keys()}


def seed_payment_requisites(c):
    seeds = [
        ("USDT BNB - BEP20", "USDT", "BEP20", "0x09830D85cc033a5D1D8EC9EC1278D519E984972f"),
        ("USDT TRON - TRC20", "USDT", "TRC20", "TQ3CpAB8Zuyev7S9zAhXjq6MjencKtkBH6"),
        ("USDT Ethereum - ERC20", "USDT", "ERC20", "0x064f0e7a7A3cE6B053a839289D734a28ff3f1621"),
        ("The Open Network - TON", "TON", "TON", "UQCNz6TrUmtz4askIFdzbwwIkudVl7aDq9LpmNr7VQFdG8a1"),
        ("Solana - SOL", "SOL", "SOL", "DuA9VbVCr1aQnE47cRzYho1AiB3XWnoHTaZzXB6DiFPg"),
        ("TON (GRAM) The Open Network - TON (Gram)", "TON", "TON", "UQCNz6TrUmtz4askIFdzbwwIkudVl7aDq9LpmNr7VQFdG8a1"),
    ]
    created = datetime.now(timezone.utc).astimezone().strftime("%d.%m.%Y %H:%M")
    for idx, (label, asset, network, address) in enumerate(seeds):
        rid = "REQ-" + hashlib.sha256((label + address).encode()).hexdigest()[:8].upper()
        c.execute(q("INSERT INTO payment_requisites VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(id) DO NOTHING"),
                  (rid, label, asset, network, address, 1, created))


def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS requests(
            id TEXT PRIMARY KEY, telegram_id BIGINT NOT NULL, username TEXT,
            direction TEXT, asset TEXT, amount DOUBLE PRECISION, network TEXT,
            details TEXT, comment TEXT, status TEXT, created_at TEXT)""")
        c.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value DOUBLE PRECISION NOT NULL)")
        c.execute("""CREATE TABLE IF NOT EXISTS messages(
            id TEXT PRIMARY KEY, request_id TEXT, telegram_id BIGINT NOT NULL,
            direction TEXT, text TEXT, created_at TEXT, tg_message_id INTEGER)""")
        c.execute("""CREATE TABLE IF NOT EXISTS pending_replies(
            telegram_id BIGINT PRIMARY KEY, request_id TEXT, tg_message_id INTEGER, created_at TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS payment_requisites(
            id TEXT PRIMARY KEY, label TEXT, asset TEXT, network TEXT, address TEXT, enabled INTEGER DEFAULT 1, created_at TEXT)""")
        for col in ("payment_address TEXT", "payment_asset TEXT", "payment_network TEXT", "payment_label TEXT", "requisite_id TEXT"):
            try:
                c.execute("ALTER TABLE requests ADD COLUMN " + col)
            except Exception:
                pass
        seed_payment_requisites(c)
        for k, v in {"usdt": 0, "btc": 0, "ton": 0, "eth": 0, "fee": 0}.items():
            c.execute(q("INSERT INTO settings(key,value) VALUES(%s,%s) ON CONFLICT(key) DO NOTHING"), (k, v))


class NewRequest(BaseModel):
    direction: str = Field(max_length=30)
    asset: str = Field(max_length=10)
    amount: float = Field(gt=0, le=1e12)
    network: str = Field(default="", max_length=20)
    details: str = Field(min_length=3, max_length=250)
    comment: str = Field(default="", max_length=500)


class StatusUpdate(BaseModel):
    status: str


class AcceptRequest(BaseModel):
    requisite_id: str


class Rates(BaseModel):
    usdt: float = Field(ge=0); btc: float = Field(ge=0); ton: float = Field(ge=0); eth: float = Field(ge=0)
    fee: float = Field(ge=0, le=100)


class AdminMessage(BaseModel):
    telegram_id: int
    text: str = Field(min_length=1, max_length=4000)
    request_id: Optional[str] = None


def verify_init_data(raw: str):
    if not BOT_TOKEN or not raw:
        raise HTTPException(401, "Открой Mini App через Telegram-бота")
    try:
        vals = dict(urllib.parse.parse_qsl(raw, keep_blank_values=True))
        received = vals.pop("hash")
        auth_date = int(vals.get("auth_date", "0"))
        if abs(time.time() - auth_date) > 86400:
            raise ValueError("expired")
        data_check = "\n".join(f"{k}={v}" for k, v in sorted(vals.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, received):
            raise ValueError("bad hash")
        return json.loads(vals["user"])
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(401, "Не удалось проверить Telegram-пользователя")


def admin_auth(token):
    if not ADMIN_PASSWORD or not token or not secrets.compare_digest(token, ADMIN_PASSWORD):
        raise HTTPException(401, "Неверный пароль администратора")


async def notify_admin(text):
    ids = [x.strip() for x in os.getenv("ADMIN_TELEGRAM_IDS", "").split(",") if x.strip()]
    if not BOT_TOKEN or not ids:
        return
    async with httpx.AsyncClient(timeout=10) as client:
        for uid in ids:
            try:
                await client.post(BOT_API + "/sendMessage", json={"chat_id": uid, "text": text})
            except Exception:
                pass


async def telegram_call(method, payload):
    if not BOT_TOKEN:
        return None
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(f"{BOT_API}/{method}", json=payload)
            return r.json()
    except Exception as e:
        log.warning("Telegram %s: %s", method, e)
        return None


async def configure_telegram():
    base = (os.getenv("RENDER_EXTERNAL_URL") or WEBAPP_URL).rstrip("/")
    if not (BOT_TOKEN and WEBHOOK_SECRET and base):
        log.info("Telegram webhook не настроен (нет BOT_TOKEN / WEBHOOK_SECRET / публичного URL)")
        return
    res = await telegram_call("setWebhook", {
        "url": f"{base}/telegram/webhook/{WEBHOOK_SECRET}",
        "allowed_updates": ["message", "callback_query"],
    })
    log.info("setWebhook: %s", res)
    if WEBAPP_URL:
        await telegram_call("setChatMenuButton", {
            "menu_button": {"type": "web_app", "text": "PLANET", "web_app": {"url": WEBAPP_URL}}
        })
    await telegram_call("setMyCommands", {"commands": [
        {"command": "start", "description": "Открыть PLANET"},
        {"command": "help", "description": "Как это работает"},
        {"command": "support", "description": "Поддержка"},
    ]})


@app.on_event("startup")
async def on_startup():
    for attempt in range(1, 6):
        try:
            init_db()
            log.info("База готова: %s", "SQLite" if USE_SQLITE else "PostgreSQL")
            break
        except Exception as e:
            log.warning("База недоступна (попытка %s/5): %s", attempt, e)
            await asyncio.sleep(3)
    await configure_telegram()


@app.get("/health")
def health():
    try:
        with db() as c:
            c.execute("SELECT 1")
        return {"ok": True, "db": "sqlite" if USE_SQLITE else "postgres"}
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=503)


async def handle_callback(cb):
    data = cb.get("data") or ""
    cb_id = cb.get("id")
    msg = cb.get("message") or {}
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    tg_message_id = msg.get("message_id")
    # кнопка «Я подписался»: повторная проверка подписки (доступна без подписки)
    if data == SUBSCRIBE_CALLBACK or data.startswith("checksub"):
        ok = await is_subscribed(chat_id)
        await telegram_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Подписка подтверждена!" if ok else "Подписка не найдена"})
        if ok:
            await telegram_call("sendMessage", {"chat_id": chat_id, "text": "✅ Спасибо! Подписка подтверждена. Можно пользоваться ботом — нажми /start."})
        else:
            await send_subscribe_prompt(chat_id)
        return
    # обязательная подписка перед использованием бота
    if chat_id is not None and not await is_subscribed(chat_id):
        await telegram_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Сначала подпишись на канал"})
        await send_subscribe_prompt(chat_id)
        return
    if data.startswith("reply"):
        rid = data.split(":", 1)[1] if ":" in data else ""
        await telegram_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Напиши ответ"})
        if not rid and tg_message_id is not None and chat_id is not None:
            with db() as c:
                row = c.execute(q("SELECT request_id FROM messages WHERE tg_message_id=%s AND telegram_id=%s"), (tg_message_id, chat_id)).fetchone()
                if row and row["request_id"]:
                    rid = row["request_id"]
        created = datetime.now(timezone.utc).astimezone().strftime("%d.%m.%Y %H:%M")
        sent = await telegram_call("sendMessage", {
            "chat_id": chat_id,
            "text": "✏️ Напиши свой ответ сообщением ниже.",
            "reply_markup": {"force_reply": True, "input_field_placeholder": "Ваш ответ"},
        })
        bot_tg_msg_id = (sent.get("result") or {}).get("message_id") if isinstance(sent, dict) else None
        with db() as c:
            c.execute(q("INSERT INTO pending_replies VALUES(%s,%s,%s,%s) "
                        "ON CONFLICT(telegram_id) DO UPDATE SET request_id=EXCLUDED.request_id, "
                        "tg_message_id=EXCLUDED.tg_message_id, created_at=EXCLUDED.created_at"),
                      (chat_id, rid or None, bot_tg_msg_id, created))
    elif data.startswith("paid"):
        rid = data.split(":", 1)[1] if ":" in data else ""
        req = None
        if rid:
            with db() as c:
                row = c.execute(q("SELECT * FROM requests WHERE id=%s"), (rid,)).fetchone()
                if row:
                    req = as_dict(row)
        # защита: отмечать оплату может только владелец заявки
        if req and chat_id == req["telegram_id"]:
            with db() as c:
                c.execute(q("UPDATE requests SET status=%s WHERE id=%s"), ("Клиент оплатил", rid))
            await telegram_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Спасибо! Оповестили администратора."})
            await telegram_call("sendMessage", {"chat_id": chat_id, "text": f"✅ Заявка {rid}: отмечено «я оплатил». Оператор проверит поступление."})
            await notify_admin(f"💳 PLANET — клиент оплатил\n№ {rid}\nПользователь: ID {chat_id}")
        else:
            await telegram_call("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Не удалось обновить заявку."})
    else:
        await telegram_call("answerCallbackQuery", {"callback_query_id": cb_id})


CHANNEL_URL = os.getenv("CHANNEL_URL", "https://t.me/Planeetnew")
CHANNEL_ID = os.getenv("CHANNEL_ID", "@Planeetnew")
SUBSCRIBE_CALLBACK = "checksub"


async def is_subscribed(telegram_id) -> bool:
    if not BOT_TOKEN or telegram_id is None:
        return True
    res = await telegram_call("getChatMember", {"chat_id": CHANNEL_ID, "user_id": telegram_id})
    if not isinstance(res, dict) or not res.get("ok"):
        return False  # не удалось проверить (например, бот не админ канала) — требуем подписку
    status = (res.get("result") or {}).get("status")
    return status in ("member", "administrator", "creator", "restricted")


async def send_subscribe_prompt(chat_id):
    await telegram_call("sendMessage", {
        "chat_id": chat_id,
        "text": "🔐 Для использования бота обязательна подписка на наш канал:\n"
                + CHANNEL_URL + "\n\nПосле подписки нажми «✅ Я подписался».",
        "reply_markup": {"inline_keyboard": [
            [{"text": "📢 Подписаться", "url": CHANNEL_URL}],
            [{"text": "✅ Я подписался", "callback_data": SUBSCRIBE_CALLBACK}],
        ]},
    })

SUPPORT_URL = os.getenv("SUPPORT_URL", "https://t.me/scscref")
SUPPORT_KEYBOARD = {"inline_keyboard": [[{"text": "🆘 Поддержка", "url": SUPPORT_URL}]]}

@app.post("/telegram/webhook/{secret}")
async def telegram_webhook(secret: str, request: Request):
    if not WEBHOOK_SECRET or not secrets.compare_digest(secret, WEBHOOK_SECRET):
        raise HTTPException(403, "Forbidden")
    update = await request.json()

    callback_query = update.get("callback_query")
    if callback_query:
        await handle_callback(callback_query)
        return {"ok": True}

    message = update.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    text_in = (message.get("text") or "").strip()
    if not chat_id:
        return {"ok": True}

    subscribed = await is_subscribed(chat_id)

    # /start: сначала стартовое сообщение, затем обязательная подписка
    if text_in.startswith("/start"):
        if not WEBAPP_URL:
            await telegram_call("sendMessage", {
                "chat_id": chat_id,
                "text": "PLANET временно настраивается. Попробуй позже.",
            })
        else:
            welcome = ("Добро пожаловаться в PLANET! 🌏\n\n"
                       "• лучший обменик криптовалюты\n"
                       "• мгновенная выплата вашей заявки\n"
                       "• отзывчивая поддержка")
            base = (os.getenv("RENDER_EXTERNAL_URL") or WEBAPP_URL).rstrip("/")
            res = await telegram_call("sendPhoto", {
                "chat_id": chat_id,
                "photo": base + "/static/start.png",
                "caption": welcome,
                "reply_markup": {"remove_keyboard": True},
            })
            if not (isinstance(res, dict) and res.get("ok")):
                await telegram_call("sendMessage", {
                    "chat_id": chat_id,
                    "text": welcome,
                    "reply_markup": {"remove_keyboard": True},
                })
        # обязательная подписка перед использованием бота
        if not subscribed:
            await send_subscribe_prompt(chat_id)
        return {"ok": True}

    # обязательная подписка перед использованием бота
    if not subscribed:
        await send_subscribe_prompt(chat_id)
        return {"ok": True}

    pending = None
    with db() as c:
        pending = c.execute(q("SELECT request_id, tg_message_id FROM pending_replies WHERE telegram_id=%s"), (chat_id,)).fetchone()

    if text_in.startswith("/"):
        with db() as c:
            c.execute(q("DELETE FROM pending_replies WHERE telegram_id=%s"), (chat_id,))
    else:
        reply_to = message.get("reply_to_message") or {}
        reply_to_id = reply_to.get("message_id")
        is_reply = bool(pending) or (reply_to_id is not None)
        if is_reply and text_in:
            rid = None
            if pending and pending["request_id"]:
                rid = pending["request_id"]
            elif reply_to_id is not None:
                with db() as c:
                    row = c.execute(q("SELECT request_id FROM messages WHERE tg_message_id=%s AND telegram_id=%s"), (reply_to_id, chat_id)).fetchone()
                    if row and row["request_id"]:
                        rid = row["request_id"]
            elif pending and pending["tg_message_id"] is not None and reply_to_id == pending["tg_message_id"]:
                rid = pending["request_id"]
            mid = "M-" + secrets.token_hex(4).upper()
            created = datetime.now(timezone.utc).astimezone().strftime("%d.%m.%Y %H:%M")
            with db() as c:
                c.execute(q("INSERT INTO messages VALUES(%s,%s,%s,%s,%s,%s,%s)"),
                          (mid, rid, chat_id, "client_to_admin", text_in, created, None))
                c.execute(q("DELETE FROM pending_replies WHERE telegram_id=%s"), (chat_id,))
            await telegram_call("sendMessage", {"chat_id": chat_id, "text": "✅ Ответ отправлен администратору."})
            return {"ok": True}

    if text_in.startswith("/help"):
        await telegram_call("sendMessage", {
            "chat_id": chat_id,
            "text": "PLANET — обмен криптовалюты.\n\n"
                    "1. Открой приложение кнопкой «PLANET» слева от поля ввода\n"
                    "2. Выбери направление и сумму\n"
                    "3. Укажи реквизиты и создай заявку\n"
                    "4. Оператор подтвердит курс и выполнит обмен\n\n"
                    "PLANET никогда не просит seed-фразу или приватные ключи.",
            "reply_markup": SUPPORT_KEYBOARD,
        })
    elif text_in.startswith("/support"):
        await telegram_call("sendMessage", {
            "chat_id": chat_id,
            "text": "Нужна помощь? Нажми «Поддержка» — откроется чат с оператором.",
            "reply_markup": SUPPORT_KEYBOARD,
        })
    else:
        await telegram_call("sendMessage", {
            "chat_id": chat_id,
            "text": "Чтобы открыть обменник, нажми кнопку «PLANET» слева от поля ввода или отправь /start.",
            "reply_markup": SUPPORT_KEYBOARD,
        })
    return {"ok": True}

@app.get("/")
def home():
    return FileResponse(os.path.join(WEB_DIR, "index.html"))


@app.get("/admin")
def admin():
    return FileResponse(os.path.join(ADMIN_DIR, "index.html"))


@app.get("/api/rates")
def public_rates():
    with db() as c:
        rows = c.execute("SELECT key,value FROM settings").fetchall()
    return {r["key"]: r["value"] for r in rows}


@app.get("/api/subscription")
async def subscription_status(x_telegram_init_data: str = Header(default="")):
    user = verify_init_data(x_telegram_init_data)
    return {"subscribed": await is_subscribed(int(user["id"])), "channel_url": CHANNEL_URL, "channel_id": CHANNEL_ID}

@app.post("/api/requests")
async def create_request(data: NewRequest, x_telegram_init_data: str = Header(default="")):
    user = verify_init_data(x_telegram_init_data)
    if not await is_subscribed(int(user["id"])):
        raise HTTPException(403, "Подпишись на канал и нажми «Проверить подписку»")
    if data.asset not in {"USDT", "BTC", "TON", "ETH"}:
        raise HTTPException(400, "Неизвестный актив")
    if data.direction not in {"Крипта → RUB"}:
        raise HTTPException(400, "Неизвестное направление")
    rid = "PL-" + secrets.token_hex(4).upper()
    created = datetime.now(timezone.utc).astimezone().strftime("%d.%m.%Y %H:%M")
    with db() as c:
        c.execute(
            q("INSERT INTO requests VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"),
            (rid, int(user["id"]), user.get("username"), data.direction, data.asset,
             data.amount, data.network, data.details, data.comment, "На проверке", created),
        )
    await notify_admin(
        f"🌍 PLANET — новая заявка\n№ {rid}\n{data.direction}\n"
        f"Сумма: {data.amount:g} {data.asset}\nСеть: {data.network or '—'}\n"
        f"Пользователь: @{user.get('username') or 'без username'} (ID {user['id']})\n"
        f"Реквизиты: {data.details}\nКомментарий: {data.comment or '—'}"
    )
    return {"id": rid, "status": "На проверке"}


@app.get("/api/requests")
async def my_requests(x_telegram_init_data: str = Header(default="")):
    user = verify_init_data(x_telegram_init_data)
    if not await is_subscribed(int(user["id"])):
        raise HTTPException(403, "Подпишись на канал и нажми «Проверить подписку»")
    with db() as c:
        rows = c.execute(
            q("SELECT id,direction,asset,amount,network,status,created_at FROM requests "
              "WHERE telegram_id=%s ORDER BY created_at DESC"),
            (int(user["id"]),),
        ).fetchall()
    return [as_dict(r) for r in rows]


@app.get("/api/admin/stats")
def stats(x_admin_token: str = Header(default="")):
    admin_auth(x_admin_token)
    with db() as c:
        total = c.execute("SELECT COUNT(*) AS n FROM requests").fetchone()["n"]
        pending = c.execute(q("SELECT COUNT(*) AS n FROM requests WHERE status=%s"), ("На проверке",)).fetchone()["n"]
        done = c.execute(q("SELECT COUNT(*) AS n FROM requests WHERE status=%s"), ("Выполнена",)).fetchone()["n"]
    return {"total": total, "pending": pending, "done": done}


@app.get("/api/admin/requests")
def admin_requests(status: Optional[str] = "", x_admin_token: str = Header(default="")):
    admin_auth(x_admin_token)
    with db() as c:
        if status:
            rows = c.execute(q("SELECT * FROM requests WHERE status=%s ORDER BY created_at DESC"), (status,)).fetchall()
        else:
            rows = c.execute("SELECT * FROM requests ORDER BY created_at DESC").fetchall()
    return [as_dict(r) for r in rows]


@app.patch("/api/admin/requests/{rid}")
async def update_request(rid: str, data: StatusUpdate, x_admin_token: str = Header(default="")):
    admin_auth(x_admin_token)
    if data.status not in {"Принята", "Отклонена", "Выполнена", "Ожидает оплаты", "Клиент оплатил"}:
        raise HTTPException(400, "Недопустимый статус")
    with db() as c:
        row = c.execute(q("SELECT * FROM requests WHERE id=%s"), (rid,)).fetchone()
        if not row:
            raise HTTPException(404, "Заявка не найдена")
        c.execute(q("UPDATE requests SET status=%s WHERE id=%s"), (data.status, rid))
    row = as_dict(row)
    if BOT_TOKEN:
        msg = f"🌍 PLANET\nСтатус твоей заявки {rid}: {data.status}"
        async with httpx.AsyncClient(timeout=10) as client:
            try:
                await client.post(BOT_API + "/sendMessage", json={"chat_id": row["telegram_id"], "text": msg})
            except Exception:
                pass
    return {"ok": True}


@app.post("/api/admin/messages")
async def admin_send_message(data: AdminMessage, x_admin_token: str = Header(default="")):
    admin_auth(x_admin_token)
    mid = "M-" + secrets.token_hex(4).upper()
    created = datetime.now(timezone.utc).astimezone().strftime("%d.%m.%Y %H:%M")
    text = data.text.strip()
    rid = data.request_id or None
    tg_message_id = None
    if BOT_TOKEN:
        label = f"🌍 PLANET" + (f" · заявка {rid}" if rid else "")
        callback = "reply:" + (rid or "")
        res = await telegram_call("sendMessage", {
            "chat_id": data.telegram_id,
            "text": label + "\n\n" + text + "\n\nНажми «Ответить» и напиши ответ — он придёт администратору.",
            "reply_markup": {"inline_keyboard": [[{"text": "✏️ Ответить", "callback_data": callback}]]},
        })
        if isinstance(res, dict) and res.get("ok"):
            tg_message_id = (res.get("result") or {}).get("message_id")
    with db() as c:
        c.execute(
            q("INSERT INTO messages VALUES(%s,%s,%s,%s,%s,%s,%s)"),
            (mid, rid, data.telegram_id, "admin_to_client", text, created, tg_message_id),
        )
    return {"ok": True, "id": mid, "tg_message_id": tg_message_id}


@app.get("/api/admin/messages")
def admin_list_messages(telegram_id: int = 0, request_id: str = "", x_admin_token: str = Header(default="")):
    admin_auth(x_admin_token)
    with db() as c:
        sql = "SELECT * FROM messages"
        cond, args = [], []
        if telegram_id:
            cond.append("telegram_id=%s"); args.append(telegram_id)
        if request_id:
            cond.append("(request_id=%s OR request_id IS NULL)"); args.append(request_id)
        if cond:
            sql += " WHERE " + " AND ".join(cond)
        sql += " ORDER BY created_at"
        rows = c.execute(q(sql), tuple(args)).fetchall()
    return [as_dict(r) for r in rows]


@app.get("/api/admin/requisites")
def list_requisites(x_admin_token: str = Header(default="")):
    admin_auth(x_admin_token)
    with db() as c:
        rows = c.execute("SELECT * FROM payment_requisites ORDER BY created_at").fetchall()
    return [as_dict(r) for r in rows]


@app.post("/api/admin/requests/{rid}/accept")
async def accept_request(rid: str, data: AcceptRequest, x_admin_token: str = Header(default="")):
    admin_auth(x_admin_token)
    with db() as c:
        req = c.execute(q("SELECT * FROM requests WHERE id=%s"), (rid,)).fetchone()
        if not req:
            raise HTTPException(404, "Заявка не найдена")
        req = as_dict(req)
        req_row = c.execute(q("SELECT * FROM payment_requisites WHERE id=%s"), (data.requisite_id,)).fetchone()
        if not req_row:
            raise HTTPException(404, "Реквизиты не найдены")
        req_row = as_dict(req_row)
        c.execute(q("UPDATE requests SET status=%s, requisite_id=%s, payment_address=%s, payment_asset=%s, payment_network=%s, payment_label=%s WHERE id=%s"),
                  ("Ожидает оплаты", req_row["id"], req_row["address"], req_row["asset"], req_row["network"], req_row["label"], rid))

    if BOT_TOKEN:
        amount = req.get("amount")
        amount_txt = f"{amount:g} {req.get('asset') or ''}".strip() if isinstance(amount, (int, float)) else ""
        text = (f"🌍 PLANET · заявка {rid}\n"
                f"✅ Оператор принял заявку.\n\n"
                f"Переведи на адрес:\n"
                f"Актив/сеть: {req_row['label']}\n"
                + (f"Актив: {req_row['asset']} · Сеть: {req_row['network']}\n" if req_row.get('asset') else "")
                + f"\n<code>{req_row['address']}</code>\n"
                + (f"\nСумма к переводу: {amount_txt}\n" if amount_txt else "")
                + "\nПосле перевода нажми «✅ Я оплатил».")
        await telegram_call("sendMessage", {
            "chat_id": req["telegram_id"],
            "text": text,
            "parse_mode": "HTML",
            "reply_markup": {"inline_keyboard": [[{"text": "✅ Я оплатил", "callback_data": "paid:" + rid}]]},
        })
    return {"ok": True, "payment_address": req_row["address"], "payment_label": req_row["label"]}


@app.get("/api/admin/rates")
def get_rates(x_admin_token: str = Header(default="")):
    admin_auth(x_admin_token)
    with db() as c:
        rows = c.execute("SELECT key,value FROM settings").fetchall()
    return {r["key"]: r["value"] for r in rows}


@app.put("/api/admin/rates")
def put_rates(data: Rates, x_admin_token: str = Header(default="")):
    admin_auth(x_admin_token)
    with db() as c:
        for k, v in data.model_dump().items():
            c.execute(
                q("INSERT INTO settings(key,value) VALUES(%s,%s) ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value"),
                (k, v),
            )
    return {"ok": True}
