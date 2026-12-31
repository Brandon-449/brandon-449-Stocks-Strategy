#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""决策日志：接入 watch_state.json 的分级事件，记录「触发 → 是否采纳 → 结果归因」，每月自动汇总。

用法：
  python decision_log.py sync                                   # 从 watch_state.json 同步新事件
  python decision_log.py set 2026-12-30 000651 采纳 "3年均息7.05%..." --price 39.70 --shares 100
  python decision_log.py monthly [--month 2026-12] [--email]     # 生成月度汇总（可发 QQ 邮箱）
  python decision_log.py template                                # 输出决策日志模板 Markdown

设计原则：
  - 机器只写「触发事实 + 客观结果」，人工只填「是否采纳 + 理由 + 复盘」，互不覆盖。
  - 归因基于触发后 5/20/60 交易日绝对收益与相对红利低波指数超额，不预判、不荐股。
"""
import io
import json
import os
import re
import sys
from datetime import datetime, timezone, timedelta

import stock_fetch
import notify_email

BASE_DIR = stock_fetch.BASE_DIR
HTML_PATH = stock_fetch.HTML_PATH
STATE_PATH = notify_email.STATE_PATH
LOG_PATH = os.path.join(BASE_DIR, "decision_log.json")
TPL_PATH = os.path.join(BASE_DIR, "决策日志模板.md")
CN_TZ = timezone(timedelta(hours=8))
BENCH_SECIDS = "2.H30269"   # 中证红利低波指数
ADOPT_VALUES = ("采纳", "忽略", "放弃")


# ---------- 基础读写 ----------
def _load(path, default):
    if os.path.exists(path):
        try:
            return json.load(io.open(path, encoding="utf-8"))
        except Exception:
            pass
    return default


def load_state():
    return _load(STATE_PATH, {"updated": "", "lastWeeklyConfirm": "", "stocks": {}, "events": []})


def load_log():
    return _load(LOG_PATH, {"version": 1, "updated": "", "lastMonthly": "", "events": []})


def save_log(log):
    log["updated"] = datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")
    io.open(LOG_PATH, "w", encoding="utf-8").write(
        json.dumps(log, ensure_ascii=False, indent=2) + "\n")


def ev_id(ev):
    return "%s-%s-%s" % (ev.get("date", ""), ev.get("code", ""), ev.get("level", ""))


def sync(force=False):
    """把 watch_state.json 的 events 同步到 decision_log.json；人工字段一律保留。"""
    state = load_state()
    log = load_log()
    src = list(state.get("events") or [])
    if not src and not log["events"]:
        # 首次运行：用当前快照生成基线事件，便于立刻看到日志与月报结构
        html = io.open(HTML_PATH, encoding="utf-8").read()
        snap = stock_fetch.read_snapshot(html)
        seed = stock_fetch.read_watch_seed(html)
        today = datetime.now(CN_TZ).strftime("%Y-%m-%d")
        _, _, _, _, new_state, _ = notify_email.build_report(
            html, snap, seed, "决策日志基线", {}, [], today, force=True)
        src = list(new_state.get("events") or [])
        if src:
            io.open(STATE_PATH, "w", encoding="utf-8").write(
                json.dumps(new_state, ensure_ascii=False, indent=2) + "\n")

    existing = {e.get("id"): e for e in log["events"]}
    added = 0
    for ev in src:
        eid = ev_id(ev)
        if eid in existing and not force:
            # 只补齐机器字段，不覆盖人工栏
            for k in ("name", "price", "trigger", "why", "action", "quality", "dy3", "dy3Raw", "discount",
                      "targetPrice", "targetChg", "npYoy26", "light",
                      "vol", "volTag", "fcfCover", "margin", "hurdle",
                      "netCashRatio", "cashLevel", "cashTarget",
                      "ttmNpYoy", "payout", "attrType"):
                if k in ev and (k not in existing[eid] or existing[eid][k] in (None, "")):
                    existing[eid][k] = ev[k]
            continue
        row = {
            "id": eid, "date": ev.get("date", ""), "code": str(ev.get("code", "")),
            "name": ev.get("name", ""), "level": ev.get("level", ""),
            "price": ev.get("price"), "trigger": ev.get("trigger"),
            "why": ev.get("why", ""), "action": ev.get("action", ""),
            "quality": ev.get("quality", ""), "dy3": ev.get("dy3"),
            "dy3Raw": ev.get("dy3Raw"), "discount": ev.get("discount", 1.0),
            "targetPrice": ev.get("targetPrice"), "targetChg": ev.get("targetChg"),
            "npYoy26": ev.get("npYoy26"), "light": ev.get("light", ""),
            "vol": ev.get("vol"), "volTag": ev.get("volTag", ""), "fcfCover": ev.get("fcfCover"),
            "margin": ev.get("margin"), "hurdle": ev.get("hurdle"),
            "netCashRatio": ev.get("netCashRatio"), "cashLevel": ev.get("cashLevel", ""),
            "cashTarget": ev.get("cashTarget"),
            "ttmNpYoy": ev.get("ttmNpYoy"), "payout": ev.get("payout"),
            "attrType": ev.get("attrType", ""),
            # 以下为人工填报区
            "adopted": "", "adoptDate": "", "adoptPrice": None, "shares": None,
            "reason": "", "review": "",
            # 以下为机器自动归因区
            "outcome": {},
        }
        log["events"].append(row)
        existing[eid] = row
        added += 1
    log["events"].sort(key=lambda x: (x.get("date", ""), x.get("code", "")))
    save_log(log)
    print("SYNC: 新增 %d 条，累计 %d 条" % (added, len(log["events"])))
    return log


def set_decision(date, code, adopted, reason="", price=None, shares=None, review=""):
    if adopted not in ADOPT_VALUES:
        raise ValueError("adopted 必须是：%s" % "/".join(ADOPT_VALUES))
    log = load_log()
    hit = None
    for e in log["events"]:
        if e["date"] == date and e["code"] == str(code):
            hit = e
            break
    if not hit:
        raise KeyError("找不到事件 %s %s，请先运行 sync 并核对日期/代码" % (date, code))
    hit["adopted"] = adopted
    hit["adoptDate"] = datetime.now(CN_TZ).strftime("%Y-%m-%d")
    if price is not None:
        hit["adoptPrice"] = float(price)
    if shares is not None:
        hit["shares"] = int(shares)
    if reason:
        hit["reason"] = reason
    if review:
        hit["review"] = review
    save_log(log)
    print("SET: %s %s %s -> %s" % (date, code, hit["level"], adopted))


# ---------- 客观结果归因 ----------
def _bench_kline():
    try:
        j = stock_fetch.http_json(
            "https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=%s"
            "&fields1=f1,f2,f3&fields2=f51,f53&klt=101&fqt=1&end=20500101&lmt=300" % BENCH_SECIDS, 12)
        rows = []
        for line in (j.get("data") or {}).get("klines", []):
            a = line.split(",")
            rows.append({"date": a[0], "close": float(a[1])})
        return rows
    except Exception:
        return []


def _kline_map():
    """从内置快照取各标的 K 线；缺则按需补抓。"""
    html = io.open(HTML_PATH, encoding="utf-8").read()
    snap = stock_fetch.read_snapshot(html)
    out = {}
    for e in load_log()["events"]:
        c = e["code"]
        if c in out:
            continue
        d = (snap.get("stocks") or {}).get(c) or {}
        kl = d.get("kline") or []
        if len(kl) < 25:
            try:
                kl = stock_fetch.fetch_kline(c, stock_fetch.secid(c))
            except Exception:
                kl = []
        out[c] = kl
    return out


def _fwd_ret(kline, date, base_price, n):
    """触发日之后第 n 个交易日的收盘收益（%）；不足 n 日返回 (None, 已过天数)。"""
    if not kline or not base_price:
        return None, 0
    after = [k for k in kline if str(k.get("date", "")) > date]
    if len(after) < n:
        return None, len(after)
    return (float(after[n - 1]["close"]) / float(base_price) - 1) * 100, n


def _bench_ret(bench, date, n):
    if not bench:
        return None
    after = [k for k in bench if k["date"] > date]
    if len(after) < n:
        return None
    base = _prev_close(bench, date)
    return (after[n - 1]["close"] / base - 1) * 100 if base else None


def _prev_close(bench, date):
    before = [k for k in bench if k["date"] <= date]
    return before[-1]["close"] if before else (bench[0]["close"] if bench else None)


def attribute():
    """为每条事件计算触发后 5/20/60 日收益与相对红利低波超额，并给归因标签。"""
    log = load_log()
    kl_map = _kline_map()
    bench = _bench_kline()
    for e in log["events"]:
        kl = kl_map.get(e["code"]) or []
        base = e.get("adoptPrice") or e.get("price")
        out = {}
        for n in (5, 20, 60):
            r, passed = _fwd_ret(kl, e["date"], base, n)
            b = _bench_ret(bench, e["date"], n) if r is not None else None
            out["r%d" % n] = round(r, 2) if r is not None else None
            out["b%d" % n] = round(b, 2) if b is not None else None
            out["e%d" % n] = round(r - b, 2) if (r is not None and b is not None) else None
            out["passed"] = passed
        r20, e20 = out["r20"], out["e20"]
        ad = e.get("adopted")
        if not ad or r20 is None:
            tag = "待归因"
        elif ad == "采纳":
            tag = "有效信号" if (r20 > 0 and (e20 is None or e20 > 0)) else "触发后走弱"
        elif ad == "忽略":
            tag = "避开回撤" if r20 < 0 else "错过上涨"
        else:
            tag = "主动放弃"
        out["tag"] = tag
        e["outcome"] = out
    save_log(log)
    return log


def _esc(s):
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _num(v, suffix="%", digits=2):
    if v is None:
        return "—"
    cls = "#c00000" if v > 0 else ("#008000" if v < 0 else "#555")
    return '<span style="color:%s">%s%s%s</span>' % (cls, "+" if v > 0 else "", format(v, ".%df" % digits), suffix)


def _md_num(v, suffix="%"):
    return "—" if v is None else ("%+0.2f%s" % (v, suffix))


CSS = ("body{font-family:-apple-system,'Segoe UI','Microsoft YaHei',sans-serif;font-size:13px;color:#222;line-height:1.6}"
       "h2{font-size:16px;font-weight:600;margin:14px 0 8px}h3{font-size:14px;font-weight:600;margin:16px 0 8px}"
       "table{border-collapse:collapse;width:100%;font-size:12px}"
       "th,td{border:1px solid #ddd;padding:5px 7px;text-align:left;vertical-align:top}"
       "th{background:#f5f6f8;font-weight:600}td.n{text-align:right;white-space:nowrap}"
       ".box{padding:10px 12px;background:#f7f8fa;border:1px solid #e5e7eb;border-radius:6px}"
       ".tag{display:inline-block;padding:1px 6px;border-radius:4px;font-size:11px;margin-right:4px}"
       ".tag.red{background:#fdeaea;color:#a00000}.tag.yellow{background:#fdf3d8;color:#8a6200}"
       ".tag.green{background:#eaf6ee;color:#166534}.tag.gray{background:#eef0f3;color:#555}"
       ".foot{color:#888;font-size:11px;margin-top:16px;border-top:1px solid #eee;padding-top:8px}")


def monthly(month=None, do_email=False):
    log = attribute()
    month = month or datetime.now(CN_TZ).strftime("%Y-%m")
    rows = [e for e in log["events"] if str(e.get("date", "")).startswith(month)]
    today = datetime.now(CN_TZ).strftime("%Y-%m-%d")

    adopted = [e for e in rows if e.get("adopted") == "采纳"]
    ignored = [e for e in rows if e.get("adopted") == "忽略"]
    abandoned = [e for e in rows if e.get("adopted") == "放弃"]
    pending = [e for e in rows if not e.get("adopted")]

    def avg(items, key):
        vals = [e["outcome"].get(key) for e in items if e.get("outcome", {}).get(key) is not None]
        return sum(vals) / len(vals) if vals else None

    a20, i20 = avg(adopted, "r20"), avg(ignored, "r20")
    ae20, ie20 = avg(adopted, "e20"), avg(ignored, "e20")
    red = sum(1 for e in rows if e.get("level") == "需动作")
    yel = sum(1 for e in rows if e.get("level") == "留意")

    if not rows:
        verdict = "本月无新触发信号，按「平时安静、有事才响」纪律保持空仓等待。"
    elif not pending and (adopted or ignored):
        bits = []
        if a20 is not None:
            bits.append("采纳后 20 日平均 %s（超额 %s）" % (_md_num(a20), _md_num(ae20)))
        if i20 is not None:
            bits.append("忽略后 20 日平均 %s（机会成本 %s）" % (_md_num(i20), _md_num(ie20)))
        score = "；".join(bits) if bits else "样本尚未满 20 个交易日"
        verdict = "本月共 %d 次触发（需动作 %d / 留意 %d），已全部标注。%s。" % (len(rows), red, yel, score)
    else:
        verdict = ("本月共 %d 次触发（需动作 %d / 留意 %d），其中 %d 条待补「是否采纳」；"
                   "补齐后自动给出采纳与忽略的收益对比。" % (len(rows), red, yel, len(pending)))

    # 三段 HTML
    kpi = ("<div class='box'><strong>本月触发 %d 次</strong>（需动作 %d / 留意 %d）｜"
           "采纳 <strong>%d</strong> · 忽略 <strong>%d</strong> · 放弃 %d · 待填 <strong>%d</strong><br>"
           "采纳后 20 日均值 %s（超额 %s）｜忽略后 20 日均值 %s（机会成本 %s）<br>%s</div>" % (
               len(rows), red, yel, len(adopted), len(ignored), len(abandoned), len(pending),
               _num(a20), _num(ae20), _num(i20), _num(ie20), _esc(verdict)))

    pend_html = ("<div class='box'>待补决策：%s</div>" % _esc("、".join(
        "%s %s %s" % (e["date"], e["code"], e["name"]) for e in pending)) if pending else
        "<div class='box'>本月所有触发均已标注采纳/忽略，闭环完整。</div>")

    trs = []
    for e in rows:
        o = e.get("outcome") or {}
        lvl_cls = "red" if e.get("level") == "需动作" else "yellow"
        ad = e.get("adopted") or "待填"
        tag_cls = "green" if ad == "采纳" else ("gray" if ad == "待填" else "yellow")
        tag_txt = o.get("tag") or "待归因"
        trs.append(
            "<tr><td>%s</td><td><strong>%s</strong> %s</td><td><span class='tag %s'>%s</span></td>"
            "<td class='n'>%s</td><td class='n'>%s</td><td class='n'>%s</td>"
            "<td><span class='tag %s'>%s</span><br>%s</td><td class='n'>%s</td>"
            "<td class='n'>%s</td><td class='n'>%s</td><td class='n'>%s</td>"
            "<td class='note'>%s<br>人工：%s<br>复盘：%s</td></tr>" % (
                _esc(e["date"]), _esc(e["code"]), _esc(e["name"]), lvl_cls, _esc(e["level"]),
                "%.2f" % e["price"] if e.get("price") else "—",
                "%.2f" % e["trigger"] if e.get("trigger") else "—",
                _num(e.get("dy3"), "%", 2), tag_cls, _esc(ad), _esc(tag_txt),
                "%.2f" % e["adoptPrice"] if e.get("adoptPrice") else "—",
                _num(o.get("r5")), _num(o.get("r20")), _num(o.get("e20")),
                _esc(e.get("why")), _esc(e.get("reason") or "—"), _esc(e.get("review") or "—")))

    body = ("<html><head><meta charset='utf-8'><style>%s</style></head><body>"
            "<h2>决策日志月度汇总 · %s</h2>%s"
            "<h3>一、触发 → 是否采纳</h3>%s"
            "<h3>二、逐条明细与结果归因</h3>"
            "<table><thead><tr><th>触发日</th><th>标的</th><th>级别</th><th class='n'>触发价</th>"
            "<th class='n'>口径价</th><th class='n'>3年均息</th><th>决策 / 归因</th>"
            "<th class='n'>执行价</th><th class='n'>5日</th><th class='n'>20日</th><th class='n'>20日超额</th>"
            "<th>触发原因 / 人工理由 / 复盘</th></tr></thead><tbody>%s</tbody></table>"
            "<p class='foot'>口径：20 日收益＝触发价（若已执行则取执行价）至其后第 20 个交易日收盘涨跌幅；"
            "20 日超额＝同期中证红利低波指数（H30269）收益之差；样本未满 20 个交易日显示「—」并标待归因。"
            "归因只衡量信号与纪律的有效性，不构成投资建议。市场有风险，投资需谨慎。</p></body></html>" % (
                CSS, _esc(month), kpi, pend_html, "".join(trs)))

    # Markdown 版（便于归档与手工补录）
    md = ["# 决策日志月度汇总 · %s" % month, "", verdict, "",
          "| 指标 | 值 |", "|---|---:|",
          "| 触发次数 | %d（需动作 %d / 留意 %d） |" % (len(rows), red, yel),
          "| 采纳 / 忽略 / 放弃 / 待填 | %d / %d / %d / %d |" % (len(adopted), len(ignored), len(abandoned), len(pending)),
          "| 采纳后 20 日均值（超额） | %s（%s） |" % (_md_num(a20), _md_num(ae20)),
          "| 忽略后 20 日均值（机会成本） | %s（%s） |" % (_md_num(i20), _md_num(ie20)),
          "", "## 逐条明细", "",
          "| 触发日 | 代码 | 名称 | 级别 | 触发价 | 决策 | 执行价 | 5日 | 20日 | 20日超额 | 归因 | 理由 |",
          "|---|---|---|---|---:|---|---:|---:|---:|---:|---|---|"]
    for e in rows:
        o = e.get("outcome") or {}
        md.append("| %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |" % (
            e["date"], e["code"], e["name"], e["level"],
            "%.2f" % e["price"] if e.get("price") else "—",
            e.get("adopted") or "待填",
            "%.2f" % e["adoptPrice"] if e.get("adoptPrice") else "—",
            _md_num(o.get("r5")), _md_num(o.get("r20")), _md_num(o.get("e20")),
            o.get("tag") or "待归因", (e.get("reason") or e.get("why") or "").replace("|", "/")[:80]))

    html_out = os.path.join(BASE_DIR, "决策日志_%s.html" % month)
    md_out = os.path.join(BASE_DIR, "决策日志_%s.md" % month)
    io.open(html_out, "w", encoding="utf-8").write(body)
    io.open(md_out, "w", encoding="utf-8").write("\n".join(md) + "\n")

    if do_email:
        subject = "【决策日志月报】%s｜触发 %d · 采纳 %d · 忽略 %d · 待填 %d" % (
            month, len(rows), len(adopted), len(ignored), len(pending))
        notify_email.send_mail(subject, body, verdict)
        log["lastMonthly"] = today
        save_log(log)
        print("EMAIL SENT:", subject)
    print("MONTHLY:", month, "| rows", len(rows), "| pending", len(pending))
    print("HTML:", html_out)
    print("MD  :", md_out)
    return log


TEMPLATE = """# 决策日志模板（人工填报部分）

