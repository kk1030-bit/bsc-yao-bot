#!/usr/bin/env python3
"""525「市場急劇下跌」規則的標準案例檢查。改了 config.json 或 bot.py 之後跑：python tests/test_525.py

標準案例（你指定的「525 要的行情」）：
  2026-12-15 台灣 06:00：BTC 一小時急殺 2.3%（最低 45,030），離 24 小時高點 -5.6%，山寨同步下跌。
  → 這一刻就要觸發急跌警報，不能拖到 10:00。

反例（不能觸發）：
  2026-12-07 全天：BTC 先漲約 10% 再回落 5%，但山寨其實在漲，這是之前的誤報。

反彈系標準案例（同一場 12/15 急跌）：
  要抓到：MANTRA、POWER、SKYAI、PREDICT（急殺比 BTC 兇，4 小時內收回到跌幅 1/4 以內）
  不能抓：急殺後沒收回的（ZEC、DUSK），只是跟著大盤小跌的（XRP、LTC）
"""
from datetime import datetime, timedelta, timezone
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import bot  # noqa: E402

FIXTURE = os.path.join(HERE, "fixtures", "market_2026-11-29_2026-12-15.json")
REBOUND_FIXTURE = os.path.join(HERE, "fixtures", "rebound_2026-12-15.json")


def tw_ms(s):
    return int((datetime.strptime(s, "%Y-%m-%d %H:%M") - timedelta(hours=8)).replace(tzinfo=timezone.utc).timestamp() * 1000)


def rebound_check(c):
    """模擬 bot 從急跌開始每 10 分鐘掃一次，看哪些幣會被反彈系抓到。"""
    fx = json.load(open(REBOUND_FIXTURE))
    since, end = tw_ms(fx["crash_since_tw"]), tw_ms(fx["replay_until_tw"])
    btc = [tuple(r) for r in fx["btc"]]
    caught = {}
    for sym, k in fx["coins"].items():
        k = [tuple(r) for r in k]
        for now in range(since, end, 600_000):
            r = bot.rebound_525([x for x in k if x[0] <= now], c, since, [x for x in btc if x[0] <= now])
            if r:
                caught[sym] = r
                break
    return fx, caught


def replay():
    c = json.load(open(os.path.join(os.path.dirname(HERE), "config.json")))["crash_525"]
    rows = json.load(open(FIXTURE))["rows"]
    out = []
    for i in range(24, len(rows)):
        am = rows[i]["alt_median_24h"]
        if am is None:
            continue
        btc = [(r["t"], r["o"], r["h"], r["l"], r["c"]) for r in rows[i - 24:i + 1]]
        hit, dd, ch2, _, why = bot.crash_trigger(btc, am, c)
        out.append((rows[i]["tw"], hit, why, rows[i]["t"]))
    return out


def main():
    res = replay()
    fired = {tw for tw, hit, _, _ in res if hit}
    errors = []
    if "2026-12-15 06:00" not in fired:
        errors.append("標準案例 2026-12-15 06:00 沒有觸發急跌警報")
    if any(tw.startswith("2026-12-15") and tw < "2026-12-15 06:00" for tw in fired):
        errors.append("2026-12-15 急殺之前就觸發了（太敏感）")
    bad = sorted(tw for tw in fired if tw.startswith("2026-12-07"))
    if bad:
        errors.append(f"2026-12-07 的誤報又出現了：{bad}")

    # 列出整段期間的觸發事件（距離上次觸發 12 小時以上才算新事件），方便看規則有沒有變吵
    events, last_t = [], None
    for tw, hit, why, t in res:
        if hit:
            if last_t is None or t - last_t > 12 * 3600_000:
                events.append((tw, why))
            last_t = t
    print(f"回測期間觸發的急跌事件（共 {len(events)} 次）：")
    for tw, why in events:
        print(f"  {tw}  {why}")

    c = json.load(open(os.path.join(os.path.dirname(HERE), "config.json")))["crash_525"]
    fx, caught = rebound_check(c)
    print("\n反彈系（12/15 急跌）：")
    for sym in fx["positive"] + fx["negative"]:
        r = caught.get(sym)
        mark = "抓到" if r else "沒抓"
        detail = f"急殺 {r['drop']*100:.1f}%（同期 BTC {r['btc_drop']*100:.1f}%），{r['rec_min']} 分鐘收回" if r else ""
        print(f"  {'要抓' if sym in fx['positive'] else '不能抓'} {sym:8} → {mark} {detail}")
    for sym in fx["positive"]:
        if sym not in caught:
            errors.append(f"反彈系標準案例 {sym} 沒有抓到")
    for sym in fx["negative"]:
        if sym in caught:
            errors.append(f"反彈系不該抓 {sym}（沒收回或只是跟大盤跌）")

    # 541 量能判斷（突破那根 15 分 K 要 10 倍量）
    s541 = json.load(open(os.path.join(os.path.dirname(HERE), "config.json")))["signal_541"]
    print("\n541 量能判斷：")
    for case in json.load(open(os.path.join(HERE, "fixtures", "volume_541.json")))["cases"]:
        v = bot.volume_check([tuple(x) for x in case["k15"]], case["breakout_hour_ms"], case["prior_30d_high"], s541)
        got = bool(v and v["ok"])
        print(f"  {case['symbol']:8} {v['ratio'] if v else 0:6.1f} 倍 → {'帶量' if got else '假突破'}（應為 {'帶量' if case['expect_real'] else '假突破'}）")
        if got != case["expect_real"]:
            errors.append(f"541 量能判斷 {case['symbol']} 判錯")

    if errors:
        print("\n❌ " + "\n❌ ".join(errors))
        return 1
    print("\n✅ 541 量能判斷正確；525 標準案例通過：12/15 06:00 會觸發急跌警報、12/7 不會誤報；反彈系抓對幣")
    return 0


if __name__ == "__main__":
    sys.exit(main())
