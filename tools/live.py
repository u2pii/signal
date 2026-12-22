# -*- coding: utf-8 -*-
"""实盘执行 · Donchian 20（只做稳健 2% 那一档）

设计原则：
  - 默认 dry，什么都不下
  - --mode testnet 走测试网；--mode live 才是真钱
  - 开仓后立刻在交易所挂 STOP_MARKET 条件单（closePosition），
    即使脚本/电脑/网络全断，交易所也会在止损价市价平仓
  - 移动止损每轮检查一次，改进才撤旧挂新
  - 每次运行先跟交易所对账，不信任本地状态

用法：
  python live.py --mode dry
  python live.py --mode testnet
  python live.py --mode live
"""
import json
import math
import os
import sys
import time
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE = os.environ.get("PAPER_BASE") or os.path.dirname(os.path.abspath(__file__))
LOGDIR = os.path.join(BASE, "logs")
os.makedirs(LOGDIR, exist_ok=True)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from binance_api import BinanceFutures, FAPI, TESTNET, APIError  # noqa: E402
from paper import COINS, N, K_SL, M_TRAIL, atr14, klines as spot_klines  # noqa: E402

BJ = timezone(timedelta(hours=8))
RISK = 0.02
LEV = 3
MAX_POS = 2
INIT_EQUITY = 680.0

STATE_FILES = {"dry": "live_dry_state.json",
               "testnet": "live_testnet_state.json",
               "live": "live_state.json"}


def log(msg, fh=None):
    line = "[%s] %s" % (datetime.now(BJ).strftime("%H:%M:%S"), msg)
    print(line)
    if fh:
        fh.write(line + "\n")
        fh.flush()


def now_str():
    return datetime.now(BJ).strftime("%Y-%m-%d %H:%M")


def floor_step(x, step):
    x, s = Decimal(str(x)), Decimal(str(step))
    return float((x / s).to_integral_value(rounding=ROUND_DOWN) * s)


def round_tick(x, tick):
    x, s = Decimal(str(x)), Decimal(str(tick))
    return float((x / s).to_integral_value(rounding=ROUND_HALF_UP) * s)


def load_keys(mode):
    cfg = {}
    p = os.path.join(BASE, "binance_api.json")
    if os.path.exists(p):
        try:
            cfg = json.load(open(p, encoding="utf-8"))
        except Exception:
            pass
    env_k = os.environ.get("BINANCE_API_KEY", "")
    env_s = os.environ.get("BINANCE_API_SECRET", "")
    if mode == "testnet":
        return (os.environ.get("BINANCE_TESTNET_KEY") or cfg.get("testnet_key") or env_k,
                os.environ.get("BINANCE_TESTNET_SECRET") or cfg.get("testnet_secret") or env_s)
    return env_k or cfg.get("api_key", ""), env_s or cfg.get("api_secret", "")


def load_state(path):
    if os.path.exists(path):
        try:
            st = json.load(open(path, encoding="utf-8"))
            st.setdefault("positions", {})
            return st
        except Exception:
            pass
    return {"positions": {}, "created": now_str()}


def save_state(path, st):
    st["updated"] = now_str()
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)


def load_specs(client, mode):
    """{symbol: {step, tick, minQty, minNotional}}"""
    if client is not None:
        info = client.exchange_info()
        out = {}
        for s in info.get("symbols", []):
            if s.get("symbol") not in SYMBOLS:
                continue
            f = {x["filterType"]: x for x in s.get("filters", [])}
            out[s["symbol"]] = {
                "step": float(f["LOT_SIZE"]["stepSize"]),
                "tick": float(f["PRICE_FILTER"]["tickSize"]),
                "minQty": float(f["LOT_SIZE"]["minQty"]),
                "minNotional": float((f.get("MIN_NOTIONAL") or f.get("NOTIONAL") or {}).get("notional", 5)),
            }
        return out
    # dry：用本地缓存
    p = os.path.join(BASE, "contract_specs.json")
    raw = json.load(open(p, encoding="utf-8"))
    return {k: {"step": float(v["step"]), "tick": float(v["tick"]),
                "minQty": float(v.get("minQty", 0)),
                "minNotional": float(v.get("minNotional", 5))}
            for k, v in raw.items() if k in SYMBOLS}


