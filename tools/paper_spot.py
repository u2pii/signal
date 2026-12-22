# -*- coding: utf-8 -*-
"""现货模拟仓 · Donchian 20（只做多）· 稳健 2% / 激进 20%

现货没有杠杆、不能做空，所以：
  - 只取「突破 20 日高」的多头信号（突破 20 日低不做）
  - 仓位不能超过总权益（没杠杆），风险 = 止损距离 × 名义，最多就是全仓
  - 其他规则跟合约版一样：1.5 ATR 初始止损、3 ATR 移动止损、反向信号平仓

状态文件：
  paper_spot_state.json       稳健
  paper_spot_aggr_state.json  激进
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
N = 20
K_SL = 1.5
M_TRAIL = 3.0
MAX_POS = 2
INIT_EQUITY = 680.0

PROFILES = [
    {"key": "spot_main", "name": "现货稳健", "state": "paper_spot_state.json",
     "risk": 0.02, "lev": 1, "target": None, "fail": None},
    {"key": "spot_aggr", "name": "现货激进", "state": "paper_spot_aggr_state.json",
     "risk": 0.20, "lev": 1, "target": 2.0, "fail": 0.5},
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


def klines(sym, interval="1d", limit=200):
    for base in SPOT:
        try:
            raw = get_json("%s/api/v3/klines?symbol=%sUSDT&interval=%s&limit=%d"
                           % (base, sym, interval, limit))
            return [{"t": int(k[0]), "o": float(k[1]), "h": float(k[2]),
                     "l": float(k[3]), "c": float(k[4])} for k in raw]
        except Exception:
            continue
    raise RuntimeError("行情取不到 " + sym)


def atr14(bars, n=14):
    trs, a = [], None
    for i, b in enumerate(bars):
        if i == 0:
            v = b["h"] - b["l"]
        else:
            v = max(b["h"] - b["l"], abs(b["h"] - bars[i - 1]["c"]), abs(b["l"] - bars[i - 1]["c"]))
        trs.append(v)
        if i == n - 1:
            a = sum(trs[:n]) / n
        elif i >= n:
            a = (a * (n - 1) + v) / n
    return a


def load_state(path, prof):
    if os.path.exists(path):
        try:
            st = json.load(open(path, encoding="utf-8"))
            st.setdefault("init_equity", INIT_EQUITY)
            st.setdefault("cash", INIT_EQUITY)
            st.setdefault("positions", [])
            st.setdefault("closed", [])
            return st
        except Exception:
            pass
    return {"init_equity": INIT_EQUITY, "cash": INIT_EQUITY,
            "positions": [], "closed": [], "created": now_str(),
            "profile": prof["key"], "risk_pct": prof["risk"], "lev": prof["lev"],
            "target": prof["target"], "fail": prof["fail"]}


def save_state(path, st):
    st["updated"] = now_str()
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)


def equity_of(st):
    eq = st.get("cash", st.get("init_equity", INIT_EQUITY))
    for p in st.get("positions", []):
        eq += (p.get("cur", p["entry"]) - p["entry"]) * p["qty"]
    return eq


def market(sym):
    bars = klines(sym)
    closed = bars[:-1]
    cur = bars[-1]["c"]
    seg = closed[-N - 1:-1]
    hh = max(b["h"] for b in seg)
    ll = min(b["l"] for b in seg)
    atr = atr14(closed)
    return {"cur": cur, "atr": atr, "hh": hh, "ll": ll}


def run_profile(prof):
    path = os.path.join(BASE, prof["state"])
    fh = open(os.path.join(LOGDIR, "paper_%s_%s.log"
                           % (prof["key"], datetime.now(BJ).strftime("%Y%m%d"))), "a", encoding="utf-8")
    log("=" * 56, fh)
    st = load_state(path, prof)
    init = st.get("init_equity", INIT_EQUITY)
    log("[%s] 现货模拟仓 · %s · 初始 %.2f" % (prof["name"], now_str(), init), fh)

    if st.get("finished"):
        log("  已结束：%s" % st.get("finish_reason", ""), fh)
        fh.close()
        return st

    now_ms = int(time.time() * 1000)

    # 更新持仓（1h 回放止损）
    for p in list(st.get("positions", [])):
        try:
            m = market(p["sym"])
            b1 = klines(p["sym"], "1h", 600)
        except Exception as e:
            log("  %s 取数失败: %s" % (p["sym"], str(e)[:60]), fh)
            continue
        p["atr"] = m["atr"]
        start_ts = p.get("last_bar_ts") or p.get("entry_ts") or 0
        hit = None
        for b in b1:
            if b["t"] <= start_ts:
                continue
            if b["t"] + 3600 * 1000 > now_ms:
                break
            if b["l"] <= p["sl"]:
                hit = ("移动止损", b["o"] if b["o"] < p["sl"] else p["sl"])
                break
            p["ext"] = max(p.get("ext", p["entry"]), b["c"])
            p["sl"] = max(p["sl"], p["ext"] - M_TRAIL * m["atr"])
            p["last_bar_ts"] = b["t"]
        if not hit:
            p["cur"] = m["cur"]
            if m["cur"] < m["ll"]:
                hit = ("反向信号", m["cur"])
        if hit:
            why, px = hit
            pnl = (px - p["entry"]) * p["qty"]
            st["cash"] = st.get("cash", init) + pnl
            st["closed"].append({
                "sym": p["sym"], "dir": "L", "entry": p["entry"],
                "exit": px, "qty": p["qty"], "pnl": round(pnl, 2),
                "r": round(pnl / p["risk"], 2) if p.get("risk") else 0,
                "open": p.get("date"), "close": now_str(), "reason": why})
            st["positions"].remove(p)
            log("  平仓 %s %.4f → %.4f 盈亏 %+.2fU（%s）"
                % (p["sym"], p["entry"], px, pnl, why), fh)
        else:
            log("  持有 %s 现价 %.4f 止损 %.4f 浮盈 %+.2fU"
                % (p["sym"], m["cur"], p["sl"], (m["cur"] - p["entry"]) * p["qty"]), fh)

    # 权益目标 / 腰斩
    eq_now = equity_of(st)
    if prof.get("target") and eq_now >= init * prof["target"] and not st.get("finished"):
        st["finished"] = True
        st["finish_reason"] = "翻倍达成 · 权益 %.2f" % eq_now
        log("  ★ 到达目标！权益 %.2f" % eq_now, fh)
    if prof.get("fail") and eq_now <= init * prof["fail"] and not st.get("finished"):
        st["finished"] = True
        st["finish_reason"] = "腰斩出局 · 权益 %.2f" % eq_now
        log("  ✖ 跌到 %.2f，出局" % eq_now, fh)

    # 新信号：只做多
    if not st.get("finished"):
        eq = eq_now
        used = sum(p.get("notional", 0) for p in st.get("positions", []))
        for sym in COINS:
            if any(p["sym"] == sym for p in st.get("positions", [])):
                continue
            if len(st.get("positions", [])) >= MAX_POS:
                break
            try:
                m = market(sym)
            except Exception:
                continue
            if m["cur"] <= m["hh"]:
                continue
            stop = m["cur"] - K_SL * m["atr"]
            dist = abs(m["cur"] - stop) / m["cur"]
            if dist <= 0:
                continue
            risk = eq * prof["risk"]
            notional = risk / dist
            # 现货没杠杆：最多把剩下的钱全买进去
            cap = max(0.0, eq - used)
            if notional > cap:
                notional = cap
            if notional <= 0:
                log("  %s 有钱不足，跳过" % sym, fh)
                continue
            qty = notional / m["cur"]
            risk_actual = dist * notional
            pos = {"sym": sym, "dir": "L", "entry": m["cur"], "sl": stop, "ext": m["cur"],
                   "atr": m["atr"], "qty": round(qty, 8), "notional": round(notional, 2),
                   "margin": round(notional, 2), "risk": round(risk_actual, 2),
                   "lev": 1, "date": now_str(), "entry_ts": now_ms, "last_bar_ts": now_ms}
            st["positions"].append(pos)
            used += notional
            log("  开仓 %s 入场 %.4f 止损 %.4f（%.2f%%）名义 %.2fU 风险 %.2fU"
                % (sym, m["cur"], stop, dist * 100, notional, risk_actual), fh)

    save_state(path, st)
    log("权益 %.2f（含浮动）｜ 持仓 %d ｜ 已平 %d"
        % (equity_of(st), len(st.get("positions", [])), len(st.get("closed", []))), fh)
    fh.close()
    return st


def main():
    for prof in PROFILES:
        try:
            run_profile(prof)
        except Exception as e:
            print("  [%s] 出错: %s" % (prof["name"], str(e)[:100]))


if __name__ == "__main__":
    main()
