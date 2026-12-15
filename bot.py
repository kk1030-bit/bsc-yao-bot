#!/usr/bin/env python3
"""BSC 妖幣雷達：541 抓妖法則 + 525 金鐘罩戰法，異動推送到 Telegram。

只用 Python 標準庫。用法:
  python bot.py --once            掃描一輪（GitHub Actions 用）
  python bot.py --loop 120        每 120 秒掃一輪（VPS 用）
  python bot.py --once --dry-run  不發 Telegram，只印出訊息
  python bot.py --test-telegram   發一則測試訊息
  python bot.py --digest-now      立即發送觀察池日報

環境變數: TG_BOT_TOKEN, TG_CHAT_ID（頻道用 @頻道名 或 -100 開頭的數字 id）
"""
import argparse
import json
import math
import re
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.environ.get("STATE_FILE", os.path.join(HERE, "state", "state.json"))
CONFIG_FILE = os.path.join(HERE, "config.json")

# fapi.binance.com 對美國 IP（含 GitHub Actions）回 451，www.binance.com/fapi 可用
FAPI = "https://www.binance.com/fapi/v1"
ALPHA_LIST = "https://www.binance.com/bapi/defi/v1/public/wallet-direct/buw/wallet/cex/alpha/all/token/list"
ALPHA_KLINES = "https://www.binance.com/bapi/defi/v1/public/alpha-trade/klines"
SPOT_INFO = "https://data-api.binance.vision/api/v3/exchangeInfo?permissions=SPOT"
UPBIT = "https://api.upbit.com/v1/market/all"
BITHUMB = "https://api.bithumb.com/v1/market/all"
BITHUMB_OLD = "https://api.bithumb.com/public/ticker/ALL_KRW"
# 曾經上過韓國交易所的幣（永久記錄，下架也不刪）。bot 每次掃描看到新的就記進狀態檔；這個檔是寫進 repo 的底稿
KOREA_SEED = os.path.join(HERE, "korea_ever_listed.json")
# Bithumb 最新公告（只回傳最新 5 則）：抓「上架 / 下架」公告裡的代碼，比市場真正開始交易更早排除
BITHUMB_NOTICES = "https://feed-api.bithumb.com/v1/notices"
NOTICE_WORDS = ("마켓 추가", "마켓추가", "거래지원", "상장", "거래 지원")

HOUR = 3600_000
STABLES = {"USDC", "FDUSD", "TUSD", "BUSD", "DAI", "USDE", "USDP", "USD1", "XUSD", "PYUSD"}
DRY_RUN = False


# ---------------------------------------------------------------- utils
def log(*a):
    print(datetime.now().strftime("%H:%M:%S"), *a, flush=True)


