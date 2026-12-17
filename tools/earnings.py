# -*- coding: utf-8 -*-
"""每日财报 AI 分析

流程：读 earnings.json + stocks.json → 拼 prompt → 调 LLM → 存报告
没配 LLM 就只输出数据表。

用法：
  python earnings.py              # 正常跑
  python earnings.py --no-llm     # 只看数据，不调 LLM
  python earnings.py --test       # 只调一次 LLM 验证配置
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
CFG_FILE = os.path.join(BASE, "llm_config.json")
os.makedirs(LOGDIR, exist_ok=True)

BJ = timezone(timedelta(hours=8))
TODAY = datetime.now(BJ).strftime("%Y%m%d")
UA = {"User-Agent": "Mozilla/5.0"}

EARN_URL = "https://u2pii.github.io/signal/earnings.json"
STOCK_URL = "https://u2pii.github.io/signal/stocks.json"


def log(msg, fh=None):
    line = "[%s] %s" % (datetime.now(BJ).strftime("%H:%M:%S"), msg)
    print(line)
    if fh:
        fh.write(line + "\n")
        fh.flush()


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


def load_cfg():
    if os.path.exists(CFG_FILE):
        try:
            return json.load(open(CFG_FILE, encoding="utf-8"))
        except Exception:
            pass
    key = os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if key:
        return {"base_url": "https://api.deepseek.com", "api_key": key,
                "model": "deepseek-chat"}
    return None


def call_llm(cfg, prompt):
    url = cfg["base_url"].rstrip("/") + "/chat/completions"
    body = {
        "model": cfg.get("model", "deepseek-chat"),
        "messages": [
            {"role": "system", "content":
             "你是一个审慎的分析师，服务对象是一个资金很小的中国散户，"
             "主要交易加密货币和币安上的股票代币。用中文回答，简洁直接，"
             "不要空话和免责声明（除非必要）。"},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.4,
        "max_tokens": 900,
    }
    req = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + cfg["api_key"]})
    with urllib.request.urlopen(req, timeout=90) as r:
        d = json.loads(r.read().decode("utf-8"))
    return d["choices"][0]["message"]["content"]


def build_prompt(earn, stocks, today):
    lines = []
    lines.append("今天是 %s（北京时间）。" % today)
    lines.append("\n【关注公司的财报日程】")
    items = earn.get("items", [])
    if not items:
        lines.append("（无数据）")
    for it in items:
        lines.append("- %s %s %s | 预期EPS %s（同比 %s%%）| 预期营收 %s（同比 %s%%）"
                     % (it.get("date"), it.get("s"), it.get("t") or "",
                        it.get("e"), it.get("eg"), it.get("r"), it.get("rg")))

    if stocks and stocks.get("items"):
        lines.append("\n【这些股票当前行情（来自币安数据）】")
        for s in stocks["items"]:
            lines.append("- %s %s | 现价 %s | 当日 %s%% | MA20 %s | ATR %s%% | 距年高 %s%%"
                         % (s.get("s"), s.get("n"), s.get("px"), s.get("chg"),
                            s.get("ma20"), s.get("atr"), s.get("from_hi")))

    lines.append("""
请基于以上数据做一份简短的今日财报分析：
1. 最近/即将发布财报的公司里，哪些值得关注，为什么
2. 市场的一致预期是什么，有没有明显分歧
3. 主要风险点在哪里
4. 如果是一个小资金交易者，这些信息意味着什么（不要给具体买卖建议，说清不确定性）

控制在 400 字以内。""")
    return "\n".join(lines)




def build_decision_prompt(earn, stocks, today):
    base = build_prompt(earn, stocks, today)
    return base + """

现在请你给出可执行的交易决策，只输出 JSON（不要任何解释、不要 markdown 代码块）：
{"decisions":[{"sym":"NVDA","act":"L","conf":0.65,"why":"一句话理由"},{"sym":"MU","act":"N","conf":0.3,"why":"观望"}]}

