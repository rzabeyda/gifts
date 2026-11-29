import asyncio
import calendar
import io
import logging
import re
import statistics
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException
from PIL import Image
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

import caps
import collectors
import modchat
import db
import images
import themes

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx пишет полный адрес запроса, а в адресе Bot API лежит токен бота: в журнал это не попадает
WEB = Path(__file__).parent / "web"


async def keep_warm():
    """Кэши живут 30–60 с; обновляем их в фоне, чтобы пользователь не ждал пересчёта (он занимал ~4 с)."""
    while True:
        try:
            await gifts()
            await api_themes()
            await all_models()
            # тяжёлый расчёт «изменений моделей» обновляем заранее, пока кэш ещё не истёк, чтобы пользователь его не ждал
            if time.time() - _mc_cache["t"] > 1200:
                async with _mc_lock:
                    if time.time() - _mc_cache["t"] > 1200:
                        await _model_changes_compute()
        except Exception as e:
            logging.warning("warm: %s", e)
        await asyncio.sleep(15)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.init()
    tasks = [
        asyncio.create_task(collectors.run_forever(collectors.collect_catalog, 3600, "catalog")),
        asyncio.create_task(collectors.run_forever(collectors.collect_rates, 120, "rates")),
        asyncio.create_task(collectors.run_forever(collectors.collect_marketcap, 600, "marketcap")),
        asyncio.create_task(collectors.run_forever(collectors.collect_supply, 6 * 3600, "supply")),
        asyncio.create_task(collectors.run_forever(collectors.collect_marketcap_estimate, 600, "marketcap-est")),
        asyncio.create_task(collectors.run_forever(collectors.collect_floors, 600, "floors")),
        asyncio.create_task(collectors.run_forever(collectors.collect_portals, 600, "portals")),
        asyncio.create_task(collectors.run_forever(collectors.collect_peek, 900, "peek")),
        asyncio.create_task(collectors.run_forever(collectors.collect_donations, 600, "donations")),
        asyncio.create_task(collectors.run_forever(collectors.collect_peek_models, 3 * 3600, "peek-models")),
        asyncio.create_task(collectors.run_forever(collectors.collect_issued, 12 * 3600, "issued")),
        asyncio.create_task(collectors.run_forever(collectors.collect_sales, 60, "sales")),
        asyncio.create_task(collectors.run_forever(collectors.prewarm_images, 900, "images")),
        asyncio.create_task(cap_snapshots()),
        asyncio.create_task(keep_warm()),
        asyncio.create_task(own_snapshots()),
        asyncio.create_task(alerts_loop()),
        asyncio.create_task(snipe_loop()),
        asyncio.create_task(digest_loop()),
        asyncio.create_task(snapshot_loop()),
        asyncio.create_task(credit_referrals()),
        asyncio.create_task(check_chat_members()),
        asyncio.create_task(new_gifts_loop()),
    ]
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def api_auth(request, call_next):
    """API отдаётся только из мини-приложения: нужна подписанная Telegram строка initData (её проверяет HMAC токеном бота).
    Служебный ключ DEV_API_KEY из окружения сервера нужен для проверок и нигде не публикуется."""
    if request.url.path.startswith("/api/") and request.method != "OPTIONS":
        dev = os.getenv("DEV_API_KEY", "")
        if verify_init_data(request.headers.get("x-init-data", "")) is None and not (dev and hmac.compare_digest(request.headers.get("x-dev-key", ""), dev)):
            from fastapi.responses import JSONResponse
            return JSONResponse({"detail": "telegram auth required"}, status_code=401)
    return await call_next(request)