def http_json(url, data=None, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(
                url,
                data=data,
                headers={"User-Agent": "Mozilla/5.0 (bsc-yao-bot)", "Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=25) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"GET {url} failed: {last}")


def fnum(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def pct(x):
    v = round(x * 100, 1)
    return "0.0%" if v == 0 else f"{v:+.1f}%"


def usd(x):
    """中文金額：1.07 億美元、7,210 萬美元。"""
    if x >= 1e8:
        return f"{x/1e8:.2f}".rstrip("0").rstrip(".") + " 億美元"
    if x >= 1e4:
        return f"{x/1e4:,.0f} 萬美元"
    return f"{x:,.0f} 美元"


def px(p):
    """價格：保留 4 位有效數字，不用科學記號（0.00001234 而不是 1.234e-05）。"""
    if not p:
        return "$0"
    digits = max(2, 3 - int(math.floor(math.log10(abs(p)))))
    txt = f"{p:.{digits}f}"
    if "." in txt:
        txt = txt.rstrip("0").rstrip(".")
    return "$" + txt


def minutes_txt(m):
    return f"{m} 分鐘" if m < 60 else f"{m // 60} 小時 {m % 60} 分鐘"


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


# ---------------------------------------------------------------- telegram
def tg_send(text):
    token, chat = os.environ.get("TG_BOT_TOKEN"), TG["chat"]
    if DRY_RUN or not token or not chat:
        print("\n----- [TG] -----\n" + text + "\n----------------", flush=True)
        return
    for chunk in split_msg(text):
        body = urllib.parse.urlencode(
            {"chat_id": chat, "text": chunk, "parse_mode": "HTML", "disable_web_page_preview": "true"}
        ).encode()
        # 自己發請求而不用 http_json：錯誤訊息裡絕不能帶出含 token 的網址
        err = None
        for attempt in range(3):
            req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=body)
            try:
                with urllib.request.urlopen(req, timeout=25) as r:
                    json.load(r)
                TG_STATS["sent"] += 1
                err = None
                break
            except urllib.error.HTTPError as e:
                try:
                    desc = json.load(e).get("description", "")
                except ValueError:
                    desc = ""
                err = f"HTTP {e.code} {desc}"
                if e.code == 429:  # 發太快：照 Telegram 要求等一下再發
                    time.sleep(5)
                elif e.code < 500:
                    break  # token 錯、對象錯這類問題，重試也沒用
            except Exception as e:  # noqa: BLE001  （網路瞬斷：重試）
                err = type(e).__name__
            time.sleep(3 * (attempt + 1))
        if err:
            TG_STATS["errors"].append(err)
        time.sleep(1)


TG_STATS = {"sent": 0, "errors": []}
TG = {"chat": os.environ.get("TG_CHAT_ID") or "", "auto": False, "found": 0}


def resolve_chat():
    """沒設定 TG_CHAT_ID 時，從機器人收到的更新裡找要發送的對象（優先私訊機器人的人），找到後記在狀態檔。"""
    token = os.environ.get("TG_BOT_TOKEN")
    if TG["chat"] or not token:
        return
    state = load_json(STATE_FILE, {})
    if state.get("tg_chat"):
        TG.update(chat=state["tg_chat"], auto=True)
        return
    try:
        # getMe 只為了回報這個 Token 是哪個機器人帳號（帳號名稱不是機密）
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getMe", timeout=25) as r:
            TG["bot_username"] = json.load(r).get("result", {}).get("username", "")
        url = f"https://api.telegram.org/bot{token}/getUpdates"
        with urllib.request.urlopen(url, timeout=25) as r:
            updates = json.load(r).get("result", [])
        TG["updates"] = len(updates)
    except Exception as e:  # noqa: BLE001  （不印網址，避免帶出 token）
        TG_STATS["errors"].append(f"getMe/getUpdates {type(e).__name__} {getattr(e, 'code', '')}")
        return
    # 你要的是機器人的私訊對話，所以私訊優先，其次頻道、群組
    rank = {"private": 0, "channel": 1, "supergroup": 2, "group": 2}
    chats = {}
    for u in updates:
        for key in ("my_chat_member", "channel_post", "edited_channel_post", "message"):
            c = (u.get(key) or {}).get("chat")
            if c and c.get("type") in rank:
                chats[c["id"]] = c
    TG["found"] = len(chats)
    if chats:
        best = min(chats.values(), key=lambda c: rank[c["type"]])
        TG.update(chat=str(best["id"]), auto=True, new=True)
        state["tg_chat"] = TG["chat"]
        save_state(state)


def gh_annotate():
    """在 GitHub Actions 裡把發送結果寫成註記，並在 Telegram 設定有問題時讓這次執行失敗。"""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return 0
    diag = os.environ.get("TG_DIAG", "")
    if not os.environ.get("TG_BOT_TOKEN"):
        # 只發警告不算失敗，免得每 5 分鐘寄一封失敗通知信
        print(f"::warning title=Telegram::TG_BOT_TOKEN 沒設定，訊息沒有發出（{diag}）", flush=True)
        return 0
    if not TG["chat"] and not TG_STATS["errors"]:
        print(f"::warning title=Telegram::Token 屬於 @{TG.get('bot_username', '?')}，"
              f"但它最近 24 小時只收到 {TG.get('updates', 0)} 則訊息，找不到發送對象："
              "請在 Telegram 私訊這個機器人傳 /start", flush=True)
        return 0
    if TG["auto"] and not TG_STATS["errors"]:
        print("::notice title=Telegram::沒設定 TG_CHAT_ID，已自動找到發送對象（機器人私訊）", flush=True)
    if TG_STATS["errors"]:
        errs = "; ".join(sorted(set(TG_STATS["errors"])))
        level = "warning" if TG_STATS["sent"] else "error"
        print(f"::{level} title=Telegram::成功 {TG_STATS['sent']} 則，失敗 {len(TG_STATS['errors'])} 則：{errs}", flush=True)
        return 0 if TG_STATS["sent"] else 1
    print(f"::notice title=Telegram::成功發送 {TG_STATS['sent']} 則", flush=True)
    return 0


def split_msg(text, limit=3800):
    out, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > limit:
            out.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        out.append(cur)
    return out


def links(t):
    fut = t["fut"]
    return (
        f'🔗 <a href="https://www.binance.com/zh-TC/futures/{fut}">幣安合約</a> · '
        f'<a href="https://dexscreener.com/bsc/{t["contract"]}">DexScreener</a> · '
        f'<a href="https://gmgn.ai/bsc/token/{t["contract"]}">GMGN</a>'
    )


# ---------------------------------------------------------------- data
def fetch_universe(cfg):
    """BSC + Alpha + 有幣安 U 本位永續 + 非幣安現貨。"""
    alpha = http_json(ALPHA_LIST)["data"]
    fut_info = http_json(f"{FAPI}/exchangeInfo")["symbols"]
    spot_info = http_json(SPOT_INFO)["symbols"]
    tickers = {x["symbol"]: x for x in http_json(f"{FAPI}/ticker/24hr")}

    fut_by_base = {}
    futures_all = []  # 525 用：所有幣安 U 本位永續（不限 Alpha、不限鏈）
    for s in fut_info:
        if s["quoteAsset"] == "USDT" and s["contractType"] == "PERPETUAL" and s["status"] == "TRADING":
            fut_by_base[s["baseAsset"]] = s["symbol"]
            tk = tickers.get(s["symbol"])
            if tk and s.get("underlyingType", "COIN") == "COIN" and s["baseAsset"] not in STABLES:
                futures_all.append({
                    "symbol": s["baseAsset"], "fut": s["symbol"], "mult": 1,
                    "chg24": fnum(tk["priceChangePercent"]) / 100, "qvol24": fnum(tk["quoteVolume"]),
                    "high24": fnum(tk["highPrice"]), "low24": fnum(tk["lowPrice"]), "last": fnum(tk["lastPrice"]),
                })
    spot_bases = {s["baseAsset"] for s in spot_info if s["status"] == "TRADING"}

    tol = cfg["pool_541"]["price_sanity_tolerance"]
    out = []
    for a in alpha:
        if a.get("chainId") != "56" or a.get("offline") or a.get("fullyDelisted"):
            continue
        sym = a["symbol"]
        if a.get("listingCex") or sym in spot_bases or (a.get("cexCoinName") or "") in spot_bases:
            continue
        fut, mult = None, 1
        for prefix, m in (("", 1), ("1000", 1000), ("1000000", 1_000_000), ("1M", 1_000_000)):
            if prefix + sym in fut_by_base:
                fut, mult = fut_by_base[prefix + sym], m
                break
        if not fut or fut not in tickers:
            continue
        price = fnum(a["price"])
        fprice = fnum(tickers[fut]["lastPrice"]) / mult
        # 同名代碼撞車檢查：合約價格與 Alpha 價格差太多就不是同一個幣
        if price <= 0 or abs(fprice / price - 1) > tol:
            continue
        out.append(
            {
                "symbol": sym,
                "name": a["name"],
                "contract": a["contractAddress"],
                "alpha_id": a["alphaId"],
                "fut": fut,
                "mult": mult,
                "price": price,
                "fdv": fnum(a["fdv"]),
                "mcap": fnum(a["marketCap"]),
                "listing_ms": a.get("listingTime") or 0,
                "chg24": fnum(tickers[fut]["priceChangePercent"]) / 100,
                "qvol24": fnum(tickers[fut]["quoteVolume"]),
            }
        )
    alt_changes = [
        fnum(t["priceChangePercent"]) / 100
        for s, t in tickers.items()
        if s.endswith("USDT") and fnum(t["quoteVolume"]) > 5e6
    ]
    return out, futures_all, (statistics.median(alt_changes) if alt_changes else 0.0)


def norm_name(x):
    return re.sub(r"[^a-z0-9]", "", (x or "").lower())


def fetch_korea():
    """Upbit（KRW/BTC/USDT 市場）與 Bithumb 目前上架的所有幣：回傳 {代碼: 交易所}、{幣名: 交易所}、兩家是否都讀成功。"""
    syms, names, ok = {}, {}, True
    for ex, url in (("Upbit", UPBIT), ("Bithumb", BITHUMB)):
        try:
            for m in http_json(url):
                syms.setdefault(m["market"].split("-", 1)[1].upper(), ex)
                n = norm_name(m.get("english_name"))
                if len(n) >= 3:
                    names.setdefault(n, ex)
        except Exception as e:  # noqa: BLE001
            if ex == "Bithumb":
                try:
                    for k in http_json(BITHUMB_OLD)["data"]:
                        if k != "date":
                            syms.setdefault(k.upper(), ex)
                    continue
                except Exception:  # noqa: BLE001
                    pass
            log(f"{ex} 讀取失敗:", e)
            ok = False
    return syms, names, ok


def fetch_bithumb_notices():
    """回傳 {代碼: 公告說明}。公告標題像「마인드네트워크(FHE) 원화 마켓 추가」，括號裡就是代碼。"""
    out = {}
    try:
        for n in http_json(BITHUMB_NOTICES):
            title = n.get("title", "")
            cats = " ".join(n.get("categories") or [])
            if not any(w in title or w in cats for w in NOTICE_WORDS):
                continue
            for sym in re.findall(r"\(([A-Z0-9]{2,15})\)", title):
                out.setdefault(sym, f"Bithumb 公告（{n.get('published_at', '')[:10]}）：{title}")
    except Exception as e:  # noqa: BLE001
        log("Bithumb 公告讀取失敗:", e)
    return out


def korea_ever(state, today):
    """合併：repo 底稿 + 狀態檔裡的歷史記錄 + 這次看到的現況。只增不減。"""
    mem = state.setdefault("korea_ever", {"symbols": {}, "names": {}})
    seed = load_json(KOREA_SEED, {})
    for kind in ("symbols", "names"):
        for k, v in seed.get(kind, {}).items():
            mem[kind].setdefault(k, v)
    syms, names, ok = fetch_korea()
    for k, ex in syms.items():
        mem["symbols"].setdefault(k, f"{ex}（{today} 起記錄）")
    for k, ex in names.items():
        mem["names"].setdefault(k, f"{ex}（{today} 起記錄）")
    for k, why in fetch_bithumb_notices().items():
        mem["symbols"].setdefault(k, why)
    return mem, ok


def korea_hit(t, mem):
    """這個幣上過韓所嗎？代碼或幣名任一個對上就算（寧可錯殺）。回傳原因文字，沒上過則回傳空字串。"""
    sym = t["symbol"].upper()
    if sym in mem["symbols"]:
        return f"代碼 {sym} 在 {mem['symbols'][sym]}"
    n = norm_name(t["name"])
    if len(n) >= 3 and n in mem["names"]:
        return f"幣名 {t['name']} 在 {mem['names'][n]}"
    return ""


def fut_klines(symbol, interval, limit):
    rows = http_json(f"{FAPI}/klines?symbol={urllib.parse.quote(symbol)}&interval={interval}&limit={limit}")
    # [openTime, open, high, low, close]
    return [(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])) for r in rows]


def fut_klines_v(symbol, interval, limit):
    """同 fut_klines，多回傳成交額（USDT）：[openTime, open, high, low, close, quoteVolume]"""
    rows = http_json(f"{FAPI}/klines?symbol={urllib.parse.quote(symbol)}&interval={interval}&limit={limit}")
    return [(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[7])) for r in rows]