> 机器负责「何时触发、触发价、触发原因」，你只填「是否采纳、为什么、事后怎么看」。
> 对应数据文件：`decision_log.json`（机器写入）与 `watch_state.json`（事件源）。
> 每月 1 日后首个交易日 15:20，系统自动汇总并发送 QQ 邮箱月报。

## 一、每条触发的填报字段

| 字段 | 谁填 | 说明 |
|---|---|---|
| `date` / `code` / `name` / `level` | 机器 | 触发日、代码、名称、需动作/留意 |
| `price` / `trigger` / `why` / `action` | 机器 | 触发时现价、触发价、触发原因、系统建议动作 |
| `dy3` / `vol` / `quality` | 机器 | 3 年均息、年化波动率、质量闸门状态 |
| **`adopted`** | **人工** | `采纳` / `忽略` / `放弃`（不填则月报持续标「待填」） |
| **`adoptPrice` / `shares`** | **人工** | 采纳时的实际成交价与股数，未执行留空 |
| **`reason`** | **人工** | 为什么采纳或忽略：写清当时核对了什么（财报/分红可持续性/行业趋势/资金占用） |
| **`review`** | **人工** | 事后复盘：事后看这个决定对在哪、错在哪，下月是否调整纪律 |
| `outcome.r20 / e20 / tag` | 机器 | 触发后 20 日收益、相对红利低波超额、归因标签 |

