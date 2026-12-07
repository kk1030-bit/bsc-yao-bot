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
BITHUMB = "https://api.bithumb.com/public/ticker/ALL_KRW"

HOUR = 3600_000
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


def money(x):
    if x >= 1e9:
        return f"${x/1e9:.2f}B"
    if x >= 1e6:
        return f"${x/1e6:.1f}M"
    return f"${x/1e3:.0f}K"


def pct(x):
    return f"{x*100:+.1f}%"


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
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=body)
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                json.load(r)
            TG_STATS["sent"] += 1
        except urllib.error.HTTPError as e:
            try:
                desc = json.load(e).get("description", "")
            except ValueError:
                desc = ""
            TG_STATS["errors"].append(f"HTTP {e.code} {desc}")
        except Exception as e:  # noqa: BLE001
            TG_STATS["errors"].append(type(e).__name__)
        time.sleep(1)


TG_STATS = {"sent": 0, "errors": []}
TG = {"chat": os.environ.get("TG_CHAT_ID") or "", "auto": False, "found": 0}


def resolve_token():
    """TG_BOT_TOKEN 沒讀到時，從其他 Secret 裡找長得像 Telegram Token 的值（名稱填錯的備援）。只記名稱，不印值。"""
    import re
    try:
        secrets = json.loads(os.environ.pop("ALL_SECRETS", "") or "{}")
    except ValueError:
        secrets = {}
    names = sorted(k for k in secrets if k.lower() != "github_token")
    TG["secret_names"] = names
    if os.environ.get("TG_BOT_TOKEN"):
        return
    for k in names:
        v = str(secrets[k]).strip()
        if re.fullmatch(r"\d{6,12}:[A-Za-z0-9_-]{30,}", v):
            os.environ["TG_BOT_TOKEN"] = v
            TG["token_from"] = k
            break
    if not TG["chat"]:
        for k in names:
            v = str(secrets[k]).strip()
            if re.fullmatch(r"-100\d{6,}|@[A-Za-z0-9_]{5,}", v):
                TG["chat"] = v
                TG["chat_from"] = k
                break


def resolve_chat():
    """沒設定 TG_CHAT_ID 時，從機器人收到的更新裡找它所在的頻道，找到後記在狀態檔。"""
    token = os.environ.get("TG_BOT_TOKEN")
    if TG["chat"] or not token:
        return
    state = load_json(STATE_FILE, {})
    if state.get("tg_chat"):
        TG.update(chat=state["tg_chat"], auto=True)
        return
    try:
        url = f"https://api.telegram.org/bot{token}/getUpdates"
        with urllib.request.urlopen(url, timeout=25) as r:
            updates = json.load(r).get("result", [])
    except Exception as e:  # noqa: BLE001  （不印網址，避免帶出 token）
        TG_STATS["errors"].append(f"getUpdates {type(e).__name__} {getattr(e, 'code', '')}")
        return
    rank = {"channel": 0, "supergroup": 1, "group": 1, "private": 2}
    chats = {}
    for u in updates:
        for key in ("my_chat_member", "channel_post", "edited_channel_post", "message"):
            c = (u.get(key) or {}).get("chat")
            if c and c.get("type") in rank:
                chats[c["id"]] = c
    TG["found"] = len(chats)
    if chats:
        best = min(chats.values(), key=lambda c: rank[c["type"]])
        TG.update(chat=str(best["id"]), auto=True)
        state["tg_chat"] = TG["chat"]
        save_state(state)