def volume_check(k15, bo_ms, level, s):
    """541 量能判斷：找出突破那一小時裡，第一根 15 分 K 衝過前 30 日高點（level）的那根，
    它（或下一根，取大的）的成交額要是前 vol_lookback_bars 根平均的 vol_mult 倍以上，才算帶量突破；否則是假突破。"""
    n = s.get("vol_lookback_bars", 20)
    bi = next((i for i, x in enumerate(k15) if bo_ms <= x[0] < bo_ms + HOUR and x[2] > level), None)
    if bi is None:  # 找不到剛好衝過的那根：改用突破那一小時裡成交最大的一根
        hour = [i for i, x in enumerate(k15) if bo_ms <= x[0] < bo_ms + HOUR]
        bi = max(hour, key=lambda i: k15[i][5]) if hour else None
    if bi is None or bi < n:
        return None
    prev = sum(x[5] for x in k15[bi - n:bi]) / n
    vol = max(k15[bi][5], k15[bi + 1][5] if bi + 1 < len(k15) else 0)
    ratio = vol / prev if prev > 0 else float("inf")
    return {"ratio": ratio, "bar_ms": k15[bi][0], "ok": ratio >= s.get("vol_mult", 10)}


def volume_text(v, s):
    if not v:
        return "❔ 量能：抓不到突破那根 15 分 K，無法判斷是否帶量"
    if v["ok"]:
        return (f"✅ <b>帶量突破</b>：突破那根 15 分 K 的成交額是前 {s.get('vol_lookback_bars', 20)} 根平均的 "
                f"<b>{v['ratio']:.1f} 倍</b>（門檻 {s.get('vol_mult', 10):g} 倍）")
    return (f"⚠️ <b>假突破警示</b>：突破那根 15 分 K 的成交額只有前 {s.get('vol_lookback_bars', 20)} 根平均的 "
            f"<b>{v['ratio']:.1f} 倍</b>（不到 {s.get('vol_mult', 10):g} 倍），沒帶量，小心拉高出貨")


def alpha_daily(alpha_id):
    rows = http_json(f"{ALPHA_KLINES}?symbol={alpha_id}USDT&interval=1d&limit=1000")["data"]
    return [(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])) for r in rows]


# ---------------------------------------------------------------- 541
def ath_info(t, state, today):
    """用 Alpha 日線算歷史最高價（取日收盤最高，避開開盤插針），每天更新一次。"""
    cache = state.setdefault("ath", {})
    c = cache.get(t["symbol"])
    if not c or c.get("day") != today:
        d = alpha_daily(t["alpha_id"])
        if not d:
            return None
        c = {
            "day": today,
            "ath": max(r[4] for r in d),
            "first_ms": d[0][0],
            "daily": [[r[0], r[2], r[3], r[4]] for r in d[-60:]],
        }
        cache[t["symbol"]] = c
    return c


