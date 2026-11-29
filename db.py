import os
from contextlib import asynccontextmanager

import aiosqlite
from dotenv import load_dotenv

load_dotenv()
DB_PATH = os.getenv("DB_PATH", "gifts.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS gifts (
    name TEXT PRIMARY KEY,
    gift_id TEXT,
    released_at INTEGER,
    upgradable INTEGER
);
CREATE TABLE IF NOT EXISTS models (
    gift TEXT NOT NULL,
    name TEXT NOT NULL,
    rarity_permille REAL,
    PRIMARY KEY (gift, name)
);
-- floor цена модели на маркете (TON), история снимков
CREATE TABLE IF NOT EXISTS floors (
    ts INTEGER NOT NULL,
    gift TEXT NOT NULL,
    model TEXT NOT NULL,       -- '' = floor по всей коллекции
    market TEXT NOT NULL,
    price_ton REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_floors ON floors (gift, model, ts);
CREATE UNIQUE INDEX IF NOT EXISTS ux_floors ON floors (gift, model, market, ts);
CREATE INDEX IF NOT EXISTS ix_floors_ts ON floors (ts);
-- собственные почасовые снимки цен (по продажам): продолжают ряд, когда внешний датасет не обновляется
CREATE TABLE IF NOT EXISTS own_floors (
    ts INTEGER NOT NULL, gift TEXT NOT NULL, model TEXT NOT NULL DEFAULT '', price_ton REAL NOT NULL,
    PRIMARY KEY (gift, model, ts)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ix_own_ts ON own_floors (ts);
-- тираж подарков (availability_total из открытого датасета)
CREATE TABLE IF NOT EXISTS supply (
    gift_id TEXT PRIMARY KEY,
    total INTEGER NOT NULL
);
-- реальные продажи (публичный канал уведомлений о продажах)
CREATE TABLE IF NOT EXISTS sales (
    id INTEGER PRIMARY KEY,    -- номер поста в канале
    ts INTEGER NOT NULL,
    gift TEXT NOT NULL,
    num INTEGER,
    model TEXT,
    symbol TEXT,
    backdrop TEXT,
    price_ton REAL NOT NULL,
    source TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_sales_model ON sales (gift, model, ts);
CREATE INDEX IF NOT EXISTS ix_sales_ts ON sales (ts);
-- общая капитализация (снимки)
CREATE TABLE IF NOT EXISTS marketcap (
    ts INTEGER PRIMARY KEY,
    usd REAL NOT NULL,
    ton REAL NOT NULL
);
-- живые точки капитализации (раз в 15 минут), считаются по тем же ценам, что видит пользователь
CREATE TABLE IF NOT EXISTS cap_live (
    ts INTEGER PRIMARY KEY,
    ton REAL NOT NULL,
    usd REAL NOT NULL
);
-- цены подарка на разных маркетах (из Gifts_Details датасета), последняя версия
CREATE TABLE IF NOT EXISTS market_prices (
    gift TEXT PRIMARY KEY,
    portals REAL,
    mrkt REAL,
    getgems REAL,
    ts INTEGER
);
-- сводка Peek.tg (открытый запрос, редко): цена, изменение за сутки, число улучшенных (issued) и тираж (total)
CREATE TABLE IF NOT EXISTS peek (
    gift TEXT PRIMARY KEY,
    price REAL,
    change REAL,
    issued INTEGER,
    total INTEGER,
    ts INTEGER
);
-- данные пользователей мини-приложения (id из подписанного Telegram initData)
CREATE TABLE IF NOT EXISTS users (
    tg_id INTEGER PRIMARY KEY,
    first_ts INTEGER NOT NULL,
    last_ts INTEGER NOT NULL
);
-- избранное: kind = gift | model | set (для set в gift лежит id сета)
CREATE TABLE IF NOT EXISTS favs (
    tg_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    gift TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    ts INTEGER NOT NULL,
    PRIMARY KEY (tg_id, kind, gift, model)
);
-- портфель: сколько штук подарка (или конкретной модели) у пользователя
CREATE TABLE IF NOT EXISTS portfolio (
    tg_id INTEGER NOT NULL,
    gift TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    qty REAL NOT NULL,
    PRIMARY KEY (tg_id, gift, model)
);
-- уведомления о цене: cond = below | above | change (изменение за сутки в % по модулю)
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id INTEGER NOT NULL,
    gift TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    cond TEXT NOT NULL,
    value REAL NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    last_fire INTEGER NOT NULL DEFAULT 0
);
-- снайпер: пользователь задаёт коллекцию (и модель) и максимальную цену, бот пишет, когда на маркете появляется подходящий лот
CREATE TABLE IF NOT EXISTS snipes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id INTEGER NOT NULL,
    gift TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    max_price REAL NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created INTEGER NOT NULL DEFAULT 0,
    hits INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_snipes_tg ON snipes (tg_id);
CREATE TABLE IF NOT EXISTS snipe_hits (
    snipe_id INTEGER NOT NULL, nft_id TEXT NOT NULL, price REAL NOT NULL, ts INTEGER NOT NULL,
    PRIMARY KEY (snipe_id, nft_id)
) WITHOUT ROWID;
-- точное число улучшенных подарков коллекции: наибольший существующий номер на публичных страницах t.me/nft/<Имя>-<номер>
CREATE TABLE IF NOT EXISTS issued_exact (
    gift TEXT PRIMARY KEY,
    issued INTEGER NOT NULL,
    ts INTEGER NOT NULL
);
-- фоны подарков (changes.tg): цвета и средняя редкость по всем коллекциям, где фон встречается
CREATE TABLE IF NOT EXISTS backdrops (
    name TEXT PRIMARY KEY,
    center TEXT, edge TEXT, pattern TEXT, text TEXT,
    rarity_avg REAL,
    gifts INTEGER
);
-- цена с учётом фона: самый дешёвый лот той же модели и фона (peek.tg); хранится, чтобы не теряться при перезапуске сервера
CREATE TABLE IF NOT EXISTS bd_prices (
    gift TEXT NOT NULL, model TEXT NOT NULL, backdrop TEXT NOT NULL,
    price REAL, ts INTEGER NOT NULL,
    PRIMARY KEY (gift, model, backdrop)
);
-- история донатов: Stars (из бота) и переводы GRAM/USDT на кошелёк (из tonapi)
-- рефералы: кто кого привёл по ссылке ?start=ref_<id> (считаем только новых пользователей бота)
CREATE TABLE IF NOT EXISTS referrals (invited_id INTEGER PRIMARY KEY, inviter_id INTEGER NOT NULL, ts INTEGER NOT NULL);
-- засчитанные рефералы: друг с NFT в профиле; один NFT (по номеру) и один друг засчитываются только один раз
CREATE TABLE IF NOT EXISTS ref_credits (
    invited_id INTEGER PRIMARY KEY,
    inviter_id INTEGER NOT NULL,
    nft_slug TEXT NOT NULL UNIQUE,
    stars INTEGER NOT NULL,
    ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ref_credits_inviter ON ref_credits (inviter_id);
-- заявки на вывод звёзд: status = pending | paid | rejected
CREATE TABLE IF NOT EXISTS ref_payouts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id INTEGER NOT NULL,
    stars INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    ts INTEGER NOT NULL
);
-- итог розыгрыша NFT среди рефералов: один раз
CREATE TABLE IF NOT EXISTS ref_draw (id INTEGER PRIMARY KEY, winner_id INTEGER NOT NULL, tickets INTEGER NOT NULL, total INTEGER NOT NULL, ts INTEGER NOT NULL);
-- id всех известных подарков (в том числе ещё без улучшения), чтобы заметить новый подарок
CREATE TABLE IF NOT EXISTS seen_gift_ids (id TEXT PRIMARY KEY, ts INTEGER NOT NULL);
-- коллекции, о которых уже знаем (для сообщения о новых подарках)
CREATE TABLE IF NOT EXISTS seen_gifts (name TEXT PRIMARY KEY, ts INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS donations (
    id TEXT PRIMARY KEY,
    ts INTEGER NOT NULL,
    kind TEXT NOT NULL,          -- stars | ton | usdt
    who TEXT NOT NULL,           -- @username / имя / короткий адрес кошелька
    amount REAL NOT NULL
);
-- курс TON/GRAM к USD
CREATE TABLE IF NOT EXISTS rates (
    ts INTEGER PRIMARY KEY,
    ton_usd REAL NOT NULL
);
"""


@asynccontextmanager
async def connect():
    async with aiosqlite.connect(DB_PATH, timeout=30) as conn:
        conn.row_factory = aiosqlite.Row
        # WAL: читатели не блокируют писателя; busy_timeout: при занятой базе ждём, а не падаем «database is locked»
        await conn.execute("PRAGMA busy_timeout=30000")
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA synchronous=NORMAL")
        yield conn


async def init() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(SCHEMA)
        try:  # короткое сообщение к донату (добавлено позже)
            await db.execute("ALTER TABLE donations ADD COLUMN msg TEXT")
        except Exception:
            pass
        try:  # язык пользователя для уведомлений (добавлено позже)
            await db.execute("ALTER TABLE users ADD COLUMN lang TEXT")
        except Exception:
            pass
        for col, typ in (("pf_value", "REAL"), ("pf_count", "INTEGER"), ("pf_name", "TEXT"), ("pf_top", "TEXT"), ("pf_ts", "INTEGER"), ("top_hidden", "INTEGER DEFAULT 0"), ("pf_user", "TEXT")):
            try:  # снимок коллекции пользователя для ранга и дуэлей (добавлено позже)
                await db.execute(f"ALTER TABLE users ADD COLUMN {col} {typ}")
            except Exception:
                pass
        try:  # друг вступил в наш чат (проверяет сервер)
            await db.execute("ALTER TABLE referrals ADD COLUMN in_chat INTEGER NOT NULL DEFAULT 0")
        except Exception:
            pass
        try:  # у приглашённого есть Telegram Premium (пишет бот при запуске)
            await db.execute("ALTER TABLE referrals ADD COLUMN premium INTEGER NOT NULL DEFAULT 0")
        except Exception:
            pass
        try:  # ежедневная сводка по избранному: 1 — включена (добавлено позже)
            await db.execute("ALTER TABLE users ADD COLUMN digest INTEGER NOT NULL DEFAULT 1")
        except Exception:
            pass
        await db.commit()


# Внешний датасет цен перестал обновляться 18.11.2026; строки, записанные позже, — копии устаревших цен, их не используем
DATASET_STALL_TS = 1794969300

# Последняя цена каждой модели (один точечный поиск по индексу на модель, а не просмотр всей истории цен)
LATEST_MODEL_FLOORS = """
SELECT f.gift AS gift, f.model AS model, f.price_ton AS price_ton, f.ts AS ts
FROM models m JOIN floors f ON f.rowid = (
    SELECT x.rowid FROM floors x WHERE x.gift = m.gift AND x.model = m.name AND x.market = 'community' AND x.ts <= 1794969300
    ORDER BY x.ts DESC LIMIT 1)
"""
# Последняя цена коллекции (floor подарка) по каждому подарку
LATEST_GIFT_FLOORS = """
SELECT g.name AS gift,
       (SELECT f.price_ton FROM floors f WHERE f.gift = g.name AND f.model = '' AND f.market = 'community' AND f.ts <= 1794969300 ORDER BY f.ts DESC LIMIT 1) AS price_ton,
       (SELECT f.ts FROM floors f WHERE f.gift = g.name AND f.model = '' AND f.market = 'community' AND f.ts <= 1794969300 ORDER BY f.ts DESC LIMIT 1) AS ts
FROM gifts g
"""