## 二、填报口径（防止事后给自己找理由）

1. **当天或次日补录，不许月底凭记忆补**：记录的是「当时的判断」，不是「事后正确的判断」。
2. **`忽略` 不等于「没买」**：触发价到了、你决定不买，必须填 `忽略` + 理由；否则月报会把它算进「待填」，无法统计纪律有效性。
3. **`放弃` 专指质量闸门降级、主动移出观察名单**：与「价格到了但暂不买」区分开。
4. **理由必须包含至少一条可核验事实**（如「3 年均息 7.05% 且 FCF 覆盖 1.3x」「派息率 109% 不可持续」），不许只写「感觉不对」。
5. **执行价优先用实际成交价**：若采纳但没成交，填 `放弃` 并注明「挂单未成交」。

## 三、归因判断标准（机器自动打标，人复核）

| 决策 | 条件 | 标签 | 含义 |
|---|---|---|---|
| 采纳 | 20 日收益 > 0 且跑赢红利低波 | 有效信号 | 触发纪律与选股口径同时奏效 |
| 采纳 | 20 日收益 ≤ 0 | 触发后走弱 | 该买点或基本面核验有漏，需复盘 |
| 忽略 | 20 日收益 < 0 | 避开回撤 | 谨慎是对的，总结当时的判断依据 |
| 忽略 | 20 日收益 ≥ 0 | 错过上涨 | 算机会成本；若连续多次，检查门槛是否过严 |
| 任一 | 未满 20 个交易日 | 待归因 | 自动随后续快照补齐 |