def bonus_541(t, ath, cfg, now):
    b = cfg["bonus_541"]
    items = []
    ath_price = ath["ath"] if ath else 0
    dd = 1 - t["price"] / ath_price if ath_price else 0
    days = ath["daily"][-(b["bottom_days"] + 3):-3] if ath else []
    rng = max(r[1] for r in days) / max(min(r[2] for r in days), 1e-18) if days else 99
    items.append(("底部盤整夠久（離歷史高點跌超過 60%，盤整期間振幅不大）", dd >= b["bottom_min_drawdown_from_ath"] and rng <= b["bottom_max_range"]))
    launch_ms = min(x for x in (t["listing_ms"], ath["first_ms"] if ath else 0) if x) if (t["listing_ms"] or ath) else 0
    launch_year = datetime.fromtimestamp(launch_ms / 1000, timezone.utc).year if launch_ms else 0
    items.append((f"去年發的幣（{launch_year} 年上線）", launch_year == now.year - 1))
    fdv_ath = t["fdv"] * ath_price / t["price"] if ath_price else 0
    items.append((f"歷史最高 FDV 沒超過 {usd(b['fdv_ath_max'])}（最高約 {usd(fdv_ath)}）", 0 < fdv_ath <= b["fdv_ath_max"]))
    return items, dd, fdv_ath


def signal_541(k, cfg):
    """底部調整 → 突然拉升創 30 日新高 → 回調。k 為 1h K 線。"""
    s = cfg["signal_541"]
    win = s["new_high_days"] * 24
    look = s["breakout_lookback_hours"]
    n = len(k)
    if n < win + look:
        return None
    first_bo = None
    for i in range(n - look, n):
        if k[i][2] > max(r[2] for r in k[i - win:i]):
            first_bo = i
            break
    if first_bo is None:
        return None
    base = k[first_bo - win:first_bo]
    base_hi, base_lo = max(r[2] for r in base), min(r[3] for r in base)
    base_mid = statistics.median(r[4] for r in base)
    peak_i = max(range(first_bo, n), key=lambda i: k[i][2])
    peak = k[peak_i][2]
    now_px = k[-1][4]
    res = {
        "bo_ms": k[first_bo][0],
        "peak": peak,
        "peak_ms": k[peak_i][0],
        "base_range": base_hi / base_lo,
        "pump": peak / base_mid - 1,
        "pullback": 1 - now_px / peak,
        "now": now_px,
        "base_hi": base_hi,
    }
    res["is_base"] = res["base_range"] <= s["base_max_range"]
    res["is_pump"] = res["pump"] >= s["pump_min"]
    res["is_pullback"] = s["pullback_min"] <= res["pullback"] <= s["pullback_max"]
    return res


def run_541(pool, state, cfg, now, now_ms):
    today = now.strftime("%Y-%m-%d")
    s = cfg["signal_541"]

    def work(t):
        try:
            ath = ath_info(t, state, today)
            k = fut_klines(t["fut"], "1h", s["new_high_days"] * 24 + s["breakout_lookback_hours"] + 24)
            if k:
                # 現價離 30 日最高價還差多少（給每小時狀態看「誰快要創新高」）
                t["gap30"] = max(r[2] for r in k[-s["new_high_days"] * 24:]) / k[-1][4] - 1
            return t, ath, signal_541(k, cfg)
        except Exception as e:  # noqa: BLE001
            log("541 錯誤", t["symbol"], e)
            return t, None, None

    with ThreadPoolExecutor(6) as ex:
        results = list(ex.map(work, pool))

    for t, ath, sig in results:
        items, dd, fdv_ath = bonus_541(t, ath, cfg, now)
        # 有突破信號時，「底部調整很久」改看突破前那段底部，而不是已經拉起來的今天
        if sig and sig["is_base"] and ath and ath["ath"]:
            base_dd = 1 - (sig["base_hi"] / t["mult"]) / ath["ath"]
            items[0] = ("底部盤整夠久（離歷史高點跌超過 60%，盤整期間振幅不大）", base_dd >= cfg["bonus_541"]["bottom_min_drawdown_from_ath"])
        t["bonus"] = items
        t["score"] = sum(1 for _, ok in items if ok)
        t["dd"] = dd
        t["fdv_ath"] = fdv_ath
        t["sig"] = sig
        if not sig or not (sig["is_base"] and sig["is_pump"]) or t["score"] < s["min_bonus_score"]:
            continue
        # 同一波拉升只推一次：每個幣在 breakout_lookback_hours 內只發一次新高、一次回調
        ev, cd = t["symbol"], s["breakout_lookback_hours"]
        m = t["mult"]
        bonus_txt = ("✔️ 已通過 541 全部必要條件（含：從沒上過 Upbit / Bithumb）\n\n"
                     f"⭐ 加分項 {t['score']}/{len(items)}\n"
                     + "\n".join(f'{"✅" if ok else "❌"} {name}' for name, ok in items))
        facts = (
            f'・FDV（完全稀釋市值）：{usd(t["fdv"])}\n'
            f'・比歷史最高價低 {dd*100:.0f}%\n'
        )
        tail = f'\n\n{bonus_txt}\n\n{links(t)}\n合約地址：<code>{t["contract"]}</code>'
        new_bo = should_send(state, "bo:" + ev, now_ms, cfg, hours=cd)
        new_pb = sig["is_pullback"] and should_send(state, "pb:" + ev, now_ms, cfg, hours=cd)
        if not (new_bo or new_pb):
            continue
        # 15 分 K 量能：同一波突破只算一次，記在狀態檔給後面的進場訊號用
        vmem = state.setdefault("vol541", {})
        v = vmem.get(t["symbol"])
        if not v or abs(v.get("bo_ms", 0) - sig["bo_ms"]) > cd * HOUR:
            try:
                k15 = fut_klines_v(t["fut"], s.get("vol_interval", "15m"), (cd + 2) * 4 + s.get("vol_lookback_bars", 20))
                v = volume_check(k15, sig["bo_ms"], sig["base_hi"], s)
            except Exception as e:  # noqa: BLE001
                log("541 量能錯誤", t["symbol"], e)
                v = None
            if v:
                v["bo_ms"] = sig["bo_ms"]
                vmem[t["symbol"]] = v
        vol_line = volume_text(v, s)
        real = bool(v and v["ok"])
        if new_bo and not sig["is_pullback"]:
            # 突破提醒：即時發，不進整點彙整
            queue(state, "541",
                f'🎯 <b>突破提醒：${t["symbol"]}（{"✅ 帶量" if real else "⚠️ 疑似假突破"}）</b>\n'
                f'發生什麼：這個幣原本在底部盤整，剛剛急拉 {pct(sig["pump"])}，創下 30 天新高。\n'
                f'{vol_line}\n'
                + (f'怎麼看：<b>先不要追高。</b>541 要等它回落 {s["pullback_min"]*100:.0f}%～{s["pullback_max"]*100:.0f}%，'
                   '到時我會再發「進場訊號」。\n\n' if real else
                   '怎麼看：沒帶量的突破容易是假突破，<b>不建議追</b>；之後就算回調，也只會發「假突破提示」。\n\n')
                + f'📊 現況\n・現價：{px(t["price"])}（24 小時 {pct(t["chg24"])}）\n{facts}'.rstrip() + tail,
                cfg, urgent=True, cap=False)
        if new_pb:
            if real:
                queue(state, "541",
                    f'🔥 <b>進場訊號：${t["symbol"]}（帶量突破後回調）</b>\n'
                    f'發生什麼：它先從底部帶量急拉創 30 天新高，現在從高點回落了 {sig["pullback"]*100:.0f}%，'
                    f'正好是 541 說的「底部 → 急拉創新高 → 回調」。\n{vol_line}\n'
                    f'怎麼看：這是 541 法則的觀察進場點，可以開始研究要不要進。\n\n'
                    f'📊 現況\n・現價：{px(t["price"])}（這波最高 {px(sig["peak"] / m)}）\n'
                    f'・拉升前的底部區間最高到 {px(sig["base_hi"] / m)}\n{facts}'.rstrip() + tail,
                    cfg, urgent=cfg.get("notify", {}).get("urgent_entry_signal", True), cap=False)
            else:
                queue(state, "541",
                    f'⚠️ <b>假突破提示：${t["symbol"]}（回調了，但突破沒帶量）</b>\n'
                    f'發生什麼：它創 30 天新高後回落了 {sig["pullback"]*100:.0f}%，價格到了 541 的進場區，'
                    f'但當初的突破沒帶量。\n{vol_line}\n'
                    f'怎麼看：541 視為<b>假突破，不建議進場</b>。\n\n'
                    f'📊 現況\n・現價：{px(t["price"])}（這波最高 {px(sig["peak"] / m)}）\n{facts}'.rstrip() + tail,
                    cfg, urgent=True, cap=False)
    near = sorted((t for t, _, _ in results if t.get("gap30") is not None), key=lambda t: t["gap30"])[:3]
    state["status541"] = {"pool": len(pool), "near": [[t["symbol"], t["gap30"]] for t in near]}
    return results


