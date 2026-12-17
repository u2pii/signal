# -*- coding: utf-8 -*-
"""双线（4h 六均线密集突破）模拟仓 · 稳健 2% / 激进 20%

规则（币哥那套，按我们之前回的测口径）：
  - 4h 六均线：MA20/60/120 + EMA20/60/120
  - 密集：前一根六线极差 < 2%
  - 突破：这一根收盘 > 密集区上沿（做多）或 < 下沿（做空）
  - 止损：密集区另一侧（做多放下沿，做空放上沿）
  - 止盈：3 倍风险（固定 3R）
  - 时间止损：最多持有 90 根 4h（15 天）
  - 方向过滤：只做「逆势」（与日线 MA120 方向相反）

状态：paper_shuang_state.json / paper_shuang_aggr_state.json
"""
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone, timedelta

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE = os.environ.get("PAPER_BASE") or os.path.dirname(os.path.abspath(__file__))
LOGDIR = os.path.join(BASE, "logs")
os.makedirs(LOGDIR, exist_ok=True)

BJ = timezone(timedelta(hours=8))
UA = {"User-Agent": "Mozilla/5.0"}
SPOT = ["https://data-api.binance.vision", "https://api.binance.com"]

COINS = ["SOL", "DOGE", "BNB", "ADA", "BTC", "ETH"]
THR = 2.0          # 六线极差 < 2%
MAX_HOLD = 90      # 4h 根数
R_TARGET = 3.0
MAX_POS = 2
INIT_EQUITY = 680.0
COUNTER_ONLY = True

PROFILES = [
    {"key": "shuang_main", "name": "双线稳健", "state": "paper_shuang_state.json",
     "risk": 0.02, "lev": 3, "target": None, "fail": None},
    {"key": "shuang_aggr", "name": "双线激进", "state": "paper_shuang_aggr_state.json",
     "risk": 0.20, "lev": 10, "target": 2.0, "fail": 0.5},
]


def log(msg, fh=None):
    line = "[%s] %s" % (datetime.now(BJ).strftime("%H:%M:%S"), msg)
    print(line)
    if fh:
        fh.write(line + "\n")
        fh.flush()


def now_str():
    return datetime.now(BJ).strftime("%Y-%m-%d %H:%M")


def get_json(url, retries=3, timeout=25):
    last = None
    for _ in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            last = e
            time.sleep(2)
    raise last


def klines(sym, interval="4h", limit=600):
    for base in SPOT:
        try:
            raw = get_json("%s/api/v3/klines?symbol=%sUSDT&interval=%s&limit=%d"
                           % (base, sym, interval, limit))
            return [{"t": int(k[0]), "o": float(k[1]), "h": float(k[2]),
                     "l": float(k[3]), "c": float(k[4])} for k in raw]
        except Exception:
            continue
    raise RuntimeError("行情取不到 " + sym)


def sma(v, n):
    out, s = [], 0.0
    for i, x in enumerate(v):
        s += x
        if i >= n:
            s -= v[i - n]
        out.append(s / n if i >= n - 1 else None)
    return out


def ema(v, n):
    k = 2.0 / (n + 1)
    out, p = [], None
    for x in v:
        p = x if p is None else x * k + p * (1 - k)
        out.append(p)
    return out


def build(sym):
    b4 = klines(sym, "4h", 600)
    cl = [b["c"] for b in b4]
    M = [sma(cl, 20), sma(cl, 60), sma(cl, 120),
         ema(cl, 20), ema(cl, 60), ema(cl, 120)]
    meta = []
    for i in range(len(b4)):
        v = [m[i] for m in M]
        if any(x is None for x in v):
            meta.append(None)
        else:
            meta.append({"hi": max(v), "lo": min(v),
                         "spread": (max(v) - min(v)) / cl[i] * 100})
    b1 = klines(sym, "1d", 200)
    c1 = [b["c"] for b in b1]
    dma = sma(c1, 120)
    trend = 1 if (dma and dma[-1] and c1[-1] > dma[-1]) else -1
    return b4, meta, trend