def gh_annotate():
    """在 GitHub Actions 裡把發送結果寫成註記，並在 Telegram 設定有問題時讓這次執行失敗。"""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return 0
    diag = os.environ.get("TG_DIAG", "")
    names = ", ".join(TG.get("secret_names", [])) or "（無）"
    if not os.environ.get("TG_BOT_TOKEN"):
        # 只發警告不算失敗，免得每 5 分鐘寄一封失敗通知信
        print(f"::warning title=Telegram::TG_BOT_TOKEN 沒設定，訊息沒有發出（{diag}；這個 repo 的 Secret 名稱：{names}）", flush=True)
        return 0
    if TG.get("token_from"):
        print(f"::notice title=Telegram::Token 是從 Secret「{TG['token_from']}」讀到的，建議改名為 TG_BOT_TOKEN", flush=True)
    if not TG["chat"] and not TG_STATS["errors"]:
        print("::warning title=Telegram::Token 有讀到，但找不到頻道：請把機器人加成頻道管理員，"
              "再到頻道隨便發一則訊息（或設定 TG_CHAT_ID）", flush=True)
        return 0
    if TG["auto"] and not TG_STATS["errors"]:
        print("::notice title=Telegram::沒設定 TG_CHAT_ID，已自動使用機器人所在的頻道", flush=True)
    if TG_STATS["errors"]:
        errs = "; ".join(sorted(set(TG_STATS["errors"])))
        print(f"::error title=Telegram::成功 {TG_STATS['sent']} 則，失敗 {len(TG_STATS['errors'])} 則：{errs}", flush=True)
        return 1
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
        f'<a href="https://www.binance.com/zh-TC/futures/{fut}">合約</a> · '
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
    for s in fut_info:
        if s["quoteAsset"] == "USDT" and s["contractType"] == "PERPETUAL" and s["status"] == "TRADING":
            fut_by_base[s["baseAsset"]] = s["symbol"]
    spot_bases = {s["baseAsset"] for s in spot_info if s["status"] == "TRADING"}

    korea = set()
    try:
        korea |= {m["market"].split("-", 1)[1] for m in http_json(UPBIT)}
    except Exception as e:  # noqa: BLE001
        log("Upbit 讀取失敗:", e)
    try:
        korea |= {k for k in http_json(BITHUMB)["data"] if k != "date"}
    except Exception as e:  # noqa: BLE001
        log("Bithumb 讀取失敗:", e)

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
                "korea": sym in korea,
                "chg24": fnum(tickers[fut]["priceChangePercent"]) / 100,
                "qvol24": fnum(tickers[fut]["quoteVolume"]),
            }
        )
    alt_changes = [
        fnum(t["priceChangePercent"]) / 100
        for s, t in tickers.items()
        if s.endswith("USDT") and fnum(t["quoteVolume"]) > 5e6
    ]
    return out, (statistics.median(alt_changes) if alt_changes else 0.0)


def fut_klines(symbol, interval, limit):
    rows = http_json(f"{FAPI}/klines?symbol={urllib.parse.quote(symbol)}&interval={interval}&limit={limit}")
    # [openTime, open, high, low, close]
    return [(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])) for r in rows]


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
    items.append(("沒上韓所", not t["korea"]))
    ath_price = ath["ath"] if ath else 0
    dd = 1 - t["price"] / ath_price if ath_price else 0
    days = ath["daily"][-(b["bottom_days"] + 3):-3] if ath else []
    rng = max(r[1] for r in days) / max(min(r[2] for r in days), 1e-18) if days else 99
    items.append(("底部調整很久", dd >= b["bottom_min_drawdown_from_ath"] and rng <= b["bottom_max_range"]))
    launch_ms = min(x for x in (t["listing_ms"], ath["first_ms"] if ath else 0) if x) if (t["listing_ms"] or ath) else 0
    launch_year = datetime.fromtimestamp(launch_ms / 1000, timezone.utc).year if launch_ms else 0
    items.append((f"去年發的幣({launch_year})", launch_year == now.year - 1))
    fdv_ath = t["fdv"] * ath_price / t["price"] if ath_price else 0
    items.append((f"FDV 歷史高 {money(fdv_ath)} ≤ {money(b['fdv_ath_max'])}", 0 < fdv_ath <= b["fdv_ath_max"]))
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
            items[1] = ("底部調整很久", base_dd >= cfg["bonus_541"]["bottom_min_drawdown_from_ath"])
        t["bonus"] = items
        t["score"] = sum(1 for _, ok in items if ok)
        t["dd"] = dd
        t["fdv_ath"] = fdv_ath
        t["sig"] = sig
        if not sig or not (sig["is_base"] and sig["is_pump"]) or t["score"] < s["min_bonus_score"]:
            continue
        # 同一波拉升只推一次：每個幣在 breakout_lookback_hours 內只發一次新高、一次回調
        ev, cd = t["symbol"], s["breakout_lookback_hours"]
        bonus_txt = "\n".join(f'{"✅" if ok else "▫️"} {name}' for name, ok in items)
        head = (
            f'<b>${t["symbol"]}</b> ({t["name"]})  加分 {t["score"]}/4\n'
            f'現價 {t["price"]:.6g} · FDV {money(t["fdv"])} · 24h {pct(t["chg24"])}\n'
            f'底部振幅 {sig["base_range"]:.2f}x · 拉升 {pct(sig["pump"])} · 距 ATH {pct(-dd)}\n'
        )
        new_bo = should_send(state, "bo:" + ev, now_ms, cfg, hours=cd)
        if new_bo and not sig["is_pullback"]:
            tg_send(f"🎯 <b>541 異動：創 30 日新高</b>\n{head}{bonus_txt}\n{links(t)}\n"
                    f'<code>{t["contract"]}</code>\n⏳ 等回調再看')
        if sig["is_pullback"] and should_send(state, "pb:" + ev, now_ms, cfg, hours=cd):
            tg_send(f"🔥 <b>541 信號：突破後回調</b>\n{head}"
                    f'高點 {sig["peak"]:.6g} → 現價回調 {pct(-sig["pullback"])}（底部上緣 {sig["base_hi"]:.6g}）\n'
                    f"{bonus_txt}\n{links(t)}\n<code>{t['contract']}</code>")
    return results