# ---------------------------------------------------------------- 525
def crash_trigger(btc, alt_median, c):
    """525 的「市場急劇下跌」判斷。btc 是最近 25 根 1 小時 K 線（最後一根可以是還沒收的）。
    標準案例：2026-12-15 台灣 06:00，BTC 一小時急殺 2.3%、離 24h 高點 -5.6%，這一刻就要觸發（見 tests/）。
    回傳 (是否觸發, 離 24h 高點跌幅, 2 小時漲跌, 高點那根的索引, 觸發原因)。"""
    peak_i = max(range(len(btc)), key=lambda j: btc[j][2])
    # 看「現在」離 24h 高點多遠，而不是 24h 內曾經跌多深（跌完已經漲回來就不算急跌中）
    dd = 1 - btc[-1][4] / btc[peak_i][2]
    ch2 = btc[-1][4] / btc[-3][4] - 1 if len(btc) >= 3 else 0.0
    deep = dd >= c["btc_drawdown_trigger"]
    if deep and alt_median <= c["alt_median_with_btc"]:
        why = f"BTC 離 24 小時高點 -{dd*100:.1f}%，一半山寨 24 小時跌超過 {abs(alt_median)*100:.1f}%"
    elif deep and ch2 <= c.get("btc_fast_drop_2h", -0.02) and alt_median < c.get("alt_median_fast", -0.02):
        why = f"BTC 2 小時內急殺 {ch2*100:.1f}%，離 24 小時高點 -{dd*100:.1f}%，山寨同步下跌"
    elif alt_median <= c["alt_median_24h_trigger"]:
        why = f"一半山寨 24 小時跌超過 {abs(alt_median)*100:.1f}%"
    else:
        why = ""
    return bool(why), dd, ch2, peak_i, why


def market_state(alt_median, state, cfg, now_ms):
    c = cfg["crash_525"]
    btc = fut_klines("BTCUSDT", "1h", 25)
    triggered, dd, ch2, peak_i, why = crash_trigger(btc, alt_median, c)
    # 換新的急跌定義後改用新欄位：舊規則誤判的「急跌中」狀態直接作廢，不會再補發名單
    state.pop("crash", None)
    crash = state.setdefault("crash_v2", {})
    state["status525"] = {"btc_dd": dd, "alt_median": alt_median}
    alert = None
    if triggered:
        if not crash.get("active"):
            crash.update(active=True, since=now_ms, ref_ms=btc[peak_i][0], id=str(now_ms))
            alert = (f"🚨 <b>大盤急跌警報</b>\n"
                     f"發生什麼：{why}。\n"
                     f"・BTC 現在比 24 小時高點低 {dd*100:.1f}%（2 小時 {pct(ch2)}）\n"
                     f"・山寨 24 小時中位數 {pct(alt_median)}\n"
                     "接下來：下面是這一刻的 525 堅挺系名單；之後出現的反彈系會在整點彙整通知。")
        crash["last_trigger"] = now_ms
    elif crash.get("active") and now_ms - crash.get("last_trigger", 0) > c["active_hours"] * HOUR:
        crash["active"] = False
        queue(state, "525", f"✅ <b>大盤急跌警報解除</b>\n已經 {c['active_hours']} 小時沒有再急跌，525 金鐘罩暫停篩選。")
    return crash, dd, alert