@app.middleware("http")
async def no_cache_page(request, call_next):
    """Страница приложения не кэшируется (иначе Telegram может долго показывать старую версию)."""
    resp = await call_next(request)
    if request.url.path in ("/", "/index.html"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


async def q(sql: str, args: tuple = ()):
    async with db.connect() as conn:
        cur = await conn.execute(sql, args)
        return [dict(r) for r in await cur.fetchall()]


_eff_cache: dict = {"t": 0.0, "v": {}}
FRESH_SALE = 3 * 3600  # свежие продажи (последние 3 часа) задают актуальный уровень цен вместо устаревшего датасета
sale_floor: dict[str, float] = {}  # цена подарка по свежим продажам (заполняет effective_floors)
FRESH_SNAPSHOT = 6 * 3600  # снимок цен моложе 6 часов считаем свежим: калибровка по продажам не нужна
RECENT = 3600  # окно «быстрого уровня» цены
ASK_PREMIUM = 1.0  # сверка с Gift Charts (21.10): поправка +3.5% завышала цены ходовых подарков на 2–5%, убрана
OUTLIER = 0.85        # продажа дешевле 85% от «нижнего кластера» продаж подарка — выброс (ошибочный лот), не учитываем


async def effective_floors() -> dict:
    """Цена модели = минимум из датасета и самых дешёвых свежих продаж (без выбросов).

    Датасет обновляется редко, и цена там может быть выше реальной; раз модель только что продали
    дешевле, значит, лот по такой цене существовал. Но одиночная продажа сильно ниже остальных (случайно
    выставленный лот) не должна тянуть вниз цену всего подарка, поэтому такие продажи отбрасываются.
    Результат кэшируется на минуту.
    """
    if time.time() - _eff_cache["t"] < 120:
        return _eff_cache["v"]
    base = await q(db.LATEST_MODEL_FLOORS)
    sold = await q(
        "SELECT gift, model, price_ton, ts FROM sales WHERE ts > strftime('%s','now') - ?", (FRESH_SALE,)
    )
    ds = {(r["gift"], r["model"]): r["price_ton"] for r in base}
    # Возраст снимка цен по каждому подарку: пока он свежий, цены датасета верны как есть (сверка с Gift Charts 22.10
    # показала совпадение до сотых), калибровка по продажам нужна только если датасет устарел.
    snap_ts: dict[str, int] = {}
    for r in base:
        snap_ts[r["gift"]] = max(r["ts"], snap_ts.get(r["gift"], 0))
    by_gift: dict[str, list] = {}
    for r in sold:
        by_gift.setdefault(r["gift"], []).append(r)
    clean: list[dict] = []  # свежие продажи без выбросов
    for gift, ss in by_gift.items():
        low = sorted(r["price_ton"] for r in ss)[:5]  # нижний кластер цен подарка
        ref = statistics.median(low) if len(low) >= 3 else None
        clean += [r for r in ss if not (ref and r["price_ton"] < OUTLIER * ref)]
    # Цена подарка по продажам — для подарков, которых нет в датасете (Resistance Dog и др.): медиана трёх самых
    # дешёвых свежих продаж (>= 5 продаж за окно)
    day = await q("SELECT gift, price_ton, ts FROM sales WHERE ts > strftime('%s','now') - 86400")
    by_day: dict[str, list[tuple[int, float]]] = {}
    for r in day:
        by_day.setdefault(r["gift"], []).append((r["ts"], r["price_ton"]))
    sale_floor.clear()
    cutoff = time.time() - FRESH_SALE
    for gft, lst in by_day.items():
        recent = [p for t, p in lst if t > cutoff]
        ps = recent if len(recent) >= 5 else [p for _, p in lst]  # мало свежих продаж — берём окно 24 часа
        if len(ps) >= 5:
            low = sorted(ps)[:5]
            ref = statistics.median(low)
            ps = sorted(p for p in ps if p >= OUTLIER * ref)  # без выбросов
            sale_floor[gft] = statistics.median(ps[:3])
    # Калибровка уровня: датасет задаёт соотношение цен между моделями, а свежие продажи — общий уровень цен
    # подарка. Для каждого подарка берём медиану (цена продажи / цена датасета той же модели); при малом числе
    # продаж подтягиваем к общей по рынку.
    pairs: dict[str, list[float]] = {}
    for r in clean:
        d = ds.get((r["gift"], r["model"]))
        if d and 0.5 <= r["price_ton"] / d <= 2:
            pairs.setdefault(r["gift"], []).append(r["price_ton"] / d)
    allr = [x for v in pairs.values() for x in v]
    glob = statistics.median(allr) if len(allr) >= 20 else 1.0
    scale: dict[str, float] = {}
    for gift, v in pairs.items():
        n = len(v)
        scale[gift] = min(2.0, max(0.6, (n * statistics.median(v) + 5 * glob) / (n + 5)))
    # Быстрый уровень: у ходовых подарков (>= 6 продаж за последний час) цена подгоняется по трём самым дешёвым
    # свежим продажам — рынок движется быстрее, чем успевает медиана за 3 часа.
    now_ts = time.time()
    recent: dict[str, list[float]] = {}
    for r in clean:
        if now_ts - r["ts"] <= RECENT:
            recent.setdefault(r["gift"], []).append(r["price_ton"])
    ds_min: dict[str, float] = {}
    for (gift, _m), p in ds.items():
        ds_min[gift] = min(p, ds_min.get(gift, p))
    for gift, ps in recent.items():
        if len(ps) >= 6 and ds_min.get(gift):
            scale[gift] = min(2.0, max(0.6, statistics.median(sorted(ps)[:3]) / ds_min[gift]))
    # Продажи идут по самым дешёвым лотам, а цена на маркете — это цена самого дешёвого лота из тех, что висят
    # сейчас (она чуть выше). Поправка подобрана по ценам маркета, которые сообщил пользователь (Brownie 4.18,
    # минимум по рынку 3.75): без неё цены у нас ниже на 3–5%.
    out: dict = {}
    for (gift, model), p in ds.items():
        fresh = now_ts - snap_ts.get(gift, 0) < FRESH_SNAPSHOT
        out.setdefault(gift, {})[model] = (p if fresh else p * scale.get(gift, glob) * ASK_PREMIUM, "dataset")
    for r in clean:  # модели, которых нет в датасете: берём цену свежей продажи
        if (r["gift"], r["model"]) not in ds:
            cur = out.setdefault(r["gift"], {}).get(r["model"])
            if cur is None or r["price_ton"] < cur[0]:
                out[r["gift"]][r["model"]] = (r["price_ton"], "sale")
    if collectors.portals_fresh():  # настоящие цены маркета важнее оценок по датасету и продажам
        for (g, m), v in collectors.PORTALS["model"].items():
            out.setdefault(g, {})[m] = (v, "market")
    _eff_cache.update(t=time.time(), v=out)
    return out


@app.get("/api/gifts")
async def gifts():
    """Коллекции с ценой, тиражом, капитализацией и изменениями (кэш 30 секунд: расчёт тяжёлый, ~1 с)."""
    if _gifts_cache["v"] is not None and time.time() - _gifts_cache["t"] < 60:
        return _gifts_cache["v"]
    async with _gifts_cache["lock"]:  # одновременные запросы ждут один пересчёт, а не считают каждый свой
        if _gifts_cache["v"] is not None and time.time() - _gifts_cache["t"] < 60:
            return _gifts_cache["v"]
        rows = await _gifts_compute()
        _gifts_cache.update(t=time.time(), v=rows)
        return rows


_gifts_cache: dict = {"t": 0.0, "v": None, "lock": asyncio.Lock()}


async def _gifts_compute():
    rows = await q(
        """
        SELECT g.name, g.gift_id, g.released_at,
               (SELECT total FROM supply s WHERE s.gift_id = g.gift_id) AS supply,
               (SELECT COUNT(*) FROM models m WHERE m.gift = g.name) AS models,
               (SELECT f.ts FROM floors f WHERE f.gift = g.name AND f.model = '' ORDER BY f.ts DESC LIMIT 1) AS updated
        FROM gifts g WHERE g.upgradable = 1 ORDER BY g.released_at
        """
    )
    eff = await effective_floors()
    async with db.connect() as conn:
        upg = await collectors.upgraded_map(conn)  # оценка числа улучшенных по серийным номерам продаж
    # история floor коллекции (снимки источника): по ней считаем изменение цены за разные периоды
    hist: dict[str, list] = {}
    for h in await q(
        "SELECT gift, ts, price_ton FROM floors WHERE gift IN (SELECT name FROM gifts) AND model = '' AND market = 'community' AND ts <= 1794969300 ORDER BY gift, ts"
    ):
        hist.setdefault(h["gift"], []).append((h["ts"], h["price_ton"]))
    gfl = {g: {"price_ton": s[-1][1], "ts": s[-1][0]} for g, s in hist.items() if s}  # цена подарка из датасета (floor_price_ton): последняя точка истории
    for o in await q("SELECT gift, ts, price_ton FROM own_floors WHERE gift IN (SELECT name FROM gifts) AND model = '' ORDER BY gift, ts"):
        s = hist.setdefault(o["gift"], [])  # своих точек добавляем только позже последней точки датасета
        if not s or o["ts"] > s[-1][0]:
            s.append((o["ts"], o["price_ton"]))
    for r in rows:  # подарок без снимков в датасете: ряд цены по продажам, чтобы считать рост
        if len(hist.get(r["name"], [])) < 2:
            ser = await sales_series(r["name"], None, 365)
            if len(ser) >= 2:
                hist[r["name"]] = [(p["ts"], p["price_ton"]) for p in ser]
    mkt = {x["gift"]: x for x in await q("SELECT gift, portals, mrkt, getgems FROM market_prices")}
    now_ts = time.time()
    trades: dict[str, dict] = {}  # продажи с MRKT (наша база продаж): число и оборот за периоды
    for per, days in PERIOD_DAYS.items():
        since = 0 if days is None else int(now_ts - days * 86400)
        for x in await q("SELECT gift, COUNT(*) AS n, SUM(price_ton) AS v FROM sales WHERE ts >= ? GROUP BY gift", (since,)):
            trades.setdefault(x["gift"], {})[per] = (x["n"], x["v"])
    for r in rows:  # цена подарка; капитализация = число улучшенных × эта цена
        g0 = gfl.get(r["name"])
        c30 = collectors.portals_change(r["name"], 30)
        if c30 is not None:
            r["changes"] = {**(r.get("changes") or {}), "30m": c30}
        if collectors.portals_fresh() and r["name"] in collectors.PORTALS["gift"]:
            r["floor_ton"] = collectors.PORTALS["gift"][r["name"]]
        elif g0 and now_ts - g0["ts"] < FRESH_SNAPSHOT:
            r["floor_ton"] = g0["price_ton"]
        elif g0 is None and r["name"] in sale_floor:  # подарка нет в датасете — цена по свежим продажам
            r["floor_ton"] = sale_floor[r["name"]]
        else:  # снимок устарел — оцениваем по ценам моделей, подогнанным под свежие продажи
            r["floor_ton"] = caps.collection_floor({m: p for m, (p, _) in eff.get(r["name"], {}).items()})
        r["upgraded"] = upg.get(r["name"])
        count = r["upgraded"] or r["supply"]
        r["cap_ton"] = r["floor_ton"] * count if r["floor_ton"] and count else None
        ser = list(hist.get(r["name"], []))
        if r["floor_ton"] and (not ser or ser[-1][0] < now_ts - 600):
            ser.append((int(now_ts), r["floor_ton"]))
        r["changes"] = price_changes(ser)
        if r["changes"].get("1d") is None:  # своего ряда за сутки ещё нет: оцениваем по продажам (уровень цен сейчас и сутки назад)
            sc = (await sales_level_changes()).get(r["name"])
            if sc is not None:
                r["changes"]["1d"] = sc
        t = trades.get(r["name"], {})
        r["trades"] = {per: (t.get(per) or (0, 0))[0] for per in PERIOD_DAYS}
        r["volume"] = {per: round((t.get(per) or (0, 0))[1] or 0, 1) for per in PERIOD_DAYS}
        mp = mkt.get(r["name"])
        r["markets"] = {"portals": mp["portals"], "mrkt": mp["mrkt"], "getgems": mp["getgems"]} if mp else {}
        if collectors.portals_fresh() and r["name"] in collectors.PORTALS["gift"]:
            r["markets"] = {"portals": collectors.PORTALS["gift"][r["name"]]}  # цены остальных маркетов из старого датасета устарели — не показываем
    return rows


_slc_cache: dict = {"t": 0.0, "v": {}}


async def sales_level_changes() -> dict:
    """Изменение уровня цен подарка за сутки по продажам: нижняя четверть цен за последние 6 часов против окна ±3 часа сутки назад.
    Нужно, пока у подарка нет собственного суточного ряда цен. Считается только при >= 5 продажах в каждом окне."""
    if time.time() - _slc_cache["t"] < 600 and _slc_cache["v"]:
        return _slc_cache["v"]
    now_t = time.time()
    a, b = {}, {}
    for r in await q("SELECT gift, ts, price_ton FROM sales WHERE ts > ?", (int(now_t - 28 * 3600),)):
        if r["ts"] > now_t - 6 * 3600:
            a.setdefault(r["gift"], []).append(r["price_ton"])
        elif now_t - 27 * 3600 < r["ts"] < now_t - 21 * 3600:
            b.setdefault(r["gift"], []).append(r["price_ton"])
    out = {}
    for g, pa in a.items():
        pb = b.get(g)
        if pb and len(pa) >= 5 and len(pb) >= 5:
            la, lb = sorted(pa)[len(pa) // 4], sorted(pb)[len(pb) // 4]
            if lb > 0:
                out[g] = round((la / lb - 1) * 100, 2)
    _slc_cache.update(t=time.time(), v=out)
    return out


PERIOD_DAYS = {"1h": 1 / 24, "1d": 1, "1w": 7, "1m": 30, "all": None}


def price_changes(series: list[tuple[int, float]]) -> dict:
    """Изменение цены в % за периоды: к снимку не позже чем «период» назад от последнего.

    Если истории короче периода, сравниваем с самым ранним снимком (то есть «с начала данных»).
    """
    out = {k: None for k in PERIOD_DAYS}
    if len(series) < 2:
        return out
    last_ts, last_p = series[-1]
    for key, days in PERIOD_DAYS.items():
        older = [(t, p) for t, p in series[:-1] if days is not None and t <= last_ts - days * 86400]
        if not older and days is not None and days < 1:  # за час сравнивать не с чем: нужен снимок старше часа
            continue
        if older and last_ts - days * 86400 - older[-1][0] > max(days * 86400 * 0.6, 6 * 3600):
            continue  # ближайший снимок слишком старый для этого периода (например, пропуск из-за остановки источника): прочерк
        base = older[-1][1] if older else series[0][1]
        if base:
            out[key] = round((last_p / base - 1) * 100, 2)
    return out


# --- картинки: см. images.py (кэш + сжатие), здесь только отдача ---
_img_sem = asyncio.Semaphore(24)
_img_client: httpx.AsyncClient | None = None


async def serve_image(kind: str, a: str, b: str, full: bool, names: tuple[str, str] | None = None):
    if not images.SAFE.match(a) or (b and not images.ok_part(b)):
        raise HTTPException(404)
    headers = {"Cache-Control": "public, max-age=2592000, immutable"}
    path = images.path_for(kind, a, b, full)
    if not path.exists():  # не из предзагрузки: скачиваем при первом запросе
        global _img_client
        _img_client = _img_client or httpx.AsyncClient(timeout=30, follow_redirects=True)
        async with _img_sem:
            path = await images.ensure(_img_client, kind, a, b, full, names=names)
        if path is None:
            raise HTTPException(404)
    return FileResponse(path, media_type="image/webp", headers=headers)


@app.get("/img/g/{a}.webp")
async def img_gift(a: str, full: int = 0):
    real = next((r["name"] for r in await q("SELECT name FROM gifts") if images.short(r["name"]) == a), None)  # настоящее название для каталога
    return await serve_image("g", a, "", bool(full), (real, "") if real else None)


@app.get("/img/m/{a}/{b}.webp")
async def img_model(a: str, b: str, full: int = 0, g: str = "", m: str = ""):
    names = (g, m) if g and m and len(g) <= 80 and len(m) <= 120 else None  # настоящие названия для запасного источника
    return await serve_image("m", a, b, bool(full), names)


@app.get("/api/gifts/{gift}/models")
async def models(gift: str):
    rows = await q(
        """
        SELECT m.name, m.rarity_permille,
               (SELECT f.price_ton FROM floors f WHERE f.gift = m.gift AND f.model = m.name
                 ORDER BY f.ts DESC, f.price_ton LIMIT 1) AS floor_ton,
               (SELECT f.ts FROM floors f WHERE f.gift = m.gift AND f.model = m.name
                 ORDER BY f.ts DESC LIMIT 1) AS updated,
               (SELECT s.price_ton FROM sales s WHERE s.gift = m.gift AND s.model = m.name
                 ORDER BY s.ts DESC LIMIT 1) AS last_sale_ton,
               (SELECT s.ts FROM sales s WHERE s.gift = m.gift AND s.model = m.name
                 ORDER BY s.ts DESC LIMIT 1) AS last_sale_ts,
               (SELECT COUNT(*) FROM sales s WHERE s.gift = m.gift AND s.model = m.name) AS sales_count
        FROM models m WHERE m.gift = ?
        """,
        (gift,),
    )
    if not rows:
        raise HTTPException(404, "unknown gift")
    eff = (await effective_floors()).get(gift, {})
    for r in rows:
        r["floor_ton"], r["price_src"] = eff.get(r["name"], (None, None))
    rows.sort(key=lambda r: (r["floor_ton"] is None, r["floor_ton"] or 0, r["name"]))
    return rows


async def sales_series(gift: str, model: str | None, days: float) -> list[dict]:
    """Почасовой ряд цены по реальным продажам (для подарков без снимков в датасете):
    за каждый час берётся нижняя четверть цен продаж за последние 6 часов. -> [{ts, price_ton}]"""
    since = int(time.time() - days * 86400)
    if model is None:
        rows = await q("SELECT ts / 3600 AS h, price_ton FROM sales WHERE gift = ? AND ts > ? ORDER BY h", (gift, since))
    else:
        rows = await q("SELECT ts / 3600 AS h, price_ton FROM sales WHERE gift = ? AND model = ? AND ts > ? ORDER BY h", (gift, model, since))
    if not rows:
        return []
    by_h: dict[int, list[float]] = {}
    for r in rows:
        by_h.setdefault(r["h"], []).append(r["price_ton"])
    out, hours = [], sorted(by_h)
    for h in range(hours[0], hours[-1] + 1):
        win = [p for k in range(h - 5, h + 1) for p in by_h.get(k, ())]
        if not win:
            continue
        win.sort()
        out.append({"ts": h * 3600 + 1800, "price_ton": win[len(win) // 4]})  # нижняя четверть продаж за 6 часов: цена коллекции без случайно дешёвых лотов
    return out


@app.get("/api/gifts/{gift}/models/{model}/history")
async def history(gift: str, model: str, days: int = 7):
    """История цены модели (снимки датасета) и точки реальных продаж за период."""
    floors = await q(
        """SELECT ts, MIN(price_ton) AS price_ton FROM floors
           WHERE gift = ? AND model = ? AND ts <= 1794969300 AND ts > strftime('%s','now') - ? * 86400
           GROUP BY ts ORDER BY ts""",
        (gift, model, days),
    )
    sales = await q(
        """SELECT ts, price_ton FROM sales
           WHERE gift = ? AND model = ? AND ts > strftime('%s','now') - ? * 86400 ORDER BY ts""",
        (gift, model, days),
    )
    last = floors[-1]["ts"] if floors else 0  # после остановки датасета ряд продолжают собственные снимки
    floors += await q("SELECT ts, price_ton FROM own_floors WHERE gift = ? AND model = ? AND ts > ? AND ts > strftime('%s','now') - ? * 86400 ORDER BY ts", (gift, model, last, days))
    if len(floors) < 2:  # модели нет в датасете: линия цены строится по продажам
        floors = await sales_series(gift, model, days)
    return {"floors": floors, "sales": sales}


@app.get("/api/gifts/{gift}/history")
async def gift_history(gift: str, days: int = 30):
    """История цены подарка (floor коллекции по снимкам источника + сегодняшняя цена) и реальные продажи."""
    floors = await q(
        """SELECT ts, price_ton FROM floors
           WHERE gift = ? AND model = '' AND market = 'community' AND ts <= 1794969300 AND ts > strftime('%s','now') - ? * 86400
           ORDER BY ts""",
        (gift, days),
    )
    sales = await q(
        """SELECT ts, price_ton FROM (SELECT ts, price_ton FROM sales
              WHERE gift = ? AND ts > strftime('%s','now') - ? * 86400 ORDER BY ts DESC LIMIT 400) ORDER BY ts""",
        (gift, days),
    )
    last = floors[-1]["ts"] if floors else 0  # после остановки датасета ряд продолжают собственные снимки
    floors += await q("SELECT ts, price_ton FROM own_floors WHERE gift = ? AND model = '' AND ts > ? AND ts > strftime('%s','now') - ? * 86400 ORDER BY ts", (gift, last, days))
    if len(floors) < 2:  # подарка нет в датасете: линия цены строится по продажам
        floors = await sales_series(gift, None, days)
    price = caps.collection_floor({m: p for m, (p, _) in (await effective_floors()).get(gift, {}).items()})
    # сегодняшняя цена (как в списке подарков) отдаётся отдельно: она откалибрована по свежим продажам и не
    # должна выглядеть как скачок на линии из снимков источника
    return {"floors": floors, "sales": sales, "now": {"ts": int(time.time()), "price_ton": price} if price else None}


_theme_cache: dict = {"t": 0.0, "v": {}}


async def theme_members() -> dict:
    """Модели по темам: {id: [{gift, name, rarity_permille}, ...]} (кэш на 5 минут)."""
    if time.time() - _theme_cache["t"] < 300 and _theme_cache["v"]:
        return _theme_cache["v"]
    idx: dict = {tid: [] for tid in themes.TITLES}
    for r in await q("SELECT gift, name, rarity_permille FROM models"):
        for tid in themes.match(r["gift"], r["name"]):
            idx[tid].append(r)
    _theme_cache.update(t=time.time(), v=idx)
    return idx


_sales_cache: dict = {"t": 0.0, "v": {}}


async def sales_by_model() -> dict:
    """Число продаж по моделям за периоды: {(подарок, модель): {период: n}} (кэш 60 секунд)."""
    if time.time() - _sales_cache["t"] < 60 and _sales_cache["v"]:
        return _sales_cache["v"]
    out: dict = {}
    now_ts = time.time()
    for per, days in PERIOD_DAYS.items():
        since = 0 if days is None else int(now_ts - days * 86400)
        for x in await q("SELECT gift, model, COUNT(*) AS n FROM sales WHERE ts >= ? GROUP BY gift, model", (since,)):
            out.setdefault((x["gift"], x["model"]), {})[per] = x["n"]
    _sales_cache.update(t=time.time(), v=out)
    return out


@app.get("/api/themes")
async def api_themes():
    idx, eff, mch, sbm = await theme_members(), await effective_floors(), await model_changes(), await sales_by_model()
    sup = {g["name"]: (g.get("upgraded") or g.get("supply") or 0) for g in await gifts()}
    out = []
    for tid, title, _, _ in themes.THEMES:
        ms = idx.get(tid, [])
        if len(ms) < 3:
            continue
        prices = [eff[m["gift"]][m["name"]][0] for m in ms if m["name"] in eff.get(m["gift"], {})]
        rare = sorted(ms, key=lambda m: (m["rarity_permille"] is None, m["rarity_permille"] or 0))[:3]
        out.append({"id": tid, "group": themes.GROUP_OF.get(tid, "other"), "title": title, "title_en": themes.TITLES_EN.get(tid, title), "count": len(ms),
                    "floor_ton": min(prices) if prices else None,
                    "changes": {per: (round(statistics.median(c), 2) if (c := [(mch.get((x["gift"], x["name"])) or {}).get(per) for x in ms if (mch.get((x["gift"], x["name"])) or {}).get(per) is not None]) else None) for per in PERIOD_DAYS},
                    "supply": round(sum(sup.get(x["gift"], 0) * (x["rarity_permille"] or 0) / 1000 for x in ms)),
                    "trades": {per: sum((sbm.get((x["gift"], x["name"])) or {}).get(per, 0) for x in ms) for per in PERIOD_DAYS},
                    "samples": [{"gift": m["gift"], "model": m["name"]} for m in rare]})
    return out


@app.get("/api/themes/{tid}/models")
async def api_theme_models(tid: str):
    if tid not in themes.TITLES:
        raise HTTPException(404, "unknown theme")
    ms, eff = (await theme_members())[tid], await effective_floors()
    mch, sbm = await model_changes(), await sales_by_model()
    sup = {g["name"]: (g.get("upgraded") or g.get("supply") or 0) for g in await gifts()}
    last = {(r["gift"], r["model"]): r for r in await q(
        "SELECT gift, model, price_ton, MAX(ts) AS ts FROM sales GROUP BY gift, model")}
    out = []
    for m in ms:
        price, src = eff.get(m["gift"], {}).get(m["name"], (None, None))
        ls = last.get((m["gift"], m["name"]))
        out.append({"gift": m["gift"], "name": m["name"], "rarity_permille": m["rarity_permille"],
                    "floor_ton": price, "price_src": src,
                    "changes": {per: (mch.get((m["gift"], m["name"])) or {}).get(per) for per in PERIOD_DAYS},
                    "trades": {per: (sbm.get((m["gift"], m["name"])) or {}).get(per, 0) for per in PERIOD_DAYS},
                    "supply": round(sup.get(m["gift"], 0) * (m["rarity_permille"] or 0) / 1000),
                    "last_sale_ton": ls["price_ton"] if ls else None, "last_sale_ts": ls["ts"] if ls else None})
    out.sort(key=lambda r: (r["floor_ton"] is None, r["floor_ton"] or 0, r["name"]))
    return {"id": tid, "title": themes.TITLES[tid], "title_en": themes.TITLES_EN.get(tid, themes.TITLES[tid]), "models": out}


# ---- живые лоты с peek.tg (открытый поиск без входа в Telegram): редко, с кэшем и общим ограничителем частоты ----
_live_cache: dict = {}
_live_state = {"last": 0.0, "lock": asyncio.Lock()}
LIVE_TTL, LIVE_GAP = 300, 3.0  # кэш на ключ 5 минут; не чаще одного запроса к peek.tg раз в 3 секунды


_tonusd_cache: dict = {"t": 0.0, "v": []}


@app.get("/api/tonusd")
async def api_tonusd():
    """История курса TON к USD (точки примерно раз в 11 часов с декабря 2025): график в долларах считается по курсу на момент каждой точки."""
    if _tonusd_cache["v"] and time.time() - _tonusd_cache["t"] < 6 * 3600:
        return {"p": _tonusd_cache["v"]}
    start, end, pts = 1764547200, int(time.time()), {}
    step = (end - start) // 4 + 1
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            for i in range(4):
                a, b = start + i * step, min(end, start + (i + 1) * step)
                r = await c.get("https://tonapi.io/v2/rates/chart", params={"token": "ton", "currency": "usd", "start_date": a, "end_date": b, "points_count": 200})
                for t, v in r.json().get("points", []):
                    pts[int(t)] = float(v)
                await asyncio.sleep(1.3)
    except Exception as e:
        logging.warning("tonusd: %s", e)
    out = [[t, round(v, 5)] for t, v in sorted(pts.items()) if v > 0]
    if out:
        _tonusd_cache.update(t=time.time(), v=out)
    return {"p": out or _tonusd_cache["v"]}


_lots_cache: dict = {}


@app.get("/api/lots")
async def api_lots(gift: str, model: str = "", backdrop: str = "", offset: int = 0):
    """Выставленные на маркете подарки коллекции (можно с моделью и фоном), от дешёвых к дорогим, по 50. Кэш 45 секунд."""
    if len(gift) > 80 or len(model) > 120 or len(backdrop) > 60 or not (0 <= offset <= 2000):
        raise HTTPException(400, "bad request")
    key = (gift, model, backdrop, offset)
    hit = _lots_cache.get(key)
    if hit and time.time() - hit[0] < 45:
        return hit[1]
    if not os.getenv("PORTALS_KEY"):
        return {"items": [], "more": False, "ok": False}
    async with httpx.AsyncClient(timeout=30) as c:
        cid = await collectors.portals_cid(c, gift)
        if not cid:
            return {"items": [], "more": False, "ok": False}
        params = {"collection_id": cid, "status": "listed", "sort_by": "price asc", "limit": 50, "offset": offset}
        if model:
            params["filter_by_models"] = model
        if backdrop:
            params["filter_by_backdrops"] = backdrop
        r = await collectors.portals_get(c, "/nfts/search", params)
    if r is None or r.status_code != 200:
        return {"items": [], "more": False, "ok": False}
    res = r.json().get("results") or []
    items = []
    for x in res:
        at = {a.get("type"): a.get("value") for a in x.get("attributes") or []}
        rar = {a.get("type"): a.get("rarity_per_mille") for a in x.get("attributes") or []}
        try:
            price = float(x.get("price"))
        except (TypeError, ValueError):
            continue
        items.append({"id": x.get("id"), "number": x.get("external_collection_number"), "model": at.get("model"), "backdrop": at.get("backdrop"),
                      "symbol": at.get("symbol"), "photo": x.get("photo_url"), "rar": {k: (round(v / 10, 2) if isinstance(v, (int, float)) else None) for k, v in rar.items()}, "price": price, "url": PORTALS_GIFT_LINK.format(id=x.get("id"))})
    out = {"items": items, "more": len(res) >= 50, "ok": True}
    if len(_lots_cache) > 300:
        _lots_cache.clear()
    _lots_cache[key] = (time.time(), out)
    return out


@app.get("/api/live")
async def api_live(gift: str, model: str = ""):
    """Самые дешёвые лоты подарка/модели по маркетам: {markets: {market: мин. цена}, items: [...], total}. Без данных о владельцах."""
    if len(gift) > 80 or len(model) > 120:
        raise HTTPException(400, "bad request")
    key = (gift, model)
    hit = _live_cache.get(key)
    if hit and time.time() - hit["t"] < LIVE_TTL:
        return hit["v"]
    async with _live_state["lock"]:
        hit = _live_cache.get(key)
        if hit and time.time() - hit["t"] < LIVE_TTL:
            return hit["v"]
        wait = _live_state["last"] + LIVE_GAP - time.time()
        if wait > 0:
            await asyncio.sleep(wait)
        _live_state["last"] = time.time()
        name = re.sub(r"[^A-Za-z]", "", gift)
        params = {"name": name, "marketOnly": "true", "sortBy": "price", "sortOrder": "asc", "page": 1, "limit": 40}
        if model:
            params["models"] = model
        try:
            async with httpx.AsyncClient(timeout=20) as c:
                r = await c.get("https://server.peek.tg/api/nft/gifts/search", params=params,
                                headers={"Origin": "https://peek.tg", "Referer": "https://peek.tg/", "User-Agent": "Mozilla/5.0"})
            r.raise_for_status()
            data = r.json()
        except Exception as e:
            logging.warning("live %s/%s: %s", gift, model, e)
            pp = (collectors.PORTALS["model"].get((gift, model)) if model else None) or collectors.PORTALS["gift"].get(gift)
            mkp = {"portals": pp} if pp and collectors.portals_fresh() else {}  # живая цена маркета из партнёрского API
            v = hit["v"] if hit and hit["v"].get("ok") else {"markets": mkp, "items": [], "total": 0, "ok": False}
            _live_cache[key] = {"t": time.time() - LIVE_TTL + 120, "v": v}  # при отказе не повторяем запрос 2 минуты
            return v
        mk, items = {}, []
        for x in data.get("results", []):
            mp = x.get("market") or {}
            if mp.get("asset") not in (None, "TON") or not isinstance(mp.get("price"), (int, float)):
                continue
            mk[mp["market"]] = min(mk.get(mp["market"], 1e18), float(mp["price"]))
            items.append({"market": mp["market"], "price": float(mp["price"]), "number": x.get("giftNumber"),
                          "model": x.get("model"), "pattern": x.get("pattern"), "backdrop": x.get("backdrop"),
                          "url": f"https://t.me/nft/{name}-{x.get('giftNumber')}"})
        v = {"markets": mk, "items": items[:8], "total": (data.get("pagination") or {}).get("totalItems", len(items)), "ok": True}
        if len(_live_cache) > 500:
            _live_cache.clear()
        _live_cache[key] = {"t": time.time(), "v": v}
        return v


# ---- пользователи: вход по подписанному Telegram initData (проверка HMAC токеном бота) ----
import hashlib
import hmac
import json as _json
import os
from urllib.parse import quote_plus, parse_qsl

from fastapi import Request
from pydantic import BaseModel


def verify_init_data(raw: str) -> int | None:
    """id пользователя из initData, если подпись верна и данные не старше 3 суток."""
    token = os.getenv("BOT_TOKEN", "")
    if not raw or not token:
        return None
    try:
        data = dict(parse_qsl(raw, keep_blank_values=True))
        got = data.pop("hash", "")
        check = chr(10).join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(hmac.new(secret, check.encode(), hashlib.sha256).hexdigest(), got):
            return None
        if time.time() - int(data.get("auth_date", 0)) > 3 * 86400:
            return None
        return int(_json.loads(data["user"])["id"])
    except Exception:
        return None


OWNER_ID = int(os.getenv("OWNER_ID", "7308147004"))
OWNER_QUIET = True  # автоматические уведомления владельцу выключены


async def notify_owner(uid: int, username: str | None, name: str, src: str):
    """Сообщение владельцу бота о новом пользователе (в чат с ботом)."""
    if uid == OWNER_ID:
        return
    who = f"@{username}" if username else (name or str(uid))
    text = f"Новый юзер {who}"
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            if not OWNER_QUIET:
                await c.post(f"https://api.telegram.org/bot{os.getenv('BOT_TOKEN', '')}/sendMessage", json={"chat_id": OWNER_ID, "text": text})
    except Exception as e:
        logging.warning("notify_owner: %s", e)


async def current_user(request: Request) -> int:
    uid = verify_init_data(request.headers.get("x-init-data", ""))
    if uid is None:
        raise HTTPException(401, "telegram auth required")
    lang = "ru"
    try:
        lang = "ru" if str(_json.loads(dict(parse_qsl(request.headers["x-init-data"])).get("user", "{}")).get("language_code", "")).startswith(("ru", "uk", "be", "kk")) else "en"
    except Exception:
        pass
    async with db.connect() as conn:
        is_new = await (await conn.execute("SELECT 1 FROM users WHERE tg_id = ?", (uid,))).fetchone() is None
        await conn.execute("INSERT INTO users (tg_id, first_ts, last_ts, lang) VALUES (?,?,?,?) ON CONFLICT(tg_id) DO UPDATE SET last_ts=excluded.last_ts, lang=excluded.lang",
                           (uid, int(time.time()), int(time.time()), lang))
        await conn.commit()
    if is_new:  # новый пользователь приложения: сообщение владельцу в чат бота
        try:
            u = _json.loads(dict(parse_qsl(request.headers["x-init-data"])).get("user", "{}"))
        except Exception:
            u = {}
        asyncio.create_task(notify_owner(uid, u.get("username"), " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x), "app"))
    return uid


class FavIn(BaseModel):
    kind: str
    gift: str
    model: str = ""


class HoldIn(BaseModel):
    gift: str
    model: str = ""
    qty: float


class SnipeIn(BaseModel):
    gift: str
    model: str = ""
    price: float


class AlertIn(BaseModel):
    gift: str
    model: str = ""
    cond: str
    value: float


LIMITS = {"favs": 300, "portfolio": 100, "alerts": 30, "snipes": 10}


_mine_cache: dict = {}
# Цена с учётом фона: самый дешёвый лот той же модели и с тем же фоном (открытый поиск peek.tg; редко, с общей очередью и паузами)
_bd_price: dict = {}          # (подарок, модель, фон) -> (время, цена или None, если лотов нет)
_bd_state = {"running": False, "cool": 0.0}
BD_TTL = 3 * 3600          # после этого срока цену по фону обновляем
BD_STALE = 5 * 86400       # но пока новая не пришла (или источник закрыт), показываем последнюю известную, а не флор модели


async def fill_bd_prices(keys: list):
    if _bd_state["running"] or time.time() < _bd_state["cool"]:
        return
    _bd_state["running"] = True
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            for gift, model, backdrop in keys:
                params = {"name": re.sub(r"[^A-Za-z]", "", gift), "models": model, "backdrops": backdrop,
                          "marketOnly": "true", "sortBy": "price", "sortOrder": "asc", "page": 1, "limit": 10}
                r = await c.get("https://server.peek.tg/api/nft/gifts/search", params=params,
                                headers={"Origin": "https://peek.tg", "Referer": "https://peek.tg/", "User-Agent": "Mozilla/5.0"})
                if r.status_code in (403, 429) or r.status_code >= 500:
                    _bd_state["cool"] = time.time() + 900  # закрыли или лимит: не трогаем 15 минут
                    return
                price, prices = None, []
                for x in r.json().get("results", []):
                    mp = x.get("market") or {}
                    if mp.get("asset") in (None, "TON") and isinstance(mp.get("price"), (int, float)):
                        prices.append(float(mp["price"]))
                if prices:
                    price = min(prices)
                    floor = (await effective_floors()).get(gift, {}).get(model, (None, None))[0]
                    # одиночный завышенный лот («1000» на модель, которая стоит 4) — не цена; такой лот не берём
                    if floor and price > 3 * floor and len(prices) < 2:
                        price = None
                _bd_price[(gift, model, backdrop)] = (time.time(), price)
                async with db.connect() as conn:
                    await conn.execute("INSERT OR REPLACE INTO bd_prices VALUES (?,?,?,?,?)", (gift, model, backdrop, price, int(time.time())))
                    await conn.commit()
                await asyncio.sleep(2.2)  # лимит peek — 35 запросов в минуту, держим вдвое меньше
    except Exception as e:
        logging.warning("bd prices: %s", e)
        _bd_state["cool"] = time.time() + 300
    finally:
        _bd_state["running"] = False


@app.get("/api/my-gifts")
async def api_my_gifts(request: Request):
    """Подарки из профиля самого пользователя: официальный метод Bot API getUserGifts (без чужих аккаунтов).
    Работает для тех, кто открыл бота; видны только подарки, которые показаны в профиле. Кэш 5 минут."""
    uid = await current_user(request)
    hit = _mine_cache.get(uid)
    if hit and time.time() - hit["t"] < (20 if hit["v"].get("pending") else 300):
        return hit["v"]
    token = os.getenv("BOT_TOKEN", "")
    items, total, offset = [], 0, ""
    async with httpx.AsyncClient(timeout=25) as c:
        for _ in range(6):  # до 600 подарков
            r = (await c.post(f"https://api.telegram.org/bot{token}/getUserGifts",
                              json={"user_id": uid, "limit": 100, "offset": offset, "exclude_unique": False})).json()
            if not r.get("ok"):
                logging.warning("getUserGifts: %s", r.get("description"))
                break
            res = r["result"]
            total = res.get("total_count", total)
            for x in res.get("gifts", []):
                if x.get("type") != "unique":
                    continue
                g = x["gift"]
                items.append({"gift": g.get("base_name"), "number": g.get("number"), "slug": g.get("name"),
                              "model": (g.get("model") or {}).get("name"), "model_r": (g.get("model") or {}).get("rarity_per_mille"),
                              "backdrop": (g.get("backdrop") or {}).get("name"), "backdrop_r": (g.get("backdrop") or {}).get("rarity_per_mille"),
                              "symbol": (g.get("symbol") or {}).get("name")})
            offset = res.get("next_offset") or ""
            if not offset:
                break
            await asyncio.sleep(0.2)
    col = {r["name"]: r for r in await q("SELECT name, center, edge FROM backdrops")}
    for it in items:  # цвета фона подарка, чтобы показать его так же, как в Telegram
        c = col.get(it["backdrop"])
        it["c1"], it["c2"] = (c["center"], c["edge"]) if c else (None, None)
    now_t = time.time()
    if not _bd_state.get("loaded"):  # после перезапуска сервера поднимаем сохранённые цены, а не считаем заново
        _bd_state["loaded"] = True
        for r in await q("SELECT gift, model, backdrop, price, ts FROM bd_prices WHERE ts > ?", (int(now_t - BD_STALE),)):
            _bd_price.setdefault((r["gift"], r["model"], r["backdrop"]), (r["ts"], r["price"]))
    need = []
    for it in items:
        k = (it["gift"], it["model"], it["backdrop"])
        hit = _bd_price.get(k)
        it["price_exact"] = hit[1] if hit and now_t - hit[0] < BD_STALE else None
        if (not hit or now_t - hit[0] >= BD_TTL) and it["model"] and it["backdrop"] and k not in need:
            need.append(k)
    if need:
        asyncio.create_task(fill_bd_prices(need))
    v = {"total": total, "items": items, "pending": len(need)}
    _mine_cache[uid] = {"t": time.time(), "v": v}
    return v


# ---- «Поделиться»: карточка-картинка и готовое сообщение (Bot API savePreparedInlineMessage + Mini App shareMessage) ----
_FONT_B = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
_FONT_R = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def _font(path: str, size: int):
    from PIL import ImageFont
    try:
        return ImageFont.truetype(path, size)
    except OSError:
        try:
            return ImageFont.truetype("arial.ttf", size)
        except OSError:
            return ImageFont.load_default()


def _fit(draw, text: str, path: str, size: int, width: int):
    while size > 22:
        f = _font(path, size)
        if draw.textlength(text, font=f) <= width:
            return f
        size -= 2
    return _font(path, 22)


def _load_img(kind: str, a: str, b: str = ""):
    p = images.path_for(kind, a, b, False)
    if p.exists():
        try:
            return Image.open(p).convert("RGBA")
        except Exception:
            return None
    return None


def render_card(title: str, sub: str, imgs: list, accent: tuple = (255, 170, 230)) -> bytes:
    """Картинка 1280x720: чёрный фон, розовое свечение, картинки слева, название и цена справа."""
    from PIL import ImageDraw, ImageFilter
    W, H = 1280, 720
    bg = Image.new("RGB", (W, H), (5, 5, 8))
    glow = Image.new("RGB", (W, H), (0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse((-200, -250, 700, 500), fill=(120, 20, 95))
    gd.ellipse((700, 300, 1500, 1000), fill=(70, 25, 120))
    bg = Image.blend(bg, glow.filter(ImageFilter.GaussianBlur(160)), 0.55)
    d = ImageDraw.Draw(bg)
    d.rounded_rectangle((28, 28, W - 28, H - 28), radius=44, outline=(255, 255, 255), width=3)
    imgs = [i for i in imgs if i is not None][:3]
    if imgs:
        if len(imgs) == 1:
            im = imgs[0].resize((420, 420))
            bg.paste(im, (90, 150), im)
        else:
            for k, im in enumerate(imgs):
                im = im.resize((300, 300))
                bg.paste(im, (60 + k * 150, 120 + (k % 2) * 140), im)
    x0 = 560 if len(imgs) == 1 else 620
    tw = W - x0 - 70
    d.text((x0, 230), title, font=_fit(d, title, _FONT_B, 76, tw), fill=(255, 255, 255))
    d.text((x0, 345), sub, font=_fit(d, sub, _FONT_R, 46, tw), fill=accent)
    d.text((x0, 600), "@gift20bot", font=_font(_FONT_B, 34), fill=(190, 190, 200))
    buf = io.BytesIO()
    bg.save(buf, "JPEG", quality=88)
    return buf.getvalue()


def _card_data(kind: str, key: str, lang: str, gifts_list: list, themes_out: list | None):
    """-> (заголовок, подпись, список картинок, deep-link параметр)"""
    ru = lang == "ru"
    if kind == "g":
        g = next((x for x in gifts_list if images.short(x["name"]) == key), None)
        if not g:
            raise HTTPException(404)
        price = f"{g['floor_ton']:,.0f}".replace(",", " ") if (g.get("floor_ton") or 0) >= 100 else f"{(g.get('floor_ton') or 0):g}"
        sub = f"{price} GRAM" + (f"  \u00b7  {int(g['upgraded']):,}".replace(",", " ") if g.get("upgraded") else "")
        return g["name"], sub, [_load_img("g", images.short(g["name"]))], "g_" + key
    if kind == "s":
        t = next((x for x in (themes_out or []) if x["id"] == key), None)
        if not t:
            raise HTTPException(404)
        title = t["title"] if ru else t.get("title_en") or t["title"]
        sub = f"{t['count']} " + ("моделей" if ru else "models") + (f"  \u00b7  {t['floor_ton']:g} GRAM" if t.get("floor_ton") else "")
        ims = [_load_img("m", images.short(s["gift"]), images.mfile(s["model"])) for s in t["samples"]]
        return title, sub, ims, "t_" + key
    raise HTTPException(404)


RANK_NAMES = [("Гой", "Goy"), ("Школотрон", "Newbie"), ("Сигма", "Sigma"), ("Инвестор", "Investor"), ("Кит", "Whale"), ("Павел Дуров", "Pavel Durov")]


def rank_name(v: float, n: int, ru: bool) -> str:
    """Гой — нет NFT; дальше по стоимости коллекции в GRAM: до 10, до 100, до 1000, до 10000, больше."""
    i = 0 if n == 0 else 1 if v < 11 else 2 if v < 101 else 3 if v <= 1000 else 4 if v <= 10000 else 5
    return RANK_NAMES[i][0 if ru else 1]


def _num(v: float) -> str:
    return f"{v:,.0f}".replace(",", " ") if v >= 100 else f"{v:g}"


async def _card_ext(kind: str, key: str, lang: str, period: str = "1d"):
    """Карточки без списка подарков: ранг (r) и дуэль (d) пользователя, рост подарка за сутки (u). -> (заголовок, подпись, картинки, deep-link, цвет подписи)"""
    ru = lang == "ru"
    if kind in ("r", "d"):
        rows = await q("SELECT pf_name, pf_value, pf_count, pf_top FROM users WHERE tg_id = ? AND pf_ts IS NOT NULL", (int(key),)) if key.isdigit() else []
        if not rows:
            raise HTTPException(404)
        v = rows[0]["pf_value"] or 0
        rk, val = rank_name(v, rows[0]["pf_count"] or 0, ru), f"{round(v):,}".replace(",", " ")
        ims = [_load_img("m", images.short(t["gift"]), images.mfile(t["model"])) for t in _json.loads(rows[0]["pf_top"] or "[]")]
        if kind == "r":
            return rows[0]["pf_name"] or ("Коллекционер" if ru else "Collector"), f"{rk} · {val} GRAM", ims, "r_" + key, (255, 170, 230)
        return ("Сможешь больше?" if ru else "Can you beat it?"), f"{val} GRAM · {rk}", ims, "d_" + key, (255, 170, 230)
    g = next((x for x in await gifts() if images.short(x["name"]) == key), None)
    period = period if period in ("1h", "1d", "1w", "1m", "all") else "1d"
    ch = ((g or {}).get("changes") or {}).get(period)
    if g is None or ch is None:
        raise HTTPException(404)
    label = {"1h": ("за час", "1h"), "1d": ("за сутки", "24h"), "1w": ("за неделю", "7d"), "1m": ("за месяц", "30d"), "all": ("за всё время", "all time")}[period][0 if ru else 1]
    sub = f"{ch:+.1f}% {label}  ·  {_num(g.get('floor_ton') or 0)} GRAM".replace("-", "−")
    return g["name"], sub, [_load_img("g", key)], "g_" + key, ((60, 230, 130) if ch >= 0 else (255, 90, 90))


@app.get("/api/top-profiles")
async def api_top_profiles(request: Request):
    """Топ коллекций пользователей по стоимости; владелец и скрывшие себя в списке не показываются."""
    uid = await current_user(request)
    rows = await q("SELECT tg_id, pf_name, pf_user, pf_value, pf_count FROM users WHERE pf_ts IS NOT NULL AND tg_id != ? AND COALESCE(top_hidden, 0) = 0 ORDER BY pf_value DESC LIMIT 15", (OWNER_ID,))
    me = await q("SELECT pf_value, pf_count, COALESCE(top_hidden, 0) AS hidden FROM users WHERE tg_id = ?", (uid,))
    mine = None
    if me and me[0]["pf_value"] is not None and uid != OWNER_ID:
        ahead = (await q("SELECT COUNT(*) AS n FROM users WHERE pf_ts IS NOT NULL AND tg_id != ? AND COALESCE(top_hidden, 0) = 0 AND pf_value > ?", (OWNER_ID, me[0]["pf_value"])))[0]["n"]
        mine = {"pos": ahead + 1, "value": me[0]["pf_value"], "count": me[0]["pf_count"], "hidden": bool(me[0]["hidden"])}
    return {"items": [{"name": disp_name(r["pf_name"] or "", r["pf_user"] or ""), "value": r["pf_value"], "count": r["pf_count"], "me": r["tg_id"] == uid} for r in rows], "me": mine}


class HideIn(BaseModel):
    hidden: bool


@app.post("/api/top-hide")
async def api_top_hide(body: HideIn, request: Request):
    uid = await current_user(request)
    async with db.connect() as conn:
        await conn.execute("UPDATE users SET top_hidden = ? WHERE tg_id = ?", (1 if body.hidden else 0, uid))
        await conn.commit()
    return {"ok": True}


_INVIS = {chr(c) for c in (0x200b, 0x200c, 0x200d, 0x200e, 0x200f, 0x2060, 0xfe0e, 0xfe0f, 0x3164, 0x2800, 0x00a0, 0xfeff)}


def disp_name(name: str, user: str) -> str:
    """Имя для списков: если ника нет или он из невидимых символов — @username."""
    if name and any(not (ch.isspace() or ch in _INVIS) for ch in name):
        return name
    return "@" + user if user else "—"


async def _chat_names(uid: int, token: str):
    async with httpx.AsyncClient(timeout=15) as c:
        ch = ((await c.post(f"https://api.telegram.org/bot{token}/getChat", json={"chat_id": uid})).json().get("result") or {})
    return ch.get("first_name") or "", ch.get("username") or ""


async def _calc_value(uid: int, token: str):
    """Стоимость NFT из профиля пользователя на сервере (getUserGifts): модель по флору, иначе флор подарка. None — профиль недоступен."""
    items, offset = [], ""
    base = f"https://api.telegram.org/bot{token}"
    async with httpx.AsyncClient(timeout=25) as c:
        for _ in range(6):
            r = (await c.post(base + "/getUserGifts", json={"user_id": uid, "limit": 100, "offset": offset, "exclude_unique": False})).json()
            if not r.get("ok"):
                return None
            res = r["result"]
            items += [x["gift"] for x in res.get("gifts", []) if x.get("type") == "unique"]
            offset = res.get("next_offset") or ""
            if not offset:
                break
            await asyncio.sleep(0.2)
        name, uname = "", ""
        try:
            ch = ((await c.post(base + "/getChat", json={"chat_id": uid})).json().get("result") or {})
            name, uname = ch.get("first_name") or "", ch.get("username") or ""
        except Exception:
            pass
    eff, gl = await effective_floors(), {g["name"]: g for g in await gifts()}
    vals = []
    for g in items:
        b, mo = g.get("base_name"), (g.get("model") or {}).get("name")
        price = eff.get(b, {}).get(mo, (None, None))[0] if mo else None
        if price is None:
            price = (gl.get(b) or {}).get("floor_ton")
        vals.append((price or 0, b, mo))
    vals.sort(key=lambda v: -v[0])
    return {"count": len(items), "value": sum(v[0] for v in vals), "name": name, "user": uname, "top": [{"gift": b, "model": mo} for _, b, mo in vals[:3] if mo]}


async def snapshot_loop():
    """Раз в 6 часов досчитывает стоимость коллекции тем, у кого нет свежего снимка (для топа); точнее — когда человек сам открывает приложение."""
    await asyncio.sleep(180)
    while True:
        try:
            token = os.getenv("BOT_TOKEN", "")
            for u in await q("SELECT tg_id FROM users WHERE pf_user IS NULL LIMIT 60"):  # ники тем, у кого их ещё нет (значение сумм не трогаем)
                try:
                    nm, un = await _chat_names(u["tg_id"], token)
                except Exception:
                    nm, un = "", ""
                async with db.connect() as conn:
                    await conn.execute("UPDATE users SET pf_user=?, pf_name=COALESCE(NULLIF(pf_name, ''), NULLIF(?, '')) WHERE tg_id=?", (un, nm, u["tg_id"]))
                    await conn.commit()
                await asyncio.sleep(0.3)
            users = await q("SELECT tg_id FROM users WHERE pf_ts IS NULL OR pf_ts < ? ORDER BY RANDOM() LIMIT 60", (int(time.time()) - 86400,))
            for u in users:
                r = await _calc_value(u["tg_id"], token)
                if r:
                    async with db.connect() as conn:
                        await conn.execute("UPDATE users SET pf_value=?, pf_count=?, pf_top=?, pf_ts=?, pf_name=COALESCE(NULLIF(?, ''), pf_name), pf_user=? WHERE tg_id=?",
                                           (r["value"], r["count"], _json.dumps(r["top"]), int(time.time()), r["name"], r["user"], u["tg_id"]))
                        await conn.commit()
                await asyncio.sleep(1)
        except Exception as e:
            logging.warning("snapshot: %s", e)
        await asyncio.sleep(6 * 3600)


@app.get("/api/friends")
async def api_friends(request: Request):
    """Рефералы пользователя: всего, с NFT, с Premium и билеты. У владельца считаются все, и в том числе пришедшие до запуска (только для показа: в розыгрыше его нет)."""
    uid = await current_user(request)
    since = 0
    base = f"FROM referrals r WHERE r.inviter_id = ? AND r.ts >= {since}"
    has_nft = "(EXISTS (SELECT 1 FROM ref_credits c WHERE c.invited_id = r.invited_id)" + (" OR COALESCE((SELECT pf_count FROM users x WHERE x.tg_id = r.invited_id), 0) > 0)" if uid == OWNER_ID else ")")
    total = (await q("SELECT COUNT(*) AS n " + base, (uid,)))[0]["n"]
    nft = (await q("SELECT COUNT(*) AS n " + base + " AND " + has_nft, (uid,)))[0]["n"]
    prem = (await q("SELECT COUNT(*) AS n " + base + " AND r.premium = 1", (uid,)))[0]["n"]
    chat = (await q("SELECT COUNT(*) AS n " + base + " AND r.in_chat = 1", (uid,)))[0]["n"]
    tickets = total * T_BOT + chat * T_CHAT + prem * T_PRM + nft * T_NFT
    rows = await q(f"SELECT u.pf_name, u.pf_user, u.pf_value, u.pf_count FROM referrals r LEFT JOIN users u ON u.tg_id = r.invited_id WHERE r.inviter_id = ? AND r.ts >= {since} ORDER BY r.ts DESC LIMIT 50", (uid,))
    return {"count": total, "with_nft": nft, "with_premium": prem, "in_chat": chat, "tickets": tickets,
            "items": [{"name": disp_name(r["pf_name"] or "", r["pf_user"] or ""), "value": r["pf_value"] or 0, "count": r["pf_count"] or 0} for r in rows]}


@app.get("/api/race")
async def api_race(request: Request):
    """Топ реферальной гонки по билетам (без владельца)."""
    await current_user(request)
    rows = await q("""SELECT r.inviter_id, COUNT(*) AS n, SUM(r.in_chat) AS chat, SUM(r.premium) AS prm,
            SUM(CASE WHEN EXISTS (SELECT 1 FROM ref_credits c WHERE c.invited_id = r.invited_id) THEN 1 ELSE 0 END) AS nft, u.pf_user, u.pf_name
        FROM referrals r LEFT JOIN users u ON u.tg_id = r.inviter_id WHERE r.inviter_id != ? GROUP BY r.inviter_id""", (OWNER_ID,))
    top = sorted([{"name": disp_name(r["pf_name"] or "", r["pf_user"] or ""), "user": r["pf_user"] or "", "tickets": r["n"] * T_BOT + (r["chat"] or 0) * T_CHAT + (r["prm"] or 0) * T_PRM + (r["nft"] or 0) * T_NFT} for r in rows], key=lambda x: -x["tickets"])[:7]
    return {"top": top, "end": "2026-11-01T16:00:00+03:00"}


REF_STARS = 25  # награда за друга с NFT
T_BOT, T_CHAT, T_PRM, T_NFT = 0, 2, 3, 6  # билеты за друга: зашёл в бота / вступил в чат / Premium / есть NFT
CHAT_ID = "@peeppo_chat"


async def check_chat_members():
    """Раз в 10 минут: кто из приглашённых вступил в чат (нужен бот в чате)."""
    await asyncio.sleep(200)
    while True:
        try:
            token = os.getenv("BOT_TOKEN", "")
            rows = await q("SELECT invited_id FROM referrals WHERE in_chat = 0 AND ts > ? ORDER BY ts DESC LIMIT 120", (int(time.time()) - 30 * 86400,))
            async with httpx.AsyncClient(timeout=15) as c:
                for r in rows:
                    j = (await c.post(f"https://api.telegram.org/bot{token}/getChatMember", json={"chat_id": CHAT_ID, "user_id": r["invited_id"]})).json()
                    st = (j.get("result") or {}).get("status") if j.get("ok") else None
                    if st in ("member", "administrator", "creator", "restricted"):
                        async with db.connect() as conn:
                            await conn.execute("UPDATE referrals SET in_chat = 1 WHERE invited_id = ?", (r["invited_id"],))
                            await conn.commit()
                    await asyncio.sleep(0.3)
        except Exception as e:
            logging.warning("chat members: %s", e)
        await asyncio.sleep(600)
REF_START = 1792915252  # засчитываются только друзья, пришедшие после запуска программы (задним числом не считаем)


async def _user_nft_slugs(uid: int, token: str):
    """Адреса NFT из профиля пользователя (getUserGifts); None — профиль недоступен."""
    out, offset = [], ""
    async with httpx.AsyncClient(timeout=25) as c:
        for _ in range(6):
            r = (await c.post(f"https://api.telegram.org/bot{token}/getUserGifts", json={"user_id": uid, "limit": 100, "offset": offset, "exclude_unique": False})).json()
            if not r.get("ok"):
                return None
            res = r["result"]
            out += [x["gift"].get("name") for x in res.get("gifts", []) if x.get("type") == "unique" and x["gift"].get("name")]
            offset = res.get("next_offset") or ""
            if not offset:
                break
            await asyncio.sleep(0.2)
    return out


async def credit_referrals():
    """Раз в 10 минут проверяет приглашённых: есть ли в профиле NFT, которого ещё нет в зачётах; если есть — +25 TGS пригласившему."""
    await asyncio.sleep(150)
    while True:
        try:
            token = os.getenv("BOT_TOKEN", "")
            rows = await q("""SELECT r.invited_id, r.inviter_id FROM referrals r
                              WHERE r.invited_id != r.inviter_id AND r.ts > ? AND r.ts >= 0 AND NOT EXISTS (SELECT 1 FROM ref_credits c WHERE c.invited_id = r.invited_id)
                              ORDER BY r.ts LIMIT 80""", (int(time.time()) - 30 * 86400,))
            for r in rows:
                slugs = await _user_nft_slugs(r["invited_id"], token)
                await asyncio.sleep(0.4)
                if not slugs:
                    continue
                used = {x["nft_slug"] for x in await q("SELECT nft_slug FROM ref_credits")}
                fresh = next((s for s in slugs if s not in used), None)
                if not fresh:
                    continue
                async with db.connect() as conn:
                    cur = await conn.execute("INSERT OR IGNORE INTO ref_credits (invited_id, inviter_id, nft_slug, stars, ts) VALUES (?,?,?,?,?)",
                                             (r["invited_id"], r["inviter_id"], fresh, REF_STARS, int(time.time())))
                    await conn.commit()
                if cur.rowcount > 0 and token and r["inviter_id"] != OWNER_ID:
                    u = await q("SELECT COALESCE(lang, 'ru') AS lang FROM users WHERE tg_id = ?", (r["inviter_id"],))
                    ru = (u[0]["lang"] if u else "ru") == "ru"
                    try:
                        async with httpx.AsyncClient(timeout=15) as c:
                            await c.post(f"https://api.telegram.org/bot{token}/sendMessage", json={"chat_id": r["inviter_id"], "text": f"Друг с NFT засчитан: +{T_NFT} билетов в розыгрыше. Статистика: /ref" if ru else f"Friend with NFT counted: +{T_NFT} raffle tickets. Stats: /ref"})
                    except Exception:
                        pass
        except Exception as e:
            logging.warning("ref credits: %s", e)
        await asyncio.sleep(600)


class SnapIn(BaseModel):
    value: float
    count: int
    name: str = ""
    username: str = ""
    top: list[dict] = []


@app.post("/api/pf-snapshot")
async def api_pf_snapshot(body: SnapIn, request: Request):
    """Снимок стоимости коллекции пользователя (для ранга и дуэлей): считает приложение, по ценам из нашего же API."""
    uid = await current_user(request)
    if not (0 <= body.value <= 1e9) or not (0 <= body.count <= 5000):
        raise HTTPException(400, "bad request")
    top = [{"gift": str(t.get("gift", ""))[:80], "model": str(t.get("model", ""))[:120]} for t in body.top[:3]]
    async with db.connect() as conn:
        await conn.execute("UPDATE users SET pf_value=?, pf_count=?, pf_name=?, pf_top=?, pf_ts=?, pf_user=? WHERE tg_id=?",
                           (body.value, body.count, body.name[:40], _json.dumps(top), int(time.time()), body.username[:40], uid))
        await conn.commit()
    return {"ok": True}


@app.get("/api/duel/{uid}")
async def api_duel(uid: int, request: Request):
    await current_user(request)
    r = await q("SELECT pf_name, pf_user, pf_value, pf_count FROM users WHERE tg_id = ? AND pf_ts IS NOT NULL", (uid,))
    if not r:
        raise HTTPException(404)
    return {"name": disp_name(r[0]["pf_name"] or "", r[0]["pf_user"] or ""), "value": r[0]["pf_value"] or 0, "count": r[0]["pf_count"] or 0}


@app.get("/card/{kind}/{key}.jpg")
async def share_card(kind: str, key: str, lang: str = "ru", p: str = "1d"):
    """Публичная картинка-карточка (её забирает сам Telegram)."""
    if not re.fullmatch(r"[a-z0-9_\-]{1,64}", key) or kind not in ("g", "s", "r", "d", "u"):
        raise HTTPException(404)
    if kind in ("r", "d", "u"):
        title, sub, ims, _, accent = await _card_ext(kind, key, "en" if lang == "en" else "ru", p)
        return Response(render_card(title, sub, ims, accent), media_type="image/jpeg", headers={"Cache-Control": "public, max-age=120"})
    gl = await gifts() if kind == "g" else []
    th = (await api_themes()) if kind == "s" else None
    title, sub, ims, _ = _card_data(kind, key, "en" if lang == "en" else "ru", gl, th)
    return Response(render_card(title, sub, ims), media_type="image/jpeg", headers={"Cache-Control": "public, max-age=600"})


class ShareIn(BaseModel):
    kind: str
    key: str
    lang: str = "ru"
    period: str = "1d"


@app.post("/api/share-prepare")
async def api_share_prepare(body: ShareIn, request: Request):
    """Готовое сообщение для окна «поделиться» внутри Telegram: картинка, название, цена и кнопка «Открыть»."""
    uid = await current_user(request)
    if body.kind not in ("g", "s", "r", "d", "u") or not re.fullmatch(r"[a-z0-9_\-]{1,64}", body.key):
        raise HTTPException(400, "bad request")
    token = os.getenv("BOT_TOKEN", "")
    base = os.getenv("WEBAPP_URL", "https://gifts.zabeyda.lol").rstrip("/")
    lang = "en" if body.lang == "en" else "ru"
    if body.kind in ("r", "d", "u"):
        if body.kind != "u" and body.key != str(uid):
            raise HTTPException(403, "own profile only")
        title, sub, _, start, _a = await _card_ext(body.kind, body.key, lang, body.period)
    else:
        gl = await gifts() if body.kind == "g" else []
        th = (await api_themes()) if body.kind == "s" else None
        title, sub, _, start = _card_data(body.kind, body.key, lang, gl, th)
    result = {"type": "photo", "id": hashlib.sha1(f"{body.kind}{body.key}{lang}".encode()).hexdigest()[:24],
              "photo_url": f"{base}/card/{body.kind}/{body.key}.jpg?lang={lang}&p={body.period}&v={int(time.time())}", "thumbnail_url": f"{base}/card/{body.kind}/{body.key}.jpg?lang={lang}&p={body.period}&v={int(time.time())}",
              "photo_width": 1280, "photo_height": 720, "title": title, "description": sub,
              "caption": f"{title}\n{sub}",
              "reply_markup": {"inline_keyboard": [[{"text": (("Принять вызов" if lang == "ru" else "Accept") if body.kind == "d" else "Open"), "url": f"https://t.me/gift20bot?start={start if start[:2] in ('d_', 'r_') else start + '-r' + str(uid)}"}]]}}
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(f"https://api.telegram.org/bot{token}/savePreparedInlineMessage",
                         json={"user_id": uid, "result": result, "allow_user_chats": True, "allow_bot_chats": False,
                               "allow_group_chats": True, "allow_channel_chats": True})
    j = r.json()
    if not j.get("ok"):
        logging.warning("savePreparedInlineMessage: %s", j.get("description"))
        raise HTTPException(502, "telegram error")
    return {"id": j["result"]["id"]}


@app.get("/api/donations")
async def api_donations(limit: int = 100):
    """История донатов: кто, сколько и когда (Stars, GRAM, USDT)."""
    rows = await q("SELECT ts, kind, who, amount, msg FROM donations ORDER BY ts DESC LIMIT ?", (max(1, min(limit, 300)),))
    tot = await q("SELECT kind, SUM(amount) AS s, COUNT(*) AS n FROM donations GROUP BY kind")
    return {"items": rows, "totals": {r["kind"]: {"sum": r["s"], "n": r["n"]} for r in tot}}


@app.get("/api/me")
async def api_me(request: Request):
    uid = await current_user(request)
    return {
        "favs": await q("SELECT kind, gift, model FROM favs WHERE tg_id = ? ORDER BY ts DESC", (uid,)),
        "portfolio": await q("SELECT gift, model, qty FROM portfolio WHERE tg_id = ?", (uid,)),
        "alerts": await q("SELECT id, gift, model, cond, value, active FROM alerts WHERE tg_id = ? ORDER BY id DESC", (uid,)),
        "snipes": await q("SELECT id, gift, model, max_price, active, hits FROM snipes WHERE tg_id = ? ORDER BY id DESC", (uid,)),
        "admin": uid == OWNER_ID,  # снайпер доступен только владельцу
    }


@app.post("/api/fav")
async def api_fav(body: FavIn, request: Request):
    uid = await current_user(request)
    if body.kind not in ("gift", "model", "set") or len(body.gift) > 80 or len(body.model) > 120:
        raise HTTPException(400, "bad request")
    async with db.connect() as conn:
        cur = await conn.execute("DELETE FROM favs WHERE tg_id=? AND kind=? AND gift=? AND model=?", (uid, body.kind, body.gift, body.model))
        on = cur.rowcount == 0
        if on:
            n = (await (await conn.execute("SELECT COUNT(*) FROM favs WHERE tg_id=?", (uid,))).fetchone())[0]
            if n >= LIMITS["favs"]:
                raise HTTPException(400, "limit")
            await conn.execute("INSERT INTO favs VALUES (?,?,?,?,?)", (uid, body.kind, body.gift, body.model, int(time.time())))
        await conn.commit()
    return {"on": on}


@app.post("/api/portfolio")
async def api_portfolio(body: HoldIn, request: Request):
    uid = await current_user(request)
    if len(body.gift) > 80 or len(body.model) > 120 or not (0 <= body.qty <= 1e7):
        raise HTTPException(400, "bad request")
    async with db.connect() as conn:
        if body.qty == 0:
            await conn.execute("DELETE FROM portfolio WHERE tg_id=? AND gift=? AND model=?", (uid, body.gift, body.model))
        else:
            n = (await (await conn.execute("SELECT COUNT(*) FROM portfolio WHERE tg_id=?", (uid,))).fetchone())[0]
            if n >= LIMITS["portfolio"]:
                raise HTTPException(400, "limit")
            await conn.execute("INSERT INTO portfolio VALUES (?,?,?,?) ON CONFLICT(tg_id,gift,model) DO UPDATE SET qty=excluded.qty",
                               (uid, body.gift, body.model, body.qty))
        await conn.commit()
    return {"ok": True}


@app.post("/api/alerts")
async def api_alert_add(body: AlertIn, request: Request):
    uid = await current_user(request)
    if body.cond not in ("below", "above", "change") or len(body.gift) > 80 or len(body.model) > 120 or not (0 < body.value < 1e9):
        raise HTTPException(400, "bad request")
    async with db.connect() as conn:
        n = (await (await conn.execute("SELECT COUNT(*) FROM alerts WHERE tg_id=?", (uid,))).fetchone())[0]
        if n >= LIMITS["alerts"]:
            raise HTTPException(400, "limit")
        cur = await conn.execute("INSERT INTO alerts (tg_id, gift, model, cond, value) VALUES (?,?,?,?,?)", (uid, body.gift, body.model, body.cond, body.value))
        await conn.commit()
    return {"id": cur.lastrowid}


@app.delete("/api/alerts/{aid}")
async def api_alert_del(aid: int, request: Request):
    uid = await current_user(request)
    async with db.connect() as conn:
        await conn.execute("DELETE FROM alerts WHERE id=? AND tg_id=?", (aid, uid))
        await conn.commit()
    return {"ok": True}


@app.post("/api/snipes")
async def api_snipe_add(body: SnipeIn, request: Request):
    uid = await current_user(request)
    if uid != OWNER_ID:
        raise HTTPException(403, "admin only")
    if len(body.gift) > 80 or len(body.model) > 120 or not (0 < body.price < 1e7):
        raise HTTPException(400, "bad request")
    if not await q("SELECT 1 FROM gifts WHERE name = ? AND upgradable = 1", (body.gift,)):
        raise HTTPException(400, "bad gift")
    if body.model and not await q("SELECT 1 FROM models WHERE gift = ? AND name = ?", (body.gift, body.model)):
        raise HTTPException(400, "bad model")
    async with db.connect() as conn:
        n = (await (await conn.execute("SELECT COUNT(*) FROM snipes WHERE tg_id=?", (uid,))).fetchone())[0]
        if n >= LIMITS["snipes"]:
            raise HTTPException(400, "limit")
        cur = await conn.execute("INSERT INTO snipes (tg_id, gift, model, max_price, created) VALUES (?,?,?,?,?)", (uid, body.gift, body.model, body.price, int(time.time())))
        await conn.commit()
    _snipe_state["t"] = 0.0  # список для цикла обновится сразу
    return {"id": cur.lastrowid}


@app.put("/api/snipes/{sid}")
async def api_snipe_edit(sid: int, body: SnipeIn, request: Request):
    uid = await current_user(request)
    if uid != OWNER_ID:
        raise HTTPException(403, "admin only")
    if len(body.gift) > 80 or len(body.model) > 120 or not (0 < body.price < 1e7):
        raise HTTPException(400, "bad request")
    if not await q("SELECT 1 FROM gifts WHERE name = ? AND upgradable = 1", (body.gift,)):
        raise HTTPException(400, "bad gift")
    if body.model and not await q("SELECT 1 FROM models WHERE gift = ? AND name = ?", (body.gift, body.model)):
        raise HTTPException(400, "bad model")
    async with db.connect() as conn:
        await conn.execute("UPDATE snipes SET gift=?, model=?, max_price=?, active=1, created=? WHERE id=? AND tg_id=?", (body.gift, body.model, body.price, int(time.time()), sid, uid))
        await conn.execute("DELETE FROM snipe_hits WHERE snipe_id=?", (sid,))
        await conn.commit()
    _snipe_state["t"] = 0.0
    return {"ok": True}


@app.delete("/api/snipes/{sid}")
async def api_snipe_del(sid: int, request: Request):
    uid = await current_user(request)
    async with db.connect() as conn:
        await conn.execute("DELETE FROM snipes WHERE id=? AND tg_id=?", (sid, uid))
        await conn.commit()
    _snipe_state["t"] = 0.0
    return {"ok": True}


_snipe_state: dict = {"t": 0.0, "rows": [], "names": {}, "seen": {}, "first": True}
PORTALS_GIFT_LINK = "https://t.me/portals/market?startapp=gift_{id}_k388eg"


def _nkey(x: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (x or "").lower().replace("\u2019", "'"))


async def _snipe_notify(c: httpx.AsyncClient, token: str, sn: dict, gift: str, model: str, num, price: float, nft_id: str) -> int:
    ru = sn["lang"] == "ru"
    what = f"{model} · {gift}" if model else gift
    num_s = f" #{num}" if num else ""
    text = (f"Снайпер: {what}{num_s} за {price:g} GRAM\nТвой лимит {sn['max_price']:g}" if ru else f"Sniper: {what}{num_s} for {price:g} GRAM\nYour limit {sn['max_price']:g}")
    r = await c.post(f"https://api.telegram.org/bot{token}/sendMessage", json={
        "chat_id": sn["tg_id"], "text": text,
        "reply_markup": {"inline_keyboard": [[{"text": "Купить на Portals" if ru else "Buy on Portals", "url": PORTALS_GIFT_LINK.format(id=nft_id)}]]}})
    return r.status_code


def _iso_ts(x: str) -> float:
    try:
        return calendar.timegm(time.strptime((x or "")[:19], "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return 0.0


async def _snipe_event(c, token: str, a: dict, only_new: bool) -> None:
    """Одно событие ленты (новый лот или снижение цены): сообщение каждому снайперу, которому он подходит."""
    st = _snipe_state
    nft = a.get("nft") or {}
    try:
        price = float(nft.get("price") or a.get("amount"))
    except (TypeError, ValueError):
        return
    if nft.get("status") not in (None, "listed") or not nft.get("id"):
        return
    gift = st["names"].get(_nkey(nft.get("name")))
    if not gift:
        return
    model = next((x.get("value") for x in nft.get("attributes") or [] if x.get("type") == "model"), "") or ""
    ev_ts = _iso_ts(a.get("created_at"))
    done_users = set()
    for sn in st["rows"]:
        if sn["gift"] != gift or sn["tg_id"] in done_users or price > sn["max_price"]:
            continue
        if sn["model"] and _nkey(sn["model"]) != _nkey(model):
            continue
        if ev_ts and ev_ts < sn["created"] - 5:  # лоты, появившиеся до создания снайпера, не считаем
            continue
        prev = await q("SELECT price FROM snipe_hits WHERE snipe_id = ? AND nft_id = ?", (sn["id"], nft["id"]))
        if prev and prev[0]["price"] <= price:
            continue
        done_users.add(sn["tg_id"])
        code = await _snipe_notify(c, token, sn, gift, model, nft.get("external_collection_number"), price, nft["id"])
        async with db.connect() as conn:
            await conn.execute("INSERT OR REPLACE INTO snipe_hits VALUES (?,?,?,?)", (sn["id"], nft["id"], price, int(time.time())))
            await conn.execute("UPDATE snipes SET hits = hits + 1, active = ? WHERE id = ?", (0 if code == 403 else 1, sn["id"]))  # заблокировавшему бота больше не пишем
            await conn.commit()
        if code == 403:
            st["t"] = 0.0
        logging.info("snipe: %s -> %s code %s", sn["id"], nft["id"], code)
        await asyncio.sleep(0.05)


async def snipe_loop():
    """Снайпер. Каждые ~6 секунд читаем ленту новых лотов маркета (там ~2 лота в секунду, страница даёт 20 событий);
    раз в минуту отдельно проверяем коллекции/модели, на которые стоят снайперы: так ловим и снижения цены."""
    await asyncio.sleep(90)
    st = _snipe_state
    st.setdefault("cid", {})
    st.setdefault("cid_t", 0.0)
    st.setdefault("grp_t", 0.0)
    async with httpx.AsyncClient(timeout=30) as c:
        while True:
            try:
                token = os.getenv("BOT_TOKEN", "")
                if time.time() - st["t"] > 30:  # активные снайперы и названия коллекций обновляем раз в 30 секунд
                    st["rows"] = await q("SELECT s.*, COALESCE(u.lang, 'ru') AS lang FROM snipes s LEFT JOIN users u ON u.tg_id = s.tg_id WHERE s.active = 1")
                    st["names"] = {_nkey(r["name"]): r["name"] for r in await q("SELECT name FROM gifts WHERE upgradable = 1")}
                    st["t"] = time.time()
                if st["rows"] and token and os.getenv("PORTALS_KEY"):
                    new = []
                    for page in range(4):  # лента новых лотов
                        r = await collectors.portals_get(c, "/market/actions/", {"action_types": ["listing"], "limit": 20, "offset": page * 20})
                        if r is None or r.status_code != 200:
                            break
                        acts = r.json().get("actions") or []
                        fresh = []
                        for a in acts:
                            k = ((a.get("nft") or {}).get("id"), a.get("type"), a.get("created_at"))
                            if k in st["seen"]:
                                continue
                            st["seen"][k] = 1
                            fresh.append(a)
                        new += fresh
                        if len(fresh) < len(acts) or len(acts) < 20:  # дошли до уже виденных событий
                            break
                    if len(st["seen"]) > 6000:
                        for k in list(st["seen"])[:2000]:
                            st["seen"].pop(k, None)
                    if st["first"]:  # после запуска только запоминаем ленту, чтобы не слать старое
                        st["first"] = False
                        new = []
                    for a in new:
                        await _snipe_event(c, token, a, True)
                    if time.time() - st["grp_t"] > 60:  # отдельная проверка по коллекциям и моделям: снижения цены и пропущенные лоты
                        st["grp_t"] = time.time()
                        if time.time() - st["cid_t"] > 1800 or not st["cid"]:
                            r = await collectors.portals_get(c, "/collections/preview")
                            if r is not None and r.status_code == 200:
                                st["cid"] = {_nkey(x["name"]): x["id"] for x in r.json().get("collections") or []}
                                st["cid_t"] = time.time()
                        groups: dict = {}
                        for sn in st["rows"]:
                            g = groups.setdefault((sn["gift"], sn["model"]), 0.0)
                            groups[(sn["gift"], sn["model"])] = max(g, sn["max_price"])
                        for (gift, model), mx in list(groups.items())[:20]:
                            cid = st["cid"].get(_nkey(gift))
                            if not cid:
                                continue
                            params = {"collection_id": cid, "action_types": ["listing", "price_update"], "limit": 20, "max_price": f"{mx:g}"}
                            if model:
                                params["filter_by_models"] = [model]
                            r = await collectors.portals_get(c, "/market/actions/", params)
                            if r is not None and r.status_code == 200:
                                for a in r.json().get("actions") or []:
                                    await _snipe_event(c, token, a, False)
            except Exception as e:
                logging.warning("snipe: %s", e)
            await asyncio.sleep(6)


def alert_hit(cond: str, value: float, price: float | None, change: float | None) -> bool:
    if cond == "below":
        return price is not None and price < value
    if cond == "above":
        return price is not None and price > value
    return change is not None and abs(change) >= value


async def alerts_loop():
    """Раз в 2 минуты проверяет уведомления и отправляет сообщения через Bot API. below/above срабатывают один раз, change — не чаще раза в сутки."""
    await asyncio.sleep(60)
    while True:
        try:
            token = os.getenv("BOT_TOKEN", "")
            rows = await q("SELECT a.*, COALESCE(u.lang, 'ru') AS lang FROM alerts a LEFT JOIN users u ON u.tg_id = a.tg_id WHERE a.active = 1")
            if rows and token:
                g_by = {g["name"]: g for g in await gifts()}
                eff, mch = await effective_floors(), await model_changes()
                async with httpx.AsyncClient(timeout=20) as c:
                    for a in rows:
                        if a["tg_id"] == OWNER_ID and OWNER_QUIET:
                            continue
                        if a["cond"] == "change" and time.time() - a["last_fire"] < 86400:
                            continue
                        g = g_by.get(a["gift"])
                        if a["model"]:
                            price = eff.get(a["gift"], {}).get(a["model"], (None, None))[0]
                            change = (mch.get((a["gift"], a["model"])) or {}).get("1d")
                        else:
                            price, change = (g or {}).get("floor_ton"), ((g or {}).get("changes") or {}).get("1d")
                        if not alert_hit(a["cond"], a["value"], price, change):
                            continue
                        name = f"{a['model']} · {a['gift']}" if a["model"] else a["gift"]
                        ru = a["lang"] == "ru"
                        if a["cond"] == "change":
                            text = (f"{name}: изменение за сутки {change:+.2f}% (порог {a['value']:g}%). Цена {price:g} GRAM" if ru else f"{name}: 24h change {change:+.2f}% (threshold {a['value']:g}%). Price {price:g} GRAM")
                        else:
                            sign = ("ниже" if a["cond"] == "below" else "выше") if ru else ("below" if a["cond"] == "below" else "above")
                            text = f"{name}: {price:g} GRAM — {sign} {a['value']:g}" if ru else f"{name}: {price:g} GRAM — {sign} {a['value']:g}"
                        url = os.getenv("WEBAPP_URL", "https://gifts.zabeyda.lol") + ("?s=g_" + re.sub(r"[^a-z ]", "", a["gift"].lower()).strip().replace(" ", "_"))
                        r = await c.post(f"https://api.telegram.org/bot{token}/sendMessage", json={
                            "chat_id": a["tg_id"], "text": text,
                            "reply_markup": {"inline_keyboard": [[{"text": "Open", "web_app": {"url": url}}]]}})
                        async with db.connect() as conn:  # при любом исходе не повторяем: заблокировавшему бота не пишем снова
                            await conn.execute("UPDATE alerts SET last_fire = ?, active = ? WHERE id = ?", (int(time.time()), 1 if a["cond"] == "change" and r.status_code == 200 else 0, a["id"]))
                            await conn.commit()
                        await asyncio.sleep(0.1)
        except Exception as e:
            logging.warning("alerts: %s", e)
        await asyncio.sleep(120)


SHARE_URL = "https://t.me/share/url?url=https%3A//t.me/gift20bot&text=" + "%D0%92%D1%81%D1%91%20%D0%BF%D1%80%D0%BE%20Telegram%20Gifts%20%D0%B2%20%D0%BE%D0%B4%D0%BD%D0%BE%D0%B9%20%D0%B0%D0%BF%D0%BA%D0%B5"


def _kb(url: str, ru: bool) -> dict:
    """Кнопки под сообщением бота: Open и Чат в первом ряду, внизу Поделиться."""
    return {"inline_keyboard": [[{"text": "Open", "web_app": {"url": url}}, {"text": "Chat", "url": "https://t.me/peeppo_chat"}],
                                [{"text": "Поделиться" if ru else "Share", "url": SHARE_URL}]]}


def _fmt_price(p: float) -> str:
    return f"{p:,.0f}".replace(",", " ") if p >= 100 else f"{p:.2f}".rstrip("0").rstrip(".")


async def build_digest(uid: int, ru: bool, g_by: dict, eff: dict, mch: dict, idx: dict) -> str | None:
    """Короткая сводка по избранному пользователя: изменение за сутки, самые заметные сверху."""
    favs = await q("SELECT kind, gift, model FROM favs WHERE tg_id = ?", (uid,))
    items = []  # (изменение %, подпись)
    for f in favs:
        if f["kind"] == "gift":
            g = g_by.get(f["gift"])
            if g and g.get("floor_ton"):
                items.append(((g.get("changes") or {}).get("1d"), f["gift"], g["floor_ton"]))
        elif f["kind"] == "model":
            price = eff.get(f["gift"], {}).get(f["model"], (None, None))[0]
            if price:
                items.append(((mch.get((f["gift"], f["model"])) or {}).get("1d"), f"{f['model']} ({f['gift']})", price))
        else:
            ms = idx.get(f["gift"], [])
            ch = sorted(c for c in ((mch.get((x["gift"], x["name"])) or {}).get("1d") for x in ms) if c is not None)
            prices = [eff[x["gift"]][x["name"]][0] for x in ms if x["name"] in eff.get(x["gift"], {})]
            if ch and prices:
                title = themes.TITLES_EN.get(f["gift"]) if not ru else themes.TITLES.get(f["gift"])
                items.append((ch[len(ch) // 2], (title or f["gift"]) + (" (сэт)" if ru else " (set)"), -min(prices)))
    items = [i for i in items if i[0] is not None]
    if not items:
        return None
    items.sort(key=lambda i: -abs(i[0]))
    def _row(c, name, p):  # название, под ним изменение и цена; у сэта цена «от»
        pct = f"{c:+.1f}%".replace("-", "\u2212") if c else "0.0%"
        price = ("от " if p < 0 else "") + _fmt_price(abs(p)) + " GRAM"
        return f"{name}\n{pct} \u00b7 {price}"
    lines = [_row(c, name, p) for c, name, p in items[:10]]
    if len(items) > 10:
        lines.append(f"... +{len(items) - 10}")
    head = "Избранное за сутки" if ru else "Favorites, last 24h"
    tail = "Отключить: /digest" if ru else "Turn off: /digest"
    return head + "\n\n" + "\n\n".join(lines) + "\n\n" + tail


async def digest_loop():
    """Каждый день в 18:00 по Москве отправляет сводку по избранному тем, у кого она включена."""
    tz = timezone(timedelta(hours=3))
    while True:
        now = datetime.now(tz)
        nxt = now.replace(hour=18, minute=0, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(days=1)
        await asyncio.sleep((nxt - now).total_seconds())
        try:
            token = os.getenv("BOT_TOKEN", "")
            users = await q("SELECT DISTINCT f.tg_id, COALESCE(u.lang, 'ru') AS lang FROM favs f JOIN users u ON u.tg_id = f.tg_id WHERE u.digest = 1 AND f.tg_id != 7308147004")
            if not (users and token):
                continue
            g_by = {g["name"]: g for g in await gifts()}
            eff, mch, idx = await effective_floors(), await model_changes(), await theme_members()
            async with httpx.AsyncClient(timeout=20) as c:
                for u in users:
                    text = await build_digest(u["tg_id"], u["lang"] == "ru", g_by, eff, mch, idx)
                    if not text:
                        continue
                    r = await c.post(f"https://api.telegram.org/bot{token}/sendMessage", json={
                        "chat_id": u["tg_id"], "text": text,
                        "reply_markup": _kb(os.getenv("WEBAPP_URL", "https://gifts.zabeyda.lol"), u["lang"] == "ru")})
                    if r.status_code in (400, 403):  # заблокировал бота: больше не пишем
                        async with db.connect() as conn:
                            await conn.execute("UPDATE users SET digest = 0 WHERE tg_id = ?", (u["tg_id"],))
                            await conn.commit()
                    await asyncio.sleep(0.1)
        except Exception as e:
            logging.warning("digest: %s", e)


def _u16(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


async def gift_announce_parts(c: httpx.AsyncClient, name: str, ru: bool):
    """Короткое объявление о новом улучшении: название, число моделей и три самые редкие. -> (текст, entities, текст)"""
    models = []
    try:
        models = (await c.get(f"https://api.changes.tg/models/{quote_plus(name)}", params={"sorted": ""})).json()
    except Exception:
        pass
    models = [x for x in models if isinstance(x, dict) and x.get("rarityPermille") is not None]
    nl = chr(10)
    lines = [("Новое улучшение: " if ru else "New upgrade: ") + name]
    if models:
        rare = ", ".join(x["name"] for x in models[:3])
        lines.append((f"Моделей: {len(models)} · редкие: {rare}" if ru else f"Models: {len(models)} · rarest: {rare}"))
    text = nl.join(lines)[:1024]
    return text, [], text


async def send_gift_announce(c: httpx.AsyncClient, token: str, uid, ru: bool, name: str, parts, photo: bytes | None, url: str, group: bool = False) -> int:
    """Отправляет объявление: картинка + короткая подпись. В группе кнопка-ссылка на бота (web_app там запрещён)."""
    caption = parts[0]
    kb = {"inline_keyboard": [[{"text": "Open", "url": "https://t.me/gift20bot?start=" + url}]]} if group else _kb(url, ru)
    api = f"https://api.telegram.org/bot{token}"
    if photo:
        r = await c.post(api + "/sendPhoto", data={"chat_id": str(uid), "caption": caption, "reply_markup": _json.dumps(kb)}, files={"photo": ("gift.webp", photo, "image/webp")})
    else:
        r = await c.post(api + "/sendMessage", json={"chat_id": uid, "text": caption, "reply_markup": kb})
    return r.status_code


CHAT_TARGET = "@peeppo_chat"


async def _broadcast_gift(c, token: str, caption_ru: str, caption_en: str, photo, slug: str):
    """Одно сообщение в чат и всем, у кого включены сообщения бота (/digest)."""
    base = os.getenv("WEBAPP_URL", "https://gifts.zabeyda.lol")
    param = ("g_" + slug) if slug else ""
    try:  # в чат: короткое сообщение с картинкой
        await send_gift_announce(c, token, CHAT_TARGET, True, "", (caption_ru, [], caption_ru), photo, param, group=True)
    except Exception:
        pass
    users = await q("SELECT tg_id, COALESCE(lang, 'ru') AS lang FROM users WHERE digest = 1 AND tg_id != ?", (OWNER_ID,))
    for u in users:
        ru = u["lang"] == "ru"
        code = await send_gift_announce(c, token, u["tg_id"], ru, "", (caption_ru if ru else caption_en, [], ""), photo, base + ("?s=" + param if param else ""))
        if code == 403:  # заблокировал бота: больше не пишем
            async with db.connect() as conn:
                await conn.execute("UPDATE users SET digest = 0 WHERE tg_id = ?", (u["tg_id"],))
                await conn.commit()
        await asyncio.sleep(0.06)


async def new_gifts_loop():
    """Раз в 10 минут: новое улучшение подарка и новый подарок в Telegram -> короткое сообщение в чат и в бот."""
    await asyncio.sleep(120)
    while True:
        try:
            token = os.getenv("BOT_TOKEN", "")
            # 1) новые улучшаемые коллекции
            names = [g["name"] for g in await gifts()]
            seen = {r["name"] for r in await q("SELECT name FROM seen_gifts")}
            new = [n for n in names if n not in seen]
            if new:
                async with db.connect() as conn:
                    await conn.executemany("INSERT OR IGNORE INTO seen_gifts (name, ts) VALUES (?, ?)", [(n, int(time.time())) for n in new])
                    await conn.commit()
            if new and seen and len(new) <= 5:  # первый запуск и сбои каталога (сразу много «новых») не объявляем
                async with httpx.AsyncClient(timeout=30) as c:
                    for n in new:
                        ru, en = await gift_announce_parts(c, n, True), await gift_announce_parts(c, n, False)
                        path = await images.ensure(c, "g", images.short(n), "", True, names=(n, ""))
                        await _broadcast_gift(c, token, ru[0], en[0], path.read_bytes() if path else None, images.short(n))
            # 2) новые подарки (ещё без улучшения): по списку id всех подарков
            async with httpx.AsyncClient(timeout=30) as c:
                dates = (await c.get("https://api.changes.tg/dates")).json()
                if isinstance(dates, list) and len(dates) > 50:
                    known = {r["id"] for r in await q("SELECT id FROM seen_gift_ids")}
                    fresh = [x for x in dates if x.get("id") and x["id"] not in known]
                    if fresh:
                        async with db.connect() as conn:
                            await conn.executemany("INSERT OR IGNORE INTO seen_gift_ids (id, ts) VALUES (?, ?)", [(x["id"], int(time.time())) for x in fresh])
                            await conn.commit()
                    if fresh and known and len(fresh) <= 3:
                        for x in fresh:
                            if x.get("upgradable"):  # улучшаемые уже объявлены выше
                                continue
                            r = await c.get(f"https://api.changes.tg/original/{x['id']}.png")
                            photo = r.content if r.status_code == 200 else None
                            await _broadcast_gift(c, token, "Вышел новый подарок в Telegram", "A new gift is out in Telegram", photo, "")
        except Exception as e:
            logging.warning("new gifts: %s", e)
        await asyncio.sleep(600)


class StarsIn(BaseModel):
    amount: int
    message: str = ""


_donate_state = {"last": 0.0}


@app.post("/api/donate/stars")
async def api_donate_stars(body: StarsIn):
    """Ссылка на счёт в Telegram Stars для доната (любая сумма 1–10000)."""
    token = os.getenv("BOT_TOKEN", "")
    if not token or not (25 <= body.amount <= 10000):
        raise HTTPException(400, "bad amount")
    if time.time() - _donate_state["last"] < 0.3:  # не чаще ~3 в секунду на всех
        raise HTTPException(429, "slow down")
    _donate_state["last"] = time.time()
    msg = re.sub(r"[\x00-\x1f\x7f]", " ", body.message or "").strip()[:50]
    if modchat.has_any_link(msg):
        raise HTTPException(400, "links are not allowed")  # короткое сообщение к донату, не больше 50 символов
    payload = "d:" + msg
    while len(payload.encode()) > 120:  # лимит Telegram на payload — 128 байт
        msg = msg[:-1]; payload = "d:" + msg
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(f"https://api.telegram.org/bot{token}/createInvoiceLink", json={
            "title": "Gifts", "description": "Support the project", "payload": payload,
            "currency": "XTR", "prices": [{"label": "Donate", "amount": body.amount}]})
    data = r.json()
    if not data.get("ok"):
        logging.warning("invoice: %s", data)
        raise HTTPException(502, "telegram error")
    return {"link": data["result"]}


_all_models_cache: dict = {"t": 0.0, "v": None}


async def all_models() -> list:
    if _all_models_cache["v"] is not None and time.time() - _all_models_cache["t"] < 120:
        return _all_models_cache["v"]
    eff = await effective_floors()
    out = []
    for r in await q("SELECT gift, name, rarity_permille FROM models"):
        price, src = eff.get(r["gift"], {}).get(r["name"], (None, None))
        out.append({"gift": r["gift"], "name": r["name"], "rarity_permille": r["rarity_permille"], "floor_ton": price, "price_src": src})
    out.sort(key=lambda x: (x["floor_ton"] is None, x["floor_ton"] or 0, x["name"]))
    _all_models_cache.update(t=time.time(), v=out)
    return out


@app.get("/api/models/all")
async def api_models_all(period: str = ""):
    """Все модели всех подарков, кэш 60 с. С period (1h, 1d, 1w, 1m, all) к каждой модели добавляется изменение цены за период в %."""
    rows = await all_models()
    if period not in MC_PERIODS:
        return rows
    ch = await model_changes()
    return [{**r, "change": (ch.get((r["gift"], r["name"])) or {}).get(period)} for r in rows]


@app.get("/api/models/price")
async def api_models_price(dir: str = "desc", limit: int = 100, q: str = ""):
    """Самые дорогие (dir=desc) или самые дешёвые (dir=asc) модели; не больше limit штук, чтобы грузилось быстро."""
    limit = max(1, min(limit, 200))
    words = [w for w in q.lower().split() if w][:5]
    rows = [r for r in await all_models() if r["floor_ton"] is not None and all(w in (r["name"] + " " + r["gift"]).lower() for w in words)]
    rows.sort(key=lambda r: r["floor_ton"], reverse=(dir != "asc"))
    return rows[:limit]


@app.get("/api/backdrops")
async def api_backdrops():
    """Фоны подарков: цвета и средняя редкость (в промилле); самые редкие первыми."""
    return await q("SELECT name, center, edge, pattern, text, rarity_avg, gifts FROM backdrops ORDER BY rarity_avg, name")


_mc_cache: dict = {"t": 0.0, "v": None}
_mc_lock = asyncio.Lock()
MC_PERIODS = {"1h": 1 / 24, "1d": 1, "1w": 7, "1m": 30, "all": None}


async def model_changes() -> dict:
    """Изменение цены каждой модели за периоды по снимкам источника (кэш 10 минут).

    База сравнения — последний снимок не позже чем «период» назад; если такого снимка нет или он слишком старый
    (источник долго не обновлялся) — период для модели недоступен. «Всё» — самый ранний снимок.
    Строки читаются потоком и по одной модели: в памяти держится только текущая модель, а не вся таблица.
    """
    if time.time() - _mc_cache["t"] < 1500 and _mc_cache["v"] is not None:
        return _mc_cache["v"]
    async with _mc_lock:  # пересчёт тяжёлый (читает всю историю цен): одновременные запросы ждут один расчёт, а не запускают свои
        if time.time() - _mc_cache["t"] < 1500 and _mc_cache["v"] is not None:
            return _mc_cache["v"]
        return await _model_changes_compute()


async def _model_changes_compute() -> dict:
    """Изменение цены моделей за периоды. Для каждой модели база сравнения ищется точечным запросом по индексу:
    последняя цена не позже «период» назад (с допуском), «всё» — самая ранняя. Сначала смотрим собственные снимки
    (они новее), потом датасет. История целиком не читается."""
    out: dict[tuple, dict] = {}
    cols = []
    for per, days in MC_PERIODS.items():
        if days is None:
            cols.append("COALESCE((SELECT b.price_ton FROM floors b WHERE b.gift = l.gift AND b.model = l.model AND b.market = 'community' AND b.ts <= 1794969300 ORDER BY b.ts LIMIT 1), "
                        "(SELECT b.price_ton FROM own_floors b WHERE b.gift = l.gift AND b.model = l.model ORDER BY b.ts LIMIT 1)) AS b_all, "
                        "COALESCE((SELECT b.ts FROM floors b WHERE b.gift = l.gift AND b.model = l.model AND b.market = 'community' AND b.ts <= 1794969300 ORDER BY b.ts LIMIT 1), "
                        "(SELECT b.ts FROM own_floors b WHERE b.gift = l.gift AND b.model = l.model ORDER BY b.ts LIMIT 1)) AS t_all")
        else:
            sec = int(round(days * 86400))
            tol = int(max(days * 86400 * 0.6, 6 * 3600))
            win = f"b.ts <= l.ts - {sec} AND b.ts >= l.ts - {sec + tol}"
            cols.append(f"COALESCE((SELECT b.price_ton FROM own_floors b WHERE b.gift = l.gift AND b.model = l.model AND {win} ORDER BY b.ts DESC LIMIT 1), "
                        f"(SELECT b.price_ton FROM floors b WHERE b.gift = l.gift AND b.model = l.model AND b.market = 'community' AND b.ts <= 1794969300 AND {win} ORDER BY b.ts DESC LIMIT 1)) AS b_{per}")
    async with db.connect() as conn:
        await conn.execute("DROP TABLE IF EXISTS temp.lt")
        await conn.execute("CREATE TEMP TABLE lt AS SELECT gift, model, price_ton, MAX(ts) AS ts FROM (" + db.LATEST_MODEL_FLOORS +
                           " UNION ALL SELECT o.gift, o.model, o.price_ton, o.ts FROM own_floors o WHERE o.ts > strftime('%s','now') - 86400) GROUP BY gift, model")
        cur = await conn.execute("SELECT MAX(ts) AS t FROM lt")
        latest = (await cur.fetchone())["t"] or 0
        cur = await conn.execute(
            "SELECT l.gift AS gift, l.model AS model, l.ts AS ts1, l.price_ton AS p1, " + ", ".join(cols) +
            " FROM lt l WHERE l.ts >= ? AND l.price_ton >= 1", (latest - 6 * 3600,))  # модели без свежей цены пропускаем
        for r in await cur.fetchall():
            p1, res = r["p1"], {}
            for per, days in MC_PERIODS.items():
                if days is None:
                    base = r["b_all"] if r["t_all"] is not None and r["t_all"] < r["ts1"] else None  # есть хотя бы две точки
                else:
                    base = r["b_" + per]
                res[per] = round((p1 / base - 1) * 100, 2) if base and base >= 1 else None
            out[(r["gift"], r["model"])] = {"price": p1, **res}
        await conn.execute("DROP TABLE IF EXISTS temp.lt")
    _mc_cache.update(t=time.time(), v=out)
    return out


async def _own_snapshot_once() -> int:
    """Снимок цен приложения (то, что видит пользователь): подарки и модели. Пишем, если цена изменилась больше чем на 0.5%
    или последняя запись старше 5 часов. Первый раз для подарков заполняем пропуск с момента остановки датасета по продажам."""
    now_ts = int(time.time())
    eff, gl = await effective_floors(), await gifts()
    recent: dict = {}
    for r in await q("SELECT gift, model, price_ton, ts FROM own_floors WHERE ts > ?", (now_ts - 6 * 3600,)):
        k = (r["gift"], r["model"])
        if k not in recent or r["ts"] > recent[k][0]:
            recent[k] = (r["ts"], r["price_ton"])
    rows = []

    def add(gift, model, price):
        if not price or price <= 0:
            return
        prev = recent.get((gift, model))
        if model and prev and now_ts - prev[0] < 5 * 3600 and abs(price / prev[1] - 1) < 0.005:  # у моделей пишем только изменения
            return
        rows.append((now_ts, gift, model, float(price)))

    for g in gl:
        add(g["name"], "", g.get("floor_ton"))
    for gift, ms in eff.items():
        for model, val in ms.items():
            add(gift, model, val[0])
    have = {r["gift"] for r in await q("SELECT g.name AS gift FROM gifts g WHERE EXISTS (SELECT 1 FROM own_floors o WHERE o.gift = g.name AND o.model = '' LIMIT 1)")}
    for g in gl:  # заполнение пропуска по продажам (один раз на подарок)
        if g["name"] in have:
            continue
        last = await q("SELECT ts FROM floors WHERE gift = ? AND model = '' AND market = 'community' AND ts <= " + str(db.DATASET_STALL_TS) + " ORDER BY ts DESC LIMIT 1", (g["name"],))
        if last:  # у подарка есть настоящая история датасета: пропуск не заполняем (линия идёт напрямую к первой своей точке)
            continue
        last_ts = 0
        for p in await sales_series(g["name"], None, 14):  # подарков вне датасета (новые) ряд цены строится по продажам
            if last_ts < p["ts"] < now_ts - 3600:
                rows.append((p["ts"], g["name"], "", float(p["price_ton"])))
    if rows:
        async with db.connect() as conn:
            await conn.executemany("INSERT OR REPLACE INTO own_floors (ts, gift, model, price_ton) VALUES (?,?,?,?)", rows)
            await conn.commit()
    return len(rows)


async def own_snapshots():
    """Раз в час сохраняет снимок цен приложения: графики и рост продолжаются, даже когда внешний датасет не обновляется."""
    await asyncio.sleep(150)
    while True:
        try:
            n = await _own_snapshot_once()
            logging.info("own snapshots: +%d rows", n)
        except Exception as e:
            logging.warning("own snapshots: %s", e)
        await asyncio.sleep(3600)


@app.get("/api/models/top")
async def models_top(period: str = "1d", dir: str = "up", limit: int = 60, by: str = "pct", fill: int = 0):
    """Модели с самым большим ростом (dir=up) или падением (dir=down) цены за период."""
    if period not in MC_PERIODS:
        raise HTTPException(400, "bad period")
    ch = await model_changes()
    rar = {(r["gift"], r["name"]): r["rarity_permille"] for r in await q("SELECT gift, name, rarity_permille FROM models")}
    # у редких моделей цена = единственный лот, и когда дешёвый лот купили, «цена» прыгает в разы — это не рост рынка.
    # Отсекаем такие скачки (до +300% за короткие периоды, до +1000% за год и всё время)
    limit_pct = 1000 if period == "all" else 50 if period == "1h" else 300
    async with db.connect() as conn:  # сколько штук каждой модели существует: улучшенные × доля модели
        upg = await collectors.upgraded_map(conn)
        cur = await conn.execute("SELECT g.name AS gift, s.total FROM gifts g JOIN supply s ON s.gift_id = g.gift_id")
        total = {r["gift"]: r["total"] for r in await cur.fetchall()}
    out, rest = [], []
    for k, v in ch.items():
        pct = v.get(period)
        if pct is None or k not in rar or not rar[k] or abs(pct) > limit_pct:
            continue
        units = (upg.get(k[0]) or total.get(k[0]) or 0) * rar[k] / 1000
        if units <= 0:
            continue
        price = v["price"]
        profit = (price - price / (1 + pct / 100)) * units  # прирост (убыток) капитализации модели за период
        item = {"gift": k[0], "name": k[1], "floor_ton": price, "rarity_permille": rar[k], "change": pct,
                "units": round(units), "profit_ton": profit}
        if (profit > 0) != (dir != "down"):
            rest.append(item)  # не того знака: пригодится, только если нужно добрать до нужного числа
            continue
        out.append(item)
    if by == "pct":  # по проценту; модели, которых меньше 20 штук, отбрасываем — у них цена прыгает из-за одного лота
        out = [x for x in out if x["units"] >= 20]
        out.sort(key=lambda x: x["change"], reverse=(dir != "down"))
    else:
        out.sort(key=lambda x: x["profit_ton"], reverse=(dir != "down"))  # сверху — модели, заработавшие больше всех
    if fill and len(out) < limit:  # добираем ближайшими к нужному знаку, чтобы пузырей всегда было нужное число
        rest = [x for x in rest if x["units"] >= 20] if by == "pct" else rest
        rest.sort(key=lambda x: x["change"] if by == "pct" else x["profit_ton"], reverse=(dir != "down"))
        out += rest[: limit - len(out)]
    return out[: min(limit, 200)]


@app.get("/api/sales")
async def sales(limit: int = 50):
    """Последние реальные продажи."""
    return await q(
        "SELECT ts, gift, num, model, symbol, backdrop, price_ton FROM sales ORDER BY ts DESC LIMIT ?",
        (min(limit, 200),),
    )


async def cap_now() -> tuple[float, float | None]:
    """Текущая капитализация (GRAM, USD): сумма тираж × цена по списку подарков — те же цены, что видит пользователь."""
    total = sum(g["cap_ton"] for g in await gifts() if g["cap_ton"])
    rate = await q("SELECT ton_usd FROM rates ORDER BY ts DESC LIMIT 1")
    return total, (total * rate[0]["ton_usd"] if rate else None)


async def cap_snapshots() -> None:
    """Раз в 15 минут сохраняет живую точку капитализации: так график дальше строится по настоящим данным."""
    await asyncio.sleep(90)  # даём прогреться ценам и курсу
    while True:
        try:
            ton, usd = await cap_now()
            if ton and usd:
                async with db.connect() as conn:
                    await conn.execute("INSERT OR REPLACE INTO cap_live VALUES (?,?,?)", (int(time.time()), ton, usd))
                    await conn.commit()
        except Exception as e:  # один сбой не должен останавливать сбор
            logging.getLogger("cap").error("snapshot failed: %s", e)
        await asyncio.sleep(900)


def drop_spikes(pts: list[dict], win: int = 3, tol: float = 0.015) -> list[dict]:
    """Убирает одиночные выбросы: точка, отличающаяся больше чем на tol от медианы соседей (win с каждой стороны).
    Капитализация меняется плавно, поэтому такие скачки — сбой замера, а не рынок."""
    out = []
    for i, p in enumerate(pts):
        nb = sorted(q["usd"] for j, q in enumerate(pts[max(0, i - win): i + win + 1]) if q is not p)
        if nb and abs(p["usd"] / nb[len(nb) // 2] - 1) > tol:
            continue
        out.append(p)
    return out


@app.get("/api/marketcap")
async def marketcap(days: int = 36500):
    """График капитализации: история по снимкам источника + живые точки + текущее значение.

    У подарков, которых нет в истории источника (Resistance Dog, Durov's Cap, ...), цен в прошлом нет, поэтому к
    историческим точкам добавляется их сегодняшняя капитализация (константа), чтобы кривая не занижалась.
    """
    rate = await q("SELECT ton_usd FROM rates ORDER BY ts DESC LIMIT 1")
    ton_usd = rate[0]["ton_usd"] if rate else None
    glist = await gifts()
    total = sum(g["cap_ton"] for g in glist if g["cap_ton"])
    have = {r["gift"] for r in await q("SELECT g.name AS gift FROM gifts g WHERE EXISTS (SELECT 1 FROM floors f WHERE f.gift = g.name AND f.model = '' LIMIT 1)")}
    extra = sum(g["cap_ton"] for g in glist if g["cap_ton"] and g["name"] not in have)
    pts = [{"ts": r["ts"], "ton": r["ton"] + extra,
            "usd": r["usd"] + extra * (r["usd"] / r["ton"] if r["ton"] else (ton_usd or 0))}
           for r in await q("SELECT ts, usd, ton FROM marketcap ORDER BY ts")]
    live = await q("SELECT ts, ton, usd FROM cap_live ORDER BY ts")
    if live:  # там, где есть частые живые точки, редкие исторические не нужны: две кривые с разным уровнем давали зигзаг
        pts = [p for p in pts if p["ts"] < live[0]["ts"]] + live
    now_ts = int(time.time())
    pts.append({"ts": now_ts, "ton": total, "usd": total * ton_usd if ton_usd else None})
    pts = sorted((p for p in pts if p["usd"] is not None and p["ts"] > now_ts - days * 86400), key=lambda p: p["ts"])
    pts = drop_spikes(pts)
    return {
        "ton_usd": ton_usd,
        "current": {"ton": total, "usd": total * ton_usd if ton_usd else None} if total else None,
        "points": pts,
    }


@app.get("/api/image/{gift}")
async def image(gift: str):
    """Картинки берутся с api.changes.tg прямо в браузере; эндпоинт-заглушка."""
    raise HTTPException(404)


app.mount("/", StaticFiles(directory=WEB, html=True), name="web")