规则：
- 只对「过去 3 天内已公布」或「未来 7 天内将公布」财报的公司给决策
- act 只能是 L（做多）、S（做空）、N（观望）
- 没有明显把握就给 N；最多 3 个不是 N
- conf 是 0~1 的信心
- 你必须严肃：财报是二元事件，没优势就别开
"""


def parse_decisions(text):
    """从 LLM 返回里抠出 JSON"""
    import re as _re
    if not text:
        return []
    m = _re.search(r'\{[\s\S]*\}', text)
    raw = m.group(0) if m else text
    try:
        d = json.loads(raw)
    except Exception:
        # 去掉 markdown 围栏再试
        t = _re.sub(r'```[a-zA-Z]*', '', text).strip()
        try:
            d = json.loads(t)
        except Exception:
            return []
    arr = d.get('decisions') if isinstance(d, dict) else None
    out = []
    if isinstance(arr, list):
        for x in arr:
            if not isinstance(x, dict):
                continue
            sym = str(x.get('sym', '')).upper().strip()
            act = str(x.get('act', 'N')).upper().strip()
            if sym and act in ('L', 'S', 'N'):
                out.append({'sym': sym, 'act': act, 'conf': float(x.get('conf', 0) or 0),
                            'why': str(x.get('why', ''))[:200]})
    return out


def main():
    no_llm = "--no-llm" in sys.argv
    only_test = "--test" in sys.argv
    fh = open(os.path.join(LOGDIR, "earnings_%s.log" % TODAY), "a", encoding="utf-8")
    log("=" * 56, fh)
    log("财报分析开始", fh)

    cfg = load_cfg()
    log("LLM 配置: %s" % ("已配置 " + cfg.get("model", "?") if cfg else "未配置"), fh)

    if only_test:
        if not cfg:
            log("没配置，先在 %s 写 base_url/api_key/model" % CFG_FILE, fh)
            return
        try:
            out = call_llm(cfg, "回复两个字：正常")
            log("LLM 测试: %s" % out.strip()[:50], fh)
        except Exception as e:
            log("LLM 测试失败: %s" % str(e)[:120], fh)
        fh.close()
        return

    earn = None
    for cand in (os.path.join(BASE, "earnings.json"), "earnings.json"):
        if os.path.exists(cand):
            try:
                earn = json.load(open(cand, encoding="utf-8"))
                break
            except Exception:
                earn = None
    if earn is None:
        try:
            earn = get_json(EARN_URL)
        except Exception as e:
            log("取 earnings.json 失败: %s" % str(e)[:80], fh)
            fh.close()
            return
    try:
        stocks = get_json(STOCK_URL)
    except Exception:
        stocks = None

    items = earn.get("items", [])
    today = datetime.now(BJ).strftime("%Y-%m-%d")
    log("财报数据更新: %s，共 %d 条" % (earn.get("updated"), len(items)), fh)
    for it in items:
        mark = " <== 今天" if it.get("date") == today else ""
        log("  %s %-6s %s EPS估=%s 同比=%s%%%s"
            % (it.get("date"), it.get("s"), it.get("t"), it.get("e"), it.get("eg"), mark), fh)

    prompt = build_prompt(earn, stocks, today)
    analysis = None
    if cfg and not no_llm:
        try:
            log("调用 LLM...", fh)
            t0 = time.time()
            analysis = call_llm(cfg, prompt)
            log("LLM 返回（%.1fs，%d 字）" % (time.time() - t0, len(analysis)), fh)
        except Exception as e:
            log("LLM 调用失败: %s" % str(e)[:160], fh)
    else:
        log("跳过 LLM（%s）" % ("未配置" if not cfg else "--no-llm"), fh)

    # ---- 让 LLM 给出可执行的决策（给美股模拟舱用）----
    decisions = []
    if cfg and not no_llm:
        try:
            log("调用 LLM 生成交易决策...", fh)
            raw = call_llm(cfg, build_decision_prompt(earn, stocks, today))
            decisions = parse_decisions(raw)
            log("LLM 决策 %d 条: %s" % (len(decisions),
                [(d['sym'], d['act']) for d in decisions]), fh)
        except Exception as e:
            log("LLM 决策失败: %s" % str(e)[:120], fh)
    try:
        import json as _json
        _json.dump({"date": today, "ts": int(time.time()*1000), "decisions": decisions},
                   open(os.path.join(BASE, "earnings_decisions.json"), "w", encoding="utf-8"),
                   ensure_ascii=False, indent=1)
    except Exception as e:
        log("写决策文件失败: %s" % str(e)[:80], fh)

    # 决策写完后，立刻让美股模拟舱执行，并推到线上
    if decisions:
        try:
            import subprocess as _sp
            _here = os.path.dirname(os.path.abspath(__file__))
            for script in ("paper_us.py", "push_paper.py"):
                if script == "push_paper.py" and os.environ.get("GITHUB_ACTIONS"):
                    continue
                _r = _sp.run([sys.executable, os.path.join(_here, script)],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=300)
                for _l in (_r.stdout or "").strip().splitlines():
                    log("  " + _l, fh)
        except Exception as e:
            log("美股模拟舱执行失败: %s" % str(e)[:100], fh)

    # 写 markdown 报告
    md = os.path.join(LOGDIR, "earnings_%s.md" % TODAY)
    with open(md, "w", encoding="utf-8", newline="\n") as f:
        f.write("# 每日财报 %s\n\n" % today)
        f.write("数据更新：%s\n\n" % earn.get("updated"))
        f.write("## 日程\n\n")
        for it in items:
            mark = " **（今天）**" if it.get("date") == today else ""
            f.write("- %s %s %s，预期 EPS %s（同比 %s%%），预期营收 %s（同比 %s%%）%s\n"
                    % (it.get("date"), it.get("s"), it.get("t") or "",
                       it.get("e"), it.get("eg"), it.get("r"), it.get("rg"), mark))
        f.write("\n## AI 分析\n\n")
        f.write(analysis if analysis else "（未调用 LLM）")
        f.write("\n")
    log("报告已写: " + md, fh)
    fh.close()


if __name__ == "__main__":
    main()