def rebound_525(k5, c, since_ms=None, btc5=None):
    """反彈系（跟著急跌事件走）：5 分 K。
    在急跌開始前 2 小時之後的最低點，相對「低點前 6 小時內的高點」跌了 ≥ dump_min，
    而且低點後 recover_hours 小時內，收盤價收回到跌幅的 recover_fraction 以內（例：跌 12% 拉回到 -3% 以內）。
    另外跌幅要 ≥ 同一段時間 BTC 跌幅的 rebound_vs_btc 倍：只是跟著大盤一起跌的不算。
    標準案例：2026-12-15 急跌，MANTRA -13.9% 70 分鐘收回、POWER -16.9% 145 分鐘收回（見 tests/）。"""
    if len(k5) < 100:
        return None
    start = (since_ms if since_ms else k5[-288][0]) - c.get("rebound_window_before_crash_hours", 2) * HOUR
    idx = [i for i in range(len(k5)) if k5[i][0] >= start]
    if not idx:
        return None
    low_i = min(idx, key=lambda i: k5[i][3])
    low = k5[low_i][3]
    pre = int(c.get("rebound_pre_hours", 6) * 12)
    hi_i = max(range(max(0, low_i - pre), low_i + 1), key=lambda i: k5[i][2])
    p0 = k5[hi_i][2]
    drop = low / p0 - 1
    if drop > -c["dump_min"]:
        return None
    btc_drop = 0.0
    if btc5:
        seg = [r for r in btc5 if k5[hi_i][0] <= r[0] <= k5[low_i][0]]
        if seg:
            btc_drop = min(r[3] for r in seg) / max(r[2] for r in seg) - 1
    if drop > c.get("rebound_vs_btc", 2.0) * min(btc_drop, 0):
        return None
    target = p0 * (1 + drop * c["recover_fraction"])
    bars = int(c["recover_hours"] * 12)
    for j in range(low_i + 1, min(len(k5), low_i + bars + 1)):
        if k5[j][4] >= target:
            return {"drop": drop, "p0": p0, "low": low, "low_ms": k5[low_i][0], "btc_drop": btc_drop,
                    "rec_min": (j - low_i) * 5, "rec_px": k5[j][4], "now_dd": k5[-1][4] / p0 - 1}
    return None


def run_525(universe, alt_median, state, cfg, now_ms):
    c = cfg["crash_525"]
    crash, btc_dd, alert = market_state(alt_median, state, cfg, now_ms)
    active = crash.get("active")
    res_text = None

    # 坚挺系：急跌期間，從 BTC 高點時刻到現在，逆勢上漲或跌幅不超過 -5%
    if active and not crash.get("res_sent"):
        # 每次急跌只發一次名單（以前會在每輪有新幣擠進名單時一直補發）
        crash["res_sent"] = True
        ref = crash["ref_ms"]

        def work(t):
            try:
                k = fut_klines(t["fut"], "1h", 30)
                base = next((r[1] for r in k if r[0] >= ref), k[0][1])
                return t, k[-1][4] / base - 1
            except Exception as e:  # noqa: BLE001
                log("525 錯誤", t["symbol"], e)
                return t, None

        with ThreadPoolExecutor(6) as ex:
            res = [(t, ch) for t, ch in ex.map(work, universe) if ch is not None]
        strong = sorted([x for x in res if x[1] >= c["resilient_max_drop"]], key=lambda x: -x[1])
        new = strong
        if new:
            def row(t, ch):
                return (f'・<a href="https://www.binance.com/zh-TC/futures/{t["fut"]}">{t["symbol"]}</a> '
                        f'{pct(ch)}（24 小時成交 {usd(t["qvol24"])}）')
            up = [row(t, ch) for t, ch in new if ch >= 0]
            flat = [row(t, ch) for t, ch in new if ch < 0]
            limit = 15
            parts = [f"🛡️ <b>堅挺系：大盤急跌中的抗跌幣</b>\n"
                     f"發生什麼：BTC 從高點跌了 {btc_dd*100:.1f}%，同一段時間在全部 {len(res)} 個幣安合約裡，"
                     f"下面這些卻上漲、或跌不到 "
                     f"{abs(c['resilient_max_drop'])*100:.0f}%。\n怎麼看：跌勢中撐得住，可能有主力在護盤，"
                     "是 525 說的「強莊幣」候選。"]
            if up:
                parts.append("🟢 逆勢上漲\n" + "\n".join(up[:limit]) + (f"\n（另有 {len(up)-limit} 個沒列出）" if len(up) > limit else ""))
            if flat:
                parts.append("🟡 小跌但撐住\n" + "\n".join(flat[:limit]) + (f"\n（另有 {len(flat)-limit} 個沒列出）" if len(flat) > limit else ""))
            res_text = "\n\n".join(parts)

    if alert:
        # 急跌警報 + 當下的堅挺系名單合成一則，即時發
        msg = alert + (f"\n\n━━━━━━━━━━\n\n{res_text}" if res_text else "")
        queue(state, "525", msg, cfg, urgent=cfg.get("notify", {}).get("urgent_crash_alert", True))
    elif res_text:
        queue(state, "525", res_text)

    # 反彈系：先用 24h 高低點篩出「有可能急殺過」的幣，再抓 5 分 K 細看，避免一次抓 500 個幣的 K 線
    if active or not c["rebound_requires_market_crash"]:
        since = crash.get("since") if active else None
        try:
            btc5 = fut_klines("BTCUSDT", "5m", 600)
        except Exception as e:  # noqa: BLE001
            log("BTC 5 分 K 讀取失敗:", e)
            btc5 = None
        cand = [t for t in universe if t.get("high24") and 1 - t["low24"] / t["high24"] >= c["dump_min"] * 0.9]

        def work5(t):
            try:
                return t, rebound_525(fut_klines(t["fut"], "5m", 600), c, since, btc5)
            except Exception as e:  # noqa: BLE001
                log("525 錯誤", t["symbol"], e)
                return t, None

        with ThreadPoolExecutor(6) as ex:
            for t, r in ex.map(work5, cand):
                if r and should_send(state, f'reb:{t["symbol"]}:{r["low_ms"]}', now_ms, cfg):
                    # 先存起來，整點合成一份「反彈系名單」（依收回速度排序）
                    state.setdefault("rebound_rows", []).append({
                        "sym": t["symbol"], "fut": t["fut"], "drop": r["drop"], "btc": r["btc_drop"],
                        "min": r["rec_min"], "rec": r["rec_px"] / r["p0"] - 1, "low_ms": r["low_ms"]})