## 四、快速填报命令

```bash
cd E:/小胡同学/个人提升
python decision_log.py sync
python decision_log.py set 2026-12-30 000651 采纳 "3年均息7.05%、FCF覆盖通过、低波18.2%，按纪律建首批" --price 39.70 --shares 100
python decision_log.py set 2026-12-30 600989 放弃 "质量降级：FCF覆盖1.11x且OCF/净利走弱，移出等回调"
python decision_log.py monthly --month 2026-12
```

## 五、月度复盘 4 问（每月花 10 分钟）

1. 本月「有效信号 + 避开回撤」合计占比多少？是否高于「触发后走弱 + 错过上涨」？
2. 错过上涨的标的，共同点是什么（估值分位不够低？质量门槛太严？消息面没核？）
3. 采纳后走弱的标的，触发前是否出现过质量闸门「留意」却被忽略？
4. 下月要不要调整触发价或闸门？**一次只改一条口径**，并记下修改日期，便于归因对比。

---
> 免责声明：决策日志只记录信号与个人决策，用于纪律复盘，不构成投资建议。市场有风险，投资需谨慎。
"""


def write_template():
    io.open(TPL_PATH, "w", encoding="utf-8").write(TEMPLATE)
    print("TEMPLATE:", TPL_PATH)
    return TPL_PATH


def main():
    args = sys.argv[1:]
    if not args or args[0] == "sync":
        sync()
    elif args[0] == "template":
        write_template()
    elif args[0] == "set":
        if len(args) < 4:
            print("用法: python decision_log.py set <YYYY-MM-DD> <代码> <采纳|忽略|放弃> [理由] [--price P] [--shares N] [--review T]")
            return
        date, code, adopted = args[1], args[2], args[3]
        reason = ""
        price = shares = review = None
        i = 4
        while i < len(args):
            a = args[i]
            if a == "--price" and i + 1 < len(args):
                price = args[i + 1]; i += 2
            elif a == "--shares" and i + 1 < len(args):
                shares = args[i + 1]; i += 2
            elif a == "--review" and i + 1 < len(args):
                review = args[i + 1]; i += 2
            else:
                reason = (reason + " " + a).strip(); i += 1
        set_decision(date, code, adopted, reason, price, shares, review)
    elif args[0] == "monthly":
        month = None
        if "--month" in args:
            month = args[args.index("--month") + 1]
        monthly(month, "--email" in args)
    elif args[0] == "--monthly-auto":
        # 每月 1~7 日首个交易日运行：本月尚未发过则生成并发送
        now = datetime.now(CN_TZ)
        ym = now.strftime("%Y-%m")
        log = load_log()
        if log.get("lastMonthly") == ym:
            print("SKIP: 本月月报已发送（%s）" % ym)
            return
        monthly(ym, True)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
