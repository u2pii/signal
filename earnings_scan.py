# -*- coding: utf-8 -*-
"""抓 Nasdaq 财报日历（关注列表）→ earnings.json

在 GitHub Actions 上跑（国内直连 nasdaq 不通）。
覆盖：过去 2 天（已公布，含实际 EPS）+ 未来 7 天（预告）。
"""
import json
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
BJ = timezone(timedelta(hours=8))
UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json",
}

# 关注的票：科技 + 币安股票代币对应的美股
WATCH = ["NVDA", "TSLA", "AAPL", "MSFT", "AMD", "TSM", "META", "GOOGL",
         "COIN", "AMZN", "MSTR", "MU", "AVGO", "NFLX", "ORCL", "SMCI"]


def get(url, timeout=25):
    last = None
    for _ in range(3):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except Exception as e:
            last = e
            time.sleep(2)
    raise last


def num(s):
    if s is None:
        return None
    try:
        return float(str(s).replace("$", "").replace(",", "").replace("%", "").strip())
    except Exception:
        return None


def fetch_day(date_str):
    d = get("https://api.nasdaq.com/api/calendar/earnings?date=" + date_str)
    rows = ((d.get("data") or {}).get("rows")) or []
    out = []
    for r in rows:
        sym = (r.get("symbol") or "").strip().upper()
        if sym not in WATCH:
            continue
        out.append({
            "s": sym,
            "n": r.get("companyName") or "",
            "time": r.get("time") or "",
            "eps": num(r.get("eps")),
            "epsForecast": num(r.get("epsForecast")),
            "surprise": num(r.get("surprise")),
            "lastYearEPS": num(r.get("lastYearEPS")),
            "mcap": r.get("marketCap") or "",
        })
    return out


def main():
    today = datetime.now(BJ).date()
    days = []
    for off in range(-2, 8):
        ds = (today + timedelta(days=off)).strftime("%Y-%m-%d")
        try:
            items = fetch_day(ds)
        except Exception as e:
            print("fail", ds, str(e)[:60])
            continue
        days.append({"date": ds, "offset": off, "items": items})
        if items:
            print(ds, len(items), [(x["s"], x["time"], x["eps"], x["epsForecast"]) for x in items])

    out = {
        "updated": datetime.now(BJ).strftime("%Y-%m-%d %H:%M"),
        "ts": int(time.time() * 1000),
        "watch": WATCH,
        "days": days,
    }
    with open("earnings.json", "w", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    n = sum(len(d["items"]) for d in days)
    print("写 earnings.json，%d 条" % n)


if __name__ == "__main__":
    main()