def rebound_report(rows, cfg):
    c = cfg["crash_525"]
    rows = sorted(rows, key=lambda r: r["min"])
    tiers = (("⚡ 1 小時內收回", 0, 60), ("🟢 1～2 小時收回", 61, 120), ("🟡 2～4 小時收回", 121, 10**9))
    parts = [f"🚀 <b>反彈系：急跌中跌得兇、又很快收回（{len(rows)} 個）</b>\n"
             f"發生什麼：大盤急跌時，這些幣急殺至少 {c['dump_min']*100:.0f}%（而且至少是同期 BTC 跌幅的 "
             f"{c.get('rebound_vs_btc', 2):g} 倍），卻在 {c['recover_hours']:g} 小時內把跌幅收回到只剩 "
             f"{c['recover_fraction']*100:.0f}% 以內（例：跌 12% 拉回到 -3% 以內）。\n"
             "怎麼看：收得越快越強，代表有主力在接，是 525 說的「強莊幣」候選。"]
    for name, lo, hi in tiers:
        sel = [r for r in rows if lo <= r["min"] <= hi]
        if sel:
            parts.append(name + "\n" + "\n".join(
                f'・<a href="https://www.binance.com/zh-TC/futures/{r["fut"]}">{r["sym"]}</a> '
                f'急殺 {pct(r["drop"])}（同期 BTC {pct(r["btc"])}）→ {minutes_txt(r["min"])}收回到 {pct(r["rec"])}'
                for r in sel[:12]) + (f"\n（另有 {len(sel) - 12} 個沒列出）" if len(sel) > 12 else ""))
    return "\n\n".join(parts)


# ---------------------------------------------------------------- 每小時彙整發送
CATEGORY = {
    "541": "🟦 <b>541 抓妖法則</b>（Alpha・BSC 觀察池）",
    "525": "🟥 <b>525 金鐘罩戰法</b>（全部幣安合約）",
}


def queue(state, cat, text, cfg=None, urgent=False, cap=True):
    """一般異動先存起來，整點再一起發（每小時一次，541 / 525 各一則）。
    urgent=True 的（急跌警報、541 進場訊號）立刻發，但每類每小時最多 urgent_max_per_hour 則，超過就併入整點。"""
    if urgent and cfg:
        limit = cfg.get("notify", {}).get("urgent_max_per_hour", 2)
        hour = datetime.now(timezone.utc).strftime("%Y-%m-%d %H")
        used = state.setdefault("urgent_used", {})
        if used.get("hour") != hour:
            used.clear()
            used["hour"] = hour
        if not cap or used.get(cat, 0) < limit:
            used[cat] = used.get(cat, 0) + 1
            tg_send(f"{CATEGORY[cat]}｜⚡ 即時通知\n\n{text}")
            return
    state.setdefault("outbox", {}).setdefault(cat, []).append(text)


def flush_outbox(state, cfg, now):
    local = now + timedelta(hours=cfg["timezone_offset_hours"])
    hour_key = local.strftime("%Y-%m-%d %H")
    if state.get("last_flush") == hour_key:
        return
    prev = state.get("last_flush")
    state["last_flush"] = hour_key
    outbox = state.get("outbox", {})
    if prev is None:
        return  # 第一次啟動：從下一個整點開始算
    if state.get("rebound_rows"):
        outbox.setdefault("525", []).append(rebound_report(state.pop("rebound_rows"), cfg))
    span = f"{(local - timedelta(hours=1)).strftime('%H:00')}–{local.strftime('%H:00')}"
    status = {"541": status_541(state), "525": status_525(state, cfg)}
    quiet = []
    for cat in ("541", "525"):
        items = outbox.get(cat) or []
        if not items:
            quiet.append(cat)
            continue
        head = f"{CATEGORY[cat]}\n⏰ {span} 的異動，共 {len(items)} 則\n{status[cat]}"
        tg_send(head + "\n\n" + "\n\n━━━━━━━━━━\n\n".join(items))
    if quiet:
        # 沒異動的類別合成一則簡短狀態，讓你知道 bot 還活著
        parts = [f"⏰ <b>每小時狀態｜{span}</b>"]
        for cat in quiet:
            parts.append(f"{CATEGORY[cat]}\n本小時沒有新訊號。\n{status[cat]}")
        tg_send("\n\n".join(parts))
    state["outbox"] = {}


def status_541(state):
    st = state.get("status541") or {}
    near = "、".join(f"{sym}（差 {gap*100:.1f}%）" for sym, gap in st.get("near", [])) or "—"
    return f"觀察池 {st.get('pool', '?')} 個；最接近 30 日新高：{near}"


def status_525(state, cfg):
    st = state.get("status525") or {}
    crash = state.get("crash_v2") or {}
    mood = "🚨 急跌模式中" if crash.get("active") else "大盤正常，金鐘罩待命"
    return (f"{mood}（BTC 比 24 小時高點低 {st.get('btc_dd', 0)*100:.1f}%，"
            f"山寨 24 小時中位數 {pct(st.get('alt_median', 0))}）")


# ---------------------------------------------------------------- digest / dedupe
def should_send(state, key, now_ms, cfg, hours=None):
    sent = state.setdefault("sent", {})
    h = hours if hours is not None else cfg["alert_cooldown_hours"]
    if key in sent and now_ms - sent[key] < h * HOUR:
        return False
    sent[key] = now_ms
    return True


