#!/usr/bin/env python3
"""525「市場急劇下跌」規則的標準案例檢查。改了 config.json 或 bot.py 之後跑：python tests/test_525.py

標準案例（你指定的「525 要的行情」）：
  2026-12-15 台灣 06:00：BTC 一小時急殺 2.3%（最低 45,030），離 24 小時高點 -5.6%，山寨同步下跌。
  → 這一刻就要觸發急跌警報，不能拖到 10:00。

反例（不能觸發）：
  2026-12-07 全天：BTC 先漲約 10% 再回落 5%，但山寨其實在漲，這是之前的誤報。
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import bot  # noqa: E402

FIXTURE = os.path.join(HERE, "fixtures", "market_2026-11-29_2026-12-15.json")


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

    if errors:
        print("\n❌ " + "\n❌ ".join(errors))
        return 1
    print("\n✅ 525 標準案例通過：12/15 06:00 會觸發，12/7 不會誤報")
    return 0


if __name__ == "__main__":
    sys.exit(main())