def load_state(path, prof):
    if os.path.exists(path):
        try:
            st = json.load(open(path, encoding="utf-8"))
            st.setdefault("init_equity", INIT_EQUITY)
            st.setdefault("cash", INIT_EQUITY)
            st.setdefault("positions", [])
            st.setdefault("closed", [])
            st.setdefault("last_scan_ts", 0)
            return st
        except Exception:
            pass
    return {"init_equity": INIT_EQUITY, "cash": INIT_EQUITY,
            "positions": [], "closed": [], "created": now_str(),
            "last_scan_ts": 0, "profile": prof["key"],
            "risk_pct": prof["risk"], "lev": prof["lev"],
            "target": prof["target"], "fail": prof["fail"],
            "filter": "counter_only" if COUNTER_ONLY else "both"}


def save_state(path, st):
    st["updated"] = now_str()
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)


def equity_of(st):
    eq = st.get("cash", st.get("init_equity", INIT_EQUITY))
    for p in st.get("positions", []):
        eq += (p.get("cur", p["entry"]) - p["entry"]) * p["qty"] * (1 if p["dir"] == "L" else -1)
    return eq


def run_profile(prof):
    path = os.path.join(BASE, prof["state"])
    fh = open(os.path.join(LOGDIR, "paper_%s_%s.log"
                           % (prof["key"], datetime.now(BJ).strftime("%Y%m%d"))), "a", encoding="utf-8")
    log("=" * 56, fh)
    st = load_state(path, prof)
    init = st.get("init_equity", INIT_EQUITY)
    log("[%s] 双线模拟仓 · %s · 初始 %.2f" % (prof["name"], now_str(), init), fh)
    if st.get("finished"):
        log("  已结束：%s" % st.get("finish_reason", ""), fh)
        fh.close()
        return

    # 先取数据
    data = {}
    for sym in COINS:
        try:
            b4, meta, trend = build(sym)
            data[sym] = {"b4": b4, "meta": meta, "trend": trend}
        except Exception as e:
            log("  %s 取数失败: %s" % (sym, str(e)[:60]), fh)

    now_ts = int(time.time() * 1000)

    # 1) 更新持仓（看入场之后的 K 线）
    for p in list(st.get("positions", [])):
        d = data.get(p["sym"])
        if not d:
            continue
        b4 = d["b4"]
        bars = [b for b in b4 if b["t"] > p.get("entry_ts", 0) and b["t"] <= now_ts]
        exited = None
        for b in bars:
            if p["dir"] == "L":
                if b["l"] <= p["sl"]:
                    exited = ("止损", p["sl"]); break
                if b["h"] >= p["tp"]:
                    exited = ("止盈", p["tp"]); break
            else:
                if b["h"] >= p["sl"]:
                    exited = ("止损", p["sl"]); break
                if b["l"] <= p["tp"]:
                    exited = ("止盈", p["tp"]); break
        if not exited:
            # 时间止损
            cnt = len(bars)
            if cnt >= MAX_HOLD:
                exited = ("时间止损", bars[-1]["c"] if bars else p["entry"])
        if not exited:
            last = bars[-1]["c"] if bars else p["entry"]
            p["cur"] = last
            pnl = (last - p["entry"]) * p["qty"] * (1 if p["dir"] == "L" else -1)
            log("  持有 %s %s 现价 %.4f 止损 %.4f 止盈 %.4f 浮盈 %+.2fU"
                % (p["sym"], "多" if p["dir"] == "L" else "空", last, p["sl"], p["tp"], pnl), fh)
            continue

        why, px = exited
        pnl = (px - p["entry"]) * p["qty"] * (1 if p["dir"] == "L" else -1)
        st["cash"] = st.get("cash", init) + pnl
        st["closed"].append({
            "sym": p["sym"], "dir": p["dir"], "entry": p["entry"], "exit": px,
            "qty": p["qty"], "pnl": round(pnl, 2),
            "r": round(pnl / p["risk"], 2) if p.get("risk") else 0,
            "open": p.get("date"), "close": now_str(), "reason": why})
        st["positions"].remove(p)
        log("  平仓 %s %s %.4f → %.4f 盈亏 %+.2fU（%s）"
            % (p["sym"], "多" if p["dir"] == "L" else "空", p["entry"], px, pnl, why), fh)

    # 2) 找新信号（只处理 last_scan_ts 之后的已收盘 K 线）
    last_scan = st.get("last_scan_ts", 0)
    if last_scan == 0:
        # 第一次跑：只看最近 6 根，不追历史
        newest = max([d["b4"][-1]["t"] for d in data.values() if d["b4"]], default=now_ts)
        last_scan = newest - 6 * 4 * 3600 * 1000
        st["last_scan_ts"] = last_scan

    eq = equity_of(st)
    for sym, d in data.items():
        if any(p["sym"] == sym for p in st.get("positions", [])):
            continue
        if len(st.get("positions", [])) >= MAX_POS:
            break
        b4, meta, trend = d["b4"], d["meta"], d["trend"]
        # 只处理 last_scan 之后的 bar（最后一根未收盘的不算）
        for i in range(len(b4) - 1, 0, -1):
            if b4[i]["t"] <= last_scan:
                break
            if i >= len(b4) - 1:
                continue  # 当前未收盘
            pm = meta[i - 1] if i - 1 < len(meta) else None
            if not pm or pm["spread"] > THR:
                continue
            if b4[i]["c"] > pm["hi"]:
                side = 1
            elif b4[i]["c"] < pm["lo"]:
                side = -1
            else:
                continue
            # 方向过滤
            if COUNTER_ONLY and side == trend:
                continue
            entry = b4[i]["c"]
            sl = pm["lo"] if side == 1 else pm["hi"]
            risk_dist = abs(entry - sl)
            if risk_dist <= 0:
                continue
            risk_usd = eq * prof["risk"]
            qty = risk_usd / risk_dist
            notional = qty * entry
            margin = notional / prof["lev"]
            tp = entry + R_TARGET * risk_dist if side == 1 else entry - R_TARGET * risk_dist
            pos = {"sym": sym, "dir": "L" if side == 1 else "S",
                   "entry": entry, "sl": sl, "tp": tp, "qty": round(qty, 8),
                   "notional": round(notional, 2), "margin": round(margin, 2),
                   "risk": round(risk_usd, 2), "lev": prof["lev"],
                   "date": now_str(), "entry_ts": b4[i]["t"]}
            st["positions"].append(pos)
            log("  开仓 %s %s 入场 %.4f 止损 %.4f 止盈 %.4f 风险 %.2fU 名义 %.2fU"
                % (sym, "多" if side == 1 else "空", entry, sl, tp, risk_usd, notional), fh)
            break

    st["last_scan_ts"] = now_ts - 60 * 1000

    # 3) 翻倍 / 腰斩
    eq_now = equity_of(st)
    if prof.get("target") and eq_now >= init * prof["target"] and not st.get("finished"):
        st["finished"] = True
        st["finish_reason"] = "翻倍达成 · 权益 %.2f" % eq_now
        log("  ★ 到达目标！权益 %.2f" % eq_now, fh)
    if prof.get("fail") and eq_now <= init * prof["fail"] and not st.get("finished"):
        st["finished"] = True
        st["finish_reason"] = "腰斩出局 · 权益 %.2f" % eq_now
        log("  ✖ 跌到 %.2f，出局" % eq_now, fh)

    save_state(path, st)
    log("权益 %.2f（含浮动）｜ 持仓 %d ｜ 已平 %d"
        % (equity_of(st), len(st.get("positions", [])), len(st.get("closed", []))), fh)
    fh.close()


def main():
    for prof in PROFILES:
        try:
            run_profile(prof)
        except Exception as e:
            print("  [%s] 出错: %s" % (prof["name"], str(e)[:100]))


if __name__ == "__main__":
    main()