def digest(pool_results, state, cfg, now, force=False):
    local = now + timedelta(hours=cfg["timezone_offset_hours"])
    day = local.strftime("%Y-%m-%d")
    if not force and (local.hour < cfg["digest_hour_local"] or state.get("last_digest") == day):
        return
    state["last_digest"] = day
    rows = sorted((t for t, _, _ in pool_results), key=lambda t: (-t.get("score", 0), t["fdv"]))
    prev = set(state.get("pool", []))
    cur = {t["symbol"] for t in rows}
    p = cfg["pool_541"]
    active, top = [], []
    for t in rows:
        sig = t.get("sig")
        if sig and sig["is_base"] and sig["is_pump"]:
            v = (state.get("vol541") or {}).get(t["symbol"])
            tag = "（✅ 帶量）" if v and v.get("ok") else "（⚠️ 沒帶量，疑似假突破）" if v else ""
            what = (f"從高點回落 {sig['pullback']*100:.0f}%" + ("，<b>符合進場訊號</b>" if v and v.get("ok") else "")
                    if sig["is_pullback"] else f"剛急拉 {pct(sig['pump'])} 創 30 天新高") + tag
            active.append(f'・<b>{t["symbol"]}</b>：{what}')
        if t.get("score", 0) >= 2:
            top.append(f'{"⭐" * t["score"]} <b>{t["symbol"]}</b>｜FDV {usd(t["fdv"])}｜比最高價低 {t.get("dd", 0)*100:.0f}%')
    added, removed = sorted(cur - prev), sorted(prev - cur)
    parts = [
        f"{CATEGORY['541']}\n📋 <b>每日觀察池｜{local.month}/{local.day}</b>\n"
        f"符合 541 全部必要條件的幣共 <b>{len(rows)}</b> 個"
        f"（Alpha 幣、有幣安合約、沒上幣安現貨、BSC 鏈、FDV {usd(p['fdv_min'])}～{usd(p['fdv_max'])}、"
        "<b>從沒上過 Upbit / Bithumb</b>）。\n"
        "⭐ 越多代表越符合 3 個加分項（底部盤整夠久、去年發的幣、歷史最高 FDV 不超過 10 億，滿分 3 顆）。\n"
        "FDV＝完全稀釋市值；比最高價低＝現價比歷史最高價跌了多少。",
        "🔥 <b>正在發動</b>\n" + ("\n".join(active) if active else "今天沒有幣出現「急拉創新高」的訊號。"),
        f"👀 <b>最值得盯（2 顆星以上，共 {len(top)} 個）</b>\n" + ("\n".join(top) if top else "目前沒有。"),
        f"其他 {len(rows) - len(top)} 個（1 顆星以下）沒列出。",
    ]
    excluded = state.get("korea_excluded", [])
    if excluded:
        parts.append(f"🇰🇷 FDV 符合但<b>上過韓國交易所</b>、依原則排除的 {len(excluded)} 個：{'、'.join(excluded)}")
    if prev and (added or removed):
        parts.append(f"🆕 新進觀察池：{'、'.join(added) or '無'}\n👋 移出觀察池：{'、'.join(removed) or '無'}")
    tg_send("\n\n".join(parts))
    state["pool"] = sorted(cur)


def prune(state, now_ms):
    sent = state.get("sent", {})
    for k in [k for k, v in sent.items() if now_ms - v > 7 * 24 * HOUR]:
        del sent[k]
    if "ath" in state:
        keep = set(state.get("pool", []))
        for k in [k for k in state["ath"] if keep and k not in keep]:
            del state["ath"][k]


# ---------------------------------------------------------------- main
def scan(force_digest=False):
    cfg = load_json(CONFIG_FILE, None)
    state = load_json(STATE_FILE, {})
    now = datetime.now(timezone.utc)
    now_ms = int(now.timestamp() * 1000)

    universe, futures_all, alt_median = fetch_universe(cfg)
    p = cfg["pool_541"]
    mem, korea_ok = korea_ever(state, now.strftime("%Y-%m-%d"))
    for t in universe:
        t["korea"] = korea_hit(t, mem)
    in_range = [t for t in universe if p["fdv_min"] <= t["fdv"] <= p["fdv_max"]]
    # 541 原則：只要上過 Upbit / Bithumb 就不能進觀察池
    pool = [t for t in in_range if not t["korea"]]
    state["korea_excluded"] = sorted(t["symbol"] for t in in_range if t["korea"])
    if not korea_ok and not mem["symbols"]:
        # 讀不到韓所資料又沒有歷史記錄：寧可這輪不發 541，也不要放錯幣進來
        log("韓所資料讀取失敗且無歷史記錄，本輪跳過 541")
        pool = []
    log(f"Alpha+BSC+合約+非現貨: {len(universe)}，FDV 範圍內 {len(in_range)}，"
        f"上過韓所排除 {len(in_range) - len([t for t in in_range if not t['korea']])}，"
        f"541 觀察池: {len(pool)}，山寨中位數 24h {pct(alt_median)}")

    pool_results = run_541(pool, state, cfg, now, now_ms)
    run_525(futures_all, alt_median, state, cfg, now_ms)
    digest(pool_results, state, cfg, now, force=force_digest)
    flush_outbox(state, cfg, now)
    prune(state, now_ms)
    save_state(state)
    log("完成")


def main():
    global DRY_RUN
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", type=int, metavar="SECONDS")
    ap.add_argument("--max-runtime", type=int, metavar="SECONDS", help="--loop 模式最多跑多久")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test-telegram", action="store_true")
    ap.add_argument("--digest-now", action="store_true")
    a = ap.parse_args()
    DRY_RUN = a.dry_run
    resolve_chat()
    if a.test_telegram:
        tg_send("✅ BSC 妖幣雷達連線成功")
        log("Telegram:", TG_STATS)
        return gh_annotate()
    if TG.get("new"):
        # 第一次找到發送對象：先打招呼，並立刻補發今天的日報
        tg_send("✅ <b>BSC 妖幣雷達已連線</b>\n每 2 分鐘掃描一次；有異動時每小時整點彙整發送，541 和 525 分開各一則；"
                "每天 09:00 發 541 觀察池日報。")
    first_digest = a.digest_now or TG.get("new", False)
    if a.loop:
        # 連續掃描；有 --max-runtime 時到時間就結束（GitHub Actions 接力用）
        deadline = time.time() + a.max_runtime if a.max_runtime else None
        while True:
            t0 = time.time()
            try:
                scan(force_digest=first_digest)
            except Exception as e:  # noqa: BLE001
                log("掃描失敗:", e)
            first_digest = False
            if deadline and time.time() + a.loop > deadline:
                break
            time.sleep(max(5, a.loop - (time.time() - t0)))
        return gh_annotate()
    scan(force_digest=first_digest)
    return gh_annotate()


if __name__ == "__main__":
    sys.exit(main())
