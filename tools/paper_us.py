# -*- coding: utf-8 -*-
"""美股 AI 模拟仓 · 稳健 2% / 激进 20%

决策来源：earnings.py 调 LLM 输出的 earnings_decisions.json
价格来源：币安 bStocks 现货（NVDA → NVDABUSDT ... 24 小时数据）

规则：
  - AI 给 L / S → 开仓（N 观望）
  - 止损：入场价 ∓ 1.5 × ATR14（日线）
  - 移动止损：极值 ∓ 3 × ATR14，只朝有利方向
  - 最多持有 30 天，最多同时 3 仓

状态：paper_us_state.json / paper_us_aggr_state.json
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

WATCH = ["NVDA", "TSLA", "AAPL", "MSFT", "AMD", "TSM", "META", "GOOGL",
         "COIN", "AMZN", "MSTR", "MU", "AVGO", "NFLX", "ORCL", "SMCI"]
K_SL = 1.5
M_TRAIL = 3.0
MAX_HOLD = 30
MAX_POS = 3
INIT_EQUITY = 680.0
DECISIONS = os.path.join(BASE, "earnings_decisions.json")

PROFILES = [
    {"key": "us_main", "name": "美股AI稳健", "state": "paper_us_state.json",
     "risk": 0.02, "lev": 3, "target": None, "fail": None},
    {"key": "us_aggr", "name": "美股AI激进", "state": "paper_us_aggr_state.json",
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


def klines(ticker, limit=200):
    symbol = ticker + "BUSDT"
    for base in SPOT:
        try:
            raw = get_json("%s/api/v3/klines?symbol=%s&interval=1d&limit=%d"
                           % (base, symbol, limit))
            return [{"t": int(k[0]), "o": float(k[1]), "h": float(k[2]),
                     "l": float(k[3]), "c": float(k[4])} for k in raw]
        except Exception:
            continue
    raise RuntimeError("行情取不到 " + symbol)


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


def market(ticker):
    bars = klines(ticker)
    closed = bars[:-1]
    cur = bars[-1]["c"]
    atr = atr14(closed)
    return {"cur": cur, "atr": atr}


def klines1h(ticker, limit=400):
    symbol = ticker + "BUSDT"
    for base in SPOT:
        try:
            raw = get_json("%s/api/v3/klines?symbol=%s&interval=1h&limit=%d"
                           % (base, symbol, limit))
            return [{"t": int(k[0]), "o": float(k[1]), "h": float(k[2]),
                     "l": float(k[3]), "c": float(k[4])} for k in raw]
        except Exception:
            continue
    raise RuntimeError("1h 行情取不到 " + symbol)


def load_state(path, prof):
    if os.path.exists(path):
        try:
            st = json.load(open(path, encoding="utf-8"))
            st.setdefault("init_equity", INIT_EQUITY)
            st.setdefault("cash", INIT_EQUITY)
            st.setdefault("positions", [])
            st.setdefault("closed", [])
            st.setdefault("last_decision_ts", 0)
            return st
        except Exception:
            pass
    return {"init_equity": INIT_EQUITY, "cash": INIT_EQUITY,
            "positions": [], "closed": [], "created": now_str(),
            "last_decision_ts": 0, "profile": prof["key"],
            "risk_pct": prof["risk"], "lev": prof["lev"],
            "target": prof["target"], "fail": prof["fail"]}


def save_state(path, st):
    st["updated"] = now_str()
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)


def equity_of(st):
    eq = st.get("cash", st.get("init_equity", INIT_EQUITY))
    for p in st.get("positions", []):
        eq += (p.get("cur", p["entry"]) - p["entry"]) * p["qty"] * (1 if p["dir"] == "L" else -1)
    return eq


def load_decisions(st):
    if not os.path.exists(DECISIONS):
        return []
    try:
        d = json.load(open(DECISIONS, encoding="utf-8"))
    except Exception:
        return []
    ts = int(d.get("ts", 0))
    if ts <= st.get("last_decision_ts", 0):
        return []
    return d.get("decisions", [])


def run_profile(prof):
    path = os.path.join(BASE, prof["state"])
    fh = open(os.path.join(LOGDIR, "paper_%s_%s.log"
                           % (prof["key"], datetime.now(BJ).strftime("%Y%m%d"))), "a", encoding="utf-8")
    log("=" * 56, fh)
    st = load_state(path, prof)
    init = st.get("init_equity", INIT_EQUITY)
    log("[%s] 美股AI模拟仓 · %s · 初始 %.2f" % (prof["name"], now_str(), init), fh)
    if st.get("finished"):
        log("  已结束：%s" % st.get("finish_reason", ""), fh)
        fh.close()
        return

    data = {}
    for t in WATCH:
        try:
            data[t] = market(t)
        except Exception as e:
            log("  %s 取数失败: %s" % (t, str(e)[:60]), fh)

    # 1) 更新已有持仓（1h K 线补查，避免等 4 小时）
    now_ms = int(time.time() * 1000)
    for p in list(st.get("positions", [])):
        m = data.get(p["sym"])
        if not m:
            continue
        try:
            b1 = klines1h(p["sym"])
        except Exception as e:
            log("  %s 1h取数失败: %s" % (p["sym"], str(e)[:60]), fh)
            b1 = []
        p["atr"] = m["atr"]
        start_ts = p.get("last_bar_ts") or p.get("entry_ts") or 0
        hit = None
        for b in b1:
            if b["t"] <= start_ts:
                continue
            if b["t"] + 3600 * 1000 > now_ms:
                break
            if p["dir"] == "L":
                if b["l"] <= p["sl"]:
                    hit = ("移动止损", b["o"] if b["o"] < p["sl"] else p["sl"])
                    break
                p["ext"] = max(p.get("ext", p["entry"]), b["c"])
                p["sl"] = max(p["sl"], p["ext"] - M_TRAIL * m["atr"])
            else:
                if b["h"] >= p["sl"]:
                    hit = ("移动止损", b["o"] if b["o"] > p["sl"] else p["sl"])
                    break
                p["ext"] = min(p.get("ext", p["entry"]), b["c"])
                p["sl"] = min(p["sl"], p["ext"] + M_TRAIL * m["atr"])
            p["last_bar_ts"] = b["t"]
        p["cur"] = m["cur"]
        hold_days = 0
        try:
            t0 = datetime.strptime(p.get("date", "")[:10], "%Y-%m-%d")
            hold_days = (datetime.now(BJ) - t0.replace(tzinfo=BJ)).days
        except Exception:
            pass
        if hit or hold_days >= MAX_HOLD:
            why, px = hit if hit else ("时间止损", m["cur"])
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
        else:
            log("  持有 %s %s 现价 %.4f 止损 %.4f 浮盈 %+.2fU"
                % (p["sym"], "多" if p["dir"] == "L" else "空", m["cur"], p["sl"],
                   (m["cur"] - p["entry"]) * p["qty"] * (1 if p["dir"] == "L" else -1)), fh)

    # 2) 处理新决策
    decs = load_decisions(st)
    if decs:
        log("  收到 %d 条 AI 决策" % len(decs), fh)
    eq = equity_of(st)
    for d in decs:
        sym = d.get("sym")
        act = d.get("act")
        if sym not in WATCH or act not in ("L", "S"):
            log("  观望 %s：%s" % (sym, d.get("why", "")), fh)
            continue
        held = [p for p in st.get("positions", []) if p["sym"] == sym]
        if held:
            if held[0]["dir"] == act:
                continue
            p = held[0]
            px = (data.get(sym) or {}).get("cur", p["entry"])
            pnl = (px - p["entry"]) * p["qty"] * (1 if p["dir"] == "L" else -1)
            st["cash"] = st.get("cash", init) + pnl
            st["closed"].append({"sym": sym, "dir": p["dir"], "entry": p["entry"], "exit": px,
                                 "qty": p["qty"], "pnl": round(pnl, 2),
                                 "r": round(pnl / p["risk"], 2) if p.get("risk") else 0,
                                 "open": p.get("date"), "close": now_str(), "reason": "AI 反向"})
            st["positions"].remove(p)
            log("  反手平仓 %s 盈亏 %+.2fU" % (sym, pnl), fh)
        if len(st.get("positions", [])) >= MAX_POS:
            log("  已达最大持仓，跳过 %s" % sym, fh)
            continue
        m = data.get(sym)
        if not m or not m["atr"]:
            continue
        entry = m["cur"]
        stop = entry - K_SL * m["atr"] if act == "L" else entry + K_SL * m["atr"]
        dist = abs(entry - stop)
        if dist <= 0:
            continue
        risk = eq * prof["risk"]
        qty = risk / dist
        notional = qty * entry
        margin = notional / prof["lev"]
        pos = {"sym": sym, "dir": act, "entry": entry, "sl": stop, "ext": entry,
               "atr": m["atr"], "qty": round(qty, 8), "notional": round(notional, 2),
               "margin": round(margin, 2), "risk": round(risk, 2), "lev": prof["lev"],
               "date": now_str(), "why": d.get("why", ""),
               "entry_ts": now_ms, "last_bar_ts": now_ms}
        st["positions"].append(pos)
        log("  ★ AI 开仓 %s %s 入场 %.2f 止损 %.2f 风险 %.2fU 名义 %.2fU（%s）"
            % (sym, "多" if act == "L" else "空", entry, stop, risk, notional, d.get("why", "")), fh)

    if decs:
        st["last_decision_ts"] = int(time.time() * 1000)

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