# ---------------------------------------------------------------- 525
def market_state(alt_median, state, cfg, now_ms):
    c = cfg["crash_525"]
    btc = fut_klines("BTCUSDT", "1h", 25)
    peak_i, dd = 0, 0.0
    for i in range(len(btc)):
        pi = max(range(0, i + 1), key=lambda j: btc[j][2])
        d = 1 - btc[i][3] / btc[pi][2]
        if d > dd:
            dd, peak_i = d, pi
    # BTC 從 24h 高點回撤夠深且山寨普跌，或山寨中位數直接大跌，才算「市場急劇下跌」
    triggered = (dd >= c["btc_drawdown_trigger"] and alt_median < 0) or alt_median <= c["alt_median_24h_trigger"]
    crash = state.setdefault("crash", {})
    if triggered:
        if not crash.get("active"):
            crash.update(active=True, since=now_ms, ref_ms=btc[peak_i][0], id=str(now_ms))
            tg_send(f"🚨 <b>市場急跌模式啟動</b>\nBTC 24h 內最大回撤 {pct(-dd)} · 山寨中位數 24h {pct(alt_median)}\n"
                    "開始用 525 金鐘罩篩強莊幣")
        crash["last_trigger"] = now_ms
    elif crash.get("active") and now_ms - crash.get("last_trigger", 0) > c["active_hours"] * HOUR:
        crash["active"] = False
        tg_send("✅ 市場急跌模式結束")
    return crash, dd


def rebound_525(k5, c):
    """5m K 線：24h 內暴跌，低點後 4 小時內收復到跌幅的 25% 以內。"""
    day = 288
    if len(k5) < day * 2:
        return None
    recent = k5[-day:]
    off = len(k5) - day
    low_i = off + min(range(len(recent)), key=lambda i: recent[i][3])
    low = k5[low_i][3]
    p0 = max(r[2] for r in k5[max(0, low_i - day):low_i + 1])
    drop = low / p0 - 1
    if drop > -c["dump_min"]:
        return None
    target = p0 * (1 + drop * c["recover_fraction"])
    bars = int(c["recover_hours"] * 12)
    for j in range(low_i + 1, min(len(k5), low_i + bars + 1)):
        if k5[j][4] >= target:
            return {"drop": drop, "p0": p0, "low": low, "low_ms": k5[low_i][0],
                    "rec_min": (j - low_i) * 5, "rec_px": k5[j][4], "now_dd": k5[-1][4] / p0 - 1}
    return None


