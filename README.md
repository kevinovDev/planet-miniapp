# PLANET — Telegram Mini App + бот + админ-панель

Обменник криптовалюты: Mini App внутри Telegram, бот с кнопкой запуска, админка для оператора.
Стек: FastAPI (Python) + PostgreSQL (Neon/Supabase) + Render (бесплатный веб-сервис).

## Что внутри
- `web/index.html` — Mini App: обмен USDT/BTC/TON/ETH ↔ RUB, расчёт по курсу, заявки, профиль.
- `admin/index.html` — админка: заявки, статусы, курсы и комиссия.
- `server/main.py` — API, проверка Telegram `initData`, БД, уведомления, webhook бота.
- `render.yaml` — описание сервиса Render.

## Локальный запуск (без базы и без Telegram)
```bash
python -m venv .venv
.venv\Scripts\pip install fastapi "uvicorn[standard]" httpx pydantic
.venv\Scripts\python -m uvicorn server.main:app --port 8000
```
Открой `http://127.0.0.1:8000/` — сайт, `http://127.0.0.1:8000/admin` — админка (пароль пустой → вход не нужен).
Без `DATABASE_URL` используется SQLite-файл `planet.db` — удобно для проверки логики.

## Переменные окружения
| Переменная | Обязательна | Что это |
|---|---|---|
| `BOT_TOKEN` | да | токен из @BotFather |
| `WEBAPP_URL` | да | публичный адрес сервиса с `/` на конце |
| `ADMIN_PASSWORD` | да | пароль входа в `/admin` |
| `ADMIN_TELEGRAM_IDS` | да | твой числовой Telegram ID (уведомления о заявках) |
| `DATABASE_URL` | да* | строка подключения PostgreSQL (`sslmode=require`) |
| `WEBHOOK_SECRET` | да | случайная строка 32+ символа (Render генерирует сам) |

\* Без `DATABASE_URL` включится SQLite. На Render это небезопасно: файловая система стирается при перезапуске, заявки пропадут. Для боевого режима нужна внешняя база.

## Публикация (Render + Neon)
1. Создай бесплатный проект на [neon.tech](https://neon.tech) (вход через GitHub) → скопируй connection string (`postgresql://...?sslmode=require`).
2. Залей содержимое этой папки в публичный GitHub-репозиторий.
3. Render → **New → Web Service → Public Git repository** → вставь URL репозитория.
   - Runtime: Python, Build: `pip install -r requirements.txt`, Start: `uvicorn server.main:app --host 0.0.0.0 --port $PORT`
   - Plan: Free.
4. Environment → добавь `BOT_TOKEN`, `WEBAPP_URL` (адрес Render с `/` в конце), `ADMIN_PASSWORD`, `ADMIN_TELEGRAM_IDS`, `DATABASE_URL`, `WEBHOOK_SECRET` (сгенерируй: `python -c "import secrets;print(secrets.token_urlsafe(32))"`), `PYTHON_VERSION=3.12.10`.
5. После деплоя открой `https://ТВОЙ-СЕРВИС.onrender.com/health` → должно быть `{"ok":true,"db":"postgres"}`. Webhook бота ставится автоматически при старте.
6. Открой бота в Telegram → `/start` → кнопка «🌍 Открыть PLANET».
7. Админка: `https://ТВОЙ-СЕРВИС.onrender.com/admin`.

## Чтобы сервис не засыпал
Бесплатный Render засыпает через 15 минут без трафика (первый запрос после сна — до минуты).
Заведи бесплатный пинг на [cron-job.org](https://cron-job.org): URL `https://ТВОЙ-СЕРВИС.onrender.com/health` каждые 10 минут.
750 бесплатных часов в месяц покрывают круглосуточную работу одного сервиса.

## Важно
- Это демонстрационный starter, а не готовая финансовая инфраструктура. Не принимай реальные средства до аудита, проверки лицензий, AML/KYC, налогов и условий провайдеров.
- Никогда не запрашивай seed-фразы, приватные ключи и CVV. Выплаты — вручную, вне приложения.
- `BOT_TOKEN` и `DATABASE_URL` храни только в переменных Render. Не коммить в GitHub и не вставлять в чаты.