SYMBOLS = [c + "USDT" for c in COINS]


def get_klines(client, sym):
    """返回日线 list，统一字段 t/h/l/c"""
    if client is not None:
        raw = client.klines(sym, "1d", 200)
    else:
        raw = spot_klines(sym[:-4], limit=200)  # paper.klines 收 "BTC" 这种
    return [{"t": int(k[0]) if not isinstance(k, dict) else k["t"],
             "h": float(k[2]) if not isinstance(k, dict) else k["h"],
             "l": float(k[3]) if not isinstance(k, dict) else k["l"],
             "c": float(k[4]) if not isinstance(k, dict) else k["c"]} for k in raw]


def market_data(client, sym):
    bars = get_klines(client, sym)
    closed = bars[:-1]
    cur = bars[-1]["c"]
    seg = closed[-N - 1:-1]
    hh = max(b["h"] for b in seg)
    ll = min(b["l"] for b in seg)
    atr = atr14(closed)
    return {"cur": cur, "atr": atr, "hh": hh, "ll": ll}


def exchange_positions(client):
    out = {}
    if client is None:
        return out
    for p in client.position_risk():
        amt = float(p.get("positionAmt", 0) or 0)
        if abs(amt) > 0:
            out[p["symbol"]] = {"dir": "L" if amt > 0 else "S", "amt": abs(amt),
                                "entry": float(p.get("entryPrice", 0) or 0)}
    return out


def selftest(client, specs, fh):
    """真实下单链路自测：开仓 → 挂止损 → 查挂单 → 平仓 → 撤单"""
    log("=== 自测：真实下单链路 ===", fh)
    sym = "BTCUSDT"
    sp = specs.get(sym)
    if not sp:
        log("  没有 BTCUSDT 规格，放弃", fh)
        return
    price = client.ticker_price(sym)
    qty = floor_step(max(sp["minNotional"] * 1.2, sp.get("minQty", 0) * price) / price, sp["step"])
    if qty < sp.get("minQty", 0):
        qty = sp["minQty"]
    log("  BTCUSDT 价 %.2f  minNotional %.1f  qty %s  名义 %.2fU"
        % (price, sp["minNotional"], qty, qty * price), fh)

    client.set_leverage(sym, LEV)
    o = client.market_order(sym, "BUY", qty)
    log("  ① 市价开多: orderId=%s status=%s" % (o.get("orderId"), o.get("status")), fh)
    time.sleep(1.5)

    pos = [p for p in client.position_risk(sym) if abs(float(p.get("positionAmt", 0) or 0)) > 0]
    amt = abs(float(pos[0]["positionAmt"])) if pos else 0
    entry = float(pos[0].get("entryPrice", 0) or 0) if pos else price
    log("  ② 持仓核对: amt=%s entry=%.2f" % (amt, entry), fh)

    stop = round_tick(entry * 0.95, sp["tick"])
    stop_qty = amt or qty
    so = client.stop_market(sym, "SELL", stop, stop_qty)
    algo_id = so.get("algoId") or so.get("orderId")
    log("  ③ 挂止损 STOP_MARKET @ %.2f: algoId=%s" % (stop, algo_id), fh)
    time.sleep(1)

    oo = client.algo_orders(sym)
    log("  ④ 当前条件单 %d 个: %s"
        % (len(oo), [(x.get("type"), x.get("triggerPrice"), x.get("quantity")) for x in oo]), fh)

    cm = client.market_order(sym, "SELL", stop_qty, reduce_only=True)
    log("  ⑤ 平仓: orderId=%s status=%s" % (cm.get("orderId"), cm.get("status")), fh)
    time.sleep(1.5)

    try:
        client.cancel_algo(sym, algo_id)
        log("  ⑥ 撤掉止损条件单", fh)
    except APIError as e:
        log("  ⑥ 撤单: %s" % e.msg[:80], fh)

    pos2 = [p for p in client.position_risk(sym) if abs(float(p.get("positionAmt", 0) or 0)) > 0]
    try:
        bal = client.balance()
        log("  ⑦ 结束核对: 持仓数=%d  钱包 %.2fU" % (len(pos2), bal["wallet"]), fh)
    except APIError:
        log("  ⑦ 结束核对: 持仓数=%d" % len(pos2), fh)