def run_525(universe, alt_median, state, cfg, now_ms):
    c = cfg["crash_525"]
    crash, btc_dd = market_state(alt_median, state, cfg, now_ms)
    active = crash.get("active")

    # 坚挺系：急跌期間，從 BTC 高點時刻到現在，逆勢上漲或跌幅不超過 -5%
    if active:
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
        new = [x for x in strong if should_send(state, f'res:{crash["id"]}:{x[0]["symbol"]}', now_ms, cfg, hours=c["active_hours"])]
        if new:
            lines = [f'{"🟢" if ch >= 0 else "🟡"} <b>${t["symbol"]}</b> {pct(ch)} · FDV {money(t["fdv"])} · '
                     f'<a href="https://www.binance.com/zh-TC/futures/{t["fut"]}">合約</a>' for t, ch in new]
            tg_send("🛡️ <b>525 坚挺系</b>（急跌中逆勢或跌幅 ≤ 5%）\n"
                    f"BTC 回撤 {pct(-btc_dd)}，以下幣種自 BTC 高點起算：\n" + "\n".join(lines))

    # 反弹系
    if active or not c["rebound_requires_market_crash"]:
        def work5(t):
            try:
                return t, rebound_525(fut_klines(t["fut"], "5m", 600), c)
            except Exception as e:  # noqa: BLE001
                log("525 錯誤", t["symbol"], e)
                return t, None

        with ThreadPoolExecutor(6) as ex:
            for t, r in ex.map(work5, universe):
                if r and should_send(state, f'reb:{t["symbol"]}:{r["low_ms"]}', now_ms, cfg):
                    tg_send(
                        f'🚀 <b>525 反弹系 ${t["symbol"]}</b>\n'
                        f'暴跌 {pct(r["drop"])}（{r["p0"]:.6g} → {r["low"]:.6g}）\n'
                        f'{r["rec_min"]} 分鐘內收復到 {pct(r["rec_px"]/r["p0"]-1)}（門檻 {pct(r["drop"]*c["recover_fraction"])}）\n'
                        f'目前 {pct(r["now_dd"])} · FDV {money(t["fdv"])}\n{links(t)}'
                    )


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
    lines = []
    for t in rows:
        sig = t.get("sig")
        tag = ""
        if sig and sig["is_base"] and sig["is_pump"]:
            tag = " 🔥回調中" if sig["is_pullback"] else " 🎯新高"
        lines.append(f'{"⭐" * t.get("score", 0) or "·"} <b>{t["symbol"]}</b> FDV {money(t["fdv"])} '
                     f'(ATH {money(t.get("fdv_ath", 0))}) 距高 {pct(-t.get("dd", 0))}{"" if not t["korea"] else " 🇰🇷"}{tag}')
    added, removed = sorted(cur - prev), sorted(prev - cur)
    head = f"📋 <b>541 觀察池日報 {day}</b>（{len(rows)} 個，⭐=加分項）\n"
    if prev:
        head += f"新進：{', '.join(added) or '無'}\n移出：{', '.join(removed) or '無'}\n"
    tg_send(head + "\n".join(lines))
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

    universe, alt_median = fetch_universe(cfg)
    p = cfg["pool_541"]
    pool = [t for t in universe if p["fdv_min"] <= t["fdv"] <= p["fdv_max"]]
    log(f"Alpha+BSC+合約+非現貨: {len(universe)}，541 觀察池: {len(pool)}，山寨中位數 24h {pct(alt_median)}")

    pool_results = run_541(pool, state, cfg, now, now_ms)
    run_525(universe, alt_median, state, cfg, now_ms)
    digest(pool_results, state, cfg, now, force=force_digest)
    prune(state, now_ms)
    save_state(state)
    log("完成")


def main():
    global DRY_RUN
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", type=int, metavar="SECONDS")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test-telegram", action="store_true")
    ap.add_argument("--digest-now", action="store_true")
    a = ap.parse_args()
    DRY_RUN = a.dry_run
    resolve_token()
    resolve_chat()
    if a.test_telegram:
        tg_send("✅ BSC 妖幣雷達連線成功")
        log("Telegram:", TG_STATS)
        return gh_annotate()
    if a.loop:
        while True:
            try:
                scan()
            except Exception as e:  # noqa: BLE001
                log("掃描失敗:", e)
            if TG_STATS["errors"]:
                log("Telegram 發送失敗:", TG_STATS["errors"])
                TG_STATS["errors"].clear()
            time.sleep(a.loop)
    scan(force_digest=a.digest_now)
    return gh_annotate()


if __name__ == "__main__":
    sys.exit(main())
