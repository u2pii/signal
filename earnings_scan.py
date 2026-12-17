# -*- coding: utf-8 -*-
"""抓 stockanalysis 财报日历（关注列表）→ earnings.json

数据源：https://stockanalysis.com/_api/endpoints/earnings-calendar
本机和 GitHub Actions 都能直连（不需要梯子）。
字段：s 代码 / n 名称 / date 日期 / t 时间(amc=盘后 bmo=盘前) /
      e 预期EPS / eg EPS同比% / r 预期营收 / rg 营收同比% / m 市值
"""
import json
import sys
import time
import urllib.request
from datetime import datetime, timezone, timedelta

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
BJ = timezone(timedelta(hours=8))
UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json",
}
URL = "https://stockanalysis.com/_api/endpoints/earnings-calendar"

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


def main():
    d = get(URL)
    weeks = ((d.get("data") or {}).get("weeks")) or []
    items = []
    for w in weeks:
        for day in w.get("days") or []:
            date = day.get("date")
            for s in day.get("symbols") or []:
                sym = (s.get("s") or "").upper()
                if sym not in WATCH:
                    continue
                items.append({
                    "s": sym,
                    "n": s.get("n") or "",
                    "date": date,
                    "t": s.get("t") or "",
                    "e": s.get("e"),
                    "eg": s.get("eg"),
                    "r": s.get("r"),
                    "rg": s.get("rg"),
                    "mcap": s.get("m"),
                    "idx": s.get("i") or [],
                })
    items.sort(key=lambda x: (x["date"] or "", x["s"]))
    out = {
        "updated": datetime.now(BJ).strftime("%Y-%m-%d %H:%M"),
        "ts": int(time.time() * 1000),
        "source": "stockanalysis.com",
        "watch": WATCH,
        "items": items,
    }
    with open("earnings.json", "w", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    print("写 earnings.json，%d 条" % len(items))
    for it in items:
        print("  %s %-6s %s EPS估=%s" % (it["date"], it["s"], it["t"], it["e"]))


if __name__ == "__main__":
    main()