def main():
    mode = "dry"
    for i, a in enumerate(sys.argv):
        if a == "--mode" and i + 1 < len(sys.argv):
            mode = sys.argv[i + 1]
    if mode == "demo":
        mode = "testnet"
    if mode not in ("dry", "testnet", "live"):
        print("mode 只能是 dry / testnet(demo) / live")
        return
    path = os.path.join(BASE, STATE_FILES[mode])
    fh = open(os.path.join(LOGDIR, "live_%s_%s.log"
                           % (mode, datetime.now(BJ).strftime("%Y%m%d"))), "a", encoding="utf-8")
    log("=" * 56, fh)
    log("实盘执行 · mode=%s · %s" % (mode, now_str()), fh)

    client = None
    if mode != "dry":
        key, sec = load_keys(mode)
        if not key or not sec:
            log("  没有 API key（BINANCE_API_KEY/SECRET 或 binance_api.json），退出", fh)
            fh.close()
            return
        client = BinanceFutures(key, sec, base=TESTNET if mode == "testnet" else FAPI)

    st = load_state(path)
    specs = load_specs(client, mode)

    if "--selftest" in sys.argv:
        if client is None:
            log("  selftest 需要 testnet 或 live", fh)
        else:
            try:
                selftest(client, specs, fh)
            except APIError as e:
                log("  自测失败: %s" % e, fh)
            except Exception as e:
                log("  自测异常: %s" % str(e)[:200], fh)
        fh.close()
        return

    # 资金
    if client is not None:
        try:
            bal = client.balance()
            equity = bal["wallet"]
            available = bal["available"]
            log("  账户：钱包 %.2fU 可用 %.2fU 浮盈亏 %+.2fU" % (equity, available, bal["unrealized"]), fh)
        except APIError as e:
            log("  查账户失败: %s" % e, fh)
            fh.close()
            return
    else:
        equity = INIT_EQUITY
        available = equity
        log("  dry 模式，按 %.2fU 估算" % equity, fh)

    # 跟交易所对账
    ex_pos = exchange_positions(client)
    if client is not None:
        for sym in list(st["positions"].keys()):
            if sym not in ex_pos:
                log("  对账：%s 交易所已无持仓，删除本地记录" % sym, fh)
                st["positions"].pop(sym, None)
        for sym in ex_pos:
            if sym not in st["positions"]:
                log("  ⚠ 交易所有个没记录的持仓 %s（手动单？），不管它" % sym, fh)
    held_syms = set(ex_pos.keys()) | set(st["positions"].keys())

    # 1) 移动止损 / 收盘检查
    for sym, p in list(st["positions"].items()):
        if client is not None and sym not in ex_pos:
            continue
        try:
            m = market_data(client, sym)
        except Exception as e:
            log("  %s 取数失败: %s" % (sym, str(e)[:60]), fh)
            continue
        p["cur"] = m["cur"]
        p["atr"] = m["atr"]
        if p["dir"] == "L":
            p["ext"] = max(p.get("ext", p["entry"]), m["cur"])
            new_sl = max(p["sl"], p["ext"] - M_TRAIL * m["atr"])
            hit = m["cur"] <= p["sl"] or m["cur"] < m["ll"]
        else:
            p["ext"] = min(p.get("ext", p["entry"]), m["cur"])
            new_sl = min(p["sl"], p["ext"] + M_TRAIL * m["atr"])
            hit = m["cur"] >= p["sl"] or m["cur"] > m["hh"]

        if hit:
            log("  %s 已触发平仓条件（止损或反向），交易所条件单会处理" % sym, fh)
            continue

        tick = specs.get(sym, {}).get("tick", 0.0001)
        if (p["dir"] == "L" and new_sl > p["sl"] + tick * 0.5) or \
           (p["dir"] == "S" and new_sl < p["sl"] - tick * 0.5):
            new_sl = round_tick(new_sl, tick)
            if client is not None:
                if p.get("stop_order_id"):
                    try:
                        client.cancel_algo(sym, p["stop_order_id"])
                    except APIError as e:
                        log("  撤旧止损失败 %s: %s" % (sym, e.msg[:60]), fh)
                side = "SELL" if p["dir"] == "L" else "BUY"
                try:
                    o = client.stop_market(sym, side, new_sl, p["qty"])
                    p["stop_order_id"] = o.get("algoId") or o.get("orderId")
                    log("  抬高止损 %s → %.4f（新条件单 %s）" % (sym, new_sl, p["stop_order_id"]), fh)
                except APIError as e:
                    log("  挂新止损失败 %s: %s" % (sym, e.msg[:80]), fh)
                    continue
            else:
                log("  [dry] 会把 %s 止损从 %.4f 抬到 %.4f" % (sym, p["sl"], new_sl), fh)
            p["sl"] = new_sl
        else:
            log("  %s 持有，现价 %.4f，止损 %.4f" % (sym, m["cur"], p["sl"]), fh)

    # 2) 新信号
    for sym in SYMBOLS:
        if sym in held_syms:
            continue
        if len(st["positions"]) >= MAX_POS:
            log("  已满 %d 仓，不再开新" % MAX_POS, fh)
            break
        try:
            m = market_data(client, sym)
        except Exception:
            continue
        sig = "L" if m["cur"] > m["hh"] else ("S" if m["cur"] < m["ll"] else None)
        if not sig:
            continue
        sp = specs.get(sym, {})
        if not sp.get("step"):
            log("  %s 没有合约规格，跳过" % sym, fh)
            continue
        stop = m["cur"] - K_SL * m["atr"] if sig == "L" else m["cur"] + K_SL * m["atr"]
        dist = abs(m["cur"] - stop)
        if dist <= 0:
            continue
        risk = equity * RISK
        qty = floor_step(risk / dist, sp["step"])
        if qty <= 0 or qty < sp.get("minQty", 0):
            log("  %s 算出来数量太小（%.8f），跳过" % (sym, qty), fh)
            continue
        notional = qty * m["cur"]
        if notional < sp.get("minNotional", 5):
            log("  %s 名义 %.2f < 最小 %.1f，跳过" % (sym, notional, sp["minNotional"]), fh)
            continue
        margin = notional / LEV
        if margin > available:
            log("  %s 保证金 %.2f > 可用 %.2f，跳过" % (sym, margin, available), fh)
            continue

        entry = m["cur"]
        if client is not None:
            try:
                client.set_leverage(sym, LEV)
                side = "BUY" if sig == "L" else "SELL"
                o = client.market_order(sym, side, qty)
                avg = float(o.get("avgPrice") or 0)
                if avg <= 0:
                    avg = client.ticker_price(sym)
                entry = avg
                stop = entry - K_SL * m["atr"] if sig == "L" else entry + K_SL * m["atr"]
                stop = round_tick(stop, sp["tick"])
                sside = "SELL" if sig == "L" else "BUY"
                so = client.stop_market(sym, sside, stop, qty)
                stop_id = so.get("algoId") or so.get("orderId")
                log("  ★ 实盘开仓 %s %s qty=%s 成交≈%.4f 止损 %.4f 条件单 %s"
                    % (sym, "多" if sig == "L" else "空", qty, entry, stop, stop_id), fh)
            except APIError as e:
                log("  %s 下单失败: %s" % (sym, e.msg[:100]), fh)
                continue
        else:
            stop = round_tick(stop, sp["tick"])
            stop_id = None
            log("  [dry] 会开仓 %s %s 入场 %.4f 止损 %.4f 数量 %.8f 名义 %.2fU 风险 %.2fU"
                % (sym, "多" if sig == "L" else "空", entry, stop, qty, notional, risk), fh)

        st["positions"][sym] = {
            "sym": sym, "dir": sig, "entry": entry, "sl": stop, "ext": entry,
            "atr": m["atr"], "qty": qty, "notional": round(notional, 2),
            "risk": round(risk, 2), "lev": LEV, "date": now_str(),
            "stop_order_id": stop_id,
            "mode": mode,
        }
        held_syms.add(sym)

    save_state(path, st)
    log("结束。本地跟踪 %d 仓，权益 %.2f" % (len(st["positions"]), equity), fh)
    fh.close()


if __name__ == "__main__":
    main()
