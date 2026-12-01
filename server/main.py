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


def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS requests(
            id TEXT PRIMARY KEY, telegram_id BIGINT NOT NULL, username TEXT,
            direction TEXT, asset TEXT, amount DOUBLE PRECISION, network TEXT,
            details TEXT, comment TEXT, status TEXT, created_at TEXT)""")
        c.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value DOUBLE PRECISION NOT NULL)")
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


class Rates(BaseModel):
    usdt: float = Field(ge=0); btc: float = Field(ge=0); ton: float = Field(ge=0); eth: float = Field(ge=0)
    fee: float = Field(ge=0, le=100)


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
        "allowed_updates": ["message"],
    })
    log.info("setWebhook: %s", res)
    if WEBAPP_URL:
        await telegram_call("setChatMenuButton", {
            "menu_button": {"type": "web_app", "text": "PLANET", "web_app": {"url": WEBAPP_URL}}
        })
    await telegram_call("setMyCommands", {"commands": [
        {"command": "start", "description": "Открыть PLANET"},
        {"command": "help", "description": "Как это работает"},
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


@app.post("/telegram/webhook/{secret}")
async def telegram_webhook(secret: str, request: Request):
    if not WEBHOOK_SECRET or not secrets.compare_digest(secret, WEBHOOK_SECRET):
        raise HTTPException(403, "Forbidden")
    update = await request.json()
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    text_in = (message.get("text") or "").strip()
    if not chat_id:
        return {"ok": True}

    if text_in.startswith("/start"):
        if not WEBAPP_URL:
            await telegram_call("sendMessage", {
                "chat_id": chat_id,
                "text": "PLANET временно настраивается. Попробуй позже.",
            })
        else:
            await telegram_call("sendMessage", {
                "chat_id": chat_id,
                "text": "Добро пожаловать в PLANET!\n\n"
                        "Создай заявку на обмен. Курс, проверку и выплату выполняет оператор вручную.\n\n"
                        "Нажми кнопку ниже, чтобы открыть обменник.",
                "reply_markup": {
                    "keyboard": [[{"text": "🌍 Открыть PLANET", "web_app": {"url": WEBAPP_URL}}]],
                    "resize_keyboard": True,
                },
            })
    elif text_in.startswith("/help"):
        await telegram_call("sendMessage", {
            "chat_id": chat_id,
            "text": "PLANET — обмен криптовалюты.\n\n"
                    "1. Открой приложение кнопкой ниже или командой /start\n"
                    "2. Выбери направление и сумму\n"
                    "3. Укажи реквизиты и создай заявку\n"
                    "4. Оператор подтвердит курс и выполнит обмен\n\n"
                    "PLANET никогда не просит seed-фразу или приватные ключи.",
        })
    else:
        await telegram_call("sendMessage", {
            "chat_id": chat_id,
            "text": "Чтобы открыть обменник, нажми кнопку «🌍 Открыть PLANET» или отправь /start.",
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


@app.post("/api/requests")
async def create_request(data: NewRequest, x_telegram_init_data: str = Header(default="")):
    user = verify_init_data(x_telegram_init_data)
    if data.asset not in {"USDT", "BTC", "TON", "ETH"}:
        raise HTTPException(400, "Неизвестный актив")
    if data.direction not in {"Крипта → RUB", "RUB → Крипта"}:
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
def my_requests(x_telegram_init_data: str = Header(default="")):
    user = verify_init_data(x_telegram_init_data)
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
    if data.status not in {"Принята", "Отклонена", "Выполнена"}:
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
