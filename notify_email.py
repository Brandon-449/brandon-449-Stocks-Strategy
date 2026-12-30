#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
股票策略工作台 · 分级事件简报与 QQ 邮箱推送
读取内置快照与观察名单，按「口径三修」计算质量状态，做分级事件去重，
生成三段式简报（今日动作 / 组合与基准 / 明细表）并通过 SMTP SSL 发送。

环境变量（在 GitHub Actions Secrets 中配置，切勿写入代码或提交到仓库）：
  QQ_EMAIL_USER       发件 QQ 邮箱，例如 1520214094@qq.com
  QQ_EMAIL_AUTH_CODE  QQ 邮箱 SMTP 授权码（非登录密码）
  QQ_EMAIL_TO         收件邮箱，默认同 QQ_EMAIL_USER
  HOLDING_CODE        可选，持仓代码（如 002532）
  HOLDING_COST        可选，持仓成本（如 11.343）
  HOLDING_SHARES      可选，持仓股数（如 2800）
  HOLDING_STOP        可选，止损位（如 8.94）

用法：
  python notify_email.py --dry-run                 # 本地预览，不发邮件
  python notify_email.py --dry-run --force         # 本地强制生成（跳过交易日检查）
  python notify_email.py --check-only              # 仅判断交易日，写入 GITHUB_OUTPUT
  python notify_email.py                           # 正式发送
"""
import io
import json
import os
import re
import smtplib
import sys
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import stock_fetch

CN_TZ = timezone(timedelta(hours=8))
SMTP_HOST = "smtp.qq.com"
SMTP_PORT = 465
HTML_PATH = stock_fetch.HTML_PATH
STATE_PATH = os.path.join(stock_fetch.BASE_DIR, "watch_state.json")
RESEARCH_PATH = os.path.join(stock_fetch.BASE_DIR, "research", "watch_research.json")
PREVIEW_PATH = HTML_PATH.replace(".html", "_邮件预览.html")

# 指数对照：A 股三大指数 + 红利低波（固定基准）+ 红利低波100（辅助）
INDEX_SECIDS = ["1.000001", "0.399001", "0.399006", "2.H30269", "2.930955"]
Q_RANK = {"正常": 0, "留意": 1, "降级": 2}


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def price_of(d):
    s = d.get("snap") or {}
    v = s.get("f43") or s.get("f60") or 0
    return v / 100.0 if v else None


def chg_of(d):
    s = d.get("snap") or {}
    v = s.get("f170")
    return v / 100.0 if v is not None else None


def parse_triggers(text):
    """从触发价文案解析首批 / 加码价，例如 '≤207 分批 · ≤186 加码'。"""
    nums = [float(x) for x in re.findall(r"[≤<]+\s*(\d+(?:\.\d+)?)", text or "")]
    if not nums:
        ranges = re.findall(r"(\d+(?:\.\d+)?)\s*[～~至-]\s*(\d+(?:\.\d+)?)", text or "")
        if ranges:
            nums = [float(ranges[0][1])]
    return (nums[0] if len(nums) > 0 else None,
            nums[1] if len(nums) > 1 else None)


def is_trading_day():
    """以上证指数最新成交时间戳判断是否交易日；偶发断连重试 3 次，仍失败按工作日兜底。"""
    last = None
    for _ in range(3):
        try:
            j = stock_fetch.http_json(
                "https://push2.eastmoney.com/api/qt/stock/get?secid=1.000001&fields=f86,f43,f58", timeout=12)
            ts = (j.get("data") or {}).get("f86")
            if not ts:
                raise RuntimeError("指数无时间戳")
            ts = float(ts)
            if ts > 1e11:
                ts /= 1000.0
            dt = datetime.fromtimestamp(ts, CN_TZ)
            today = datetime.now(CN_TZ).date()
            return dt.date() == today, "上证指数最新成交 " + dt.strftime("%Y-%m-%d %H:%M")
        except Exception as exc:
            last = exc
            import time
            time.sleep(1.0)
    wk = datetime.now(CN_TZ).weekday() < 5
    return wk, ("接口短暂波动，按%s处理" % ("工作日" if wk else "非交易日"))


def fetch_indices():
    """批量获取三大指数与红利低波基准，失败时返回空列表不阻断主流程。"""
    try:
        url = ("https://push2.eastmoney.com/api/qt/ulist.np/get?secids="
               + ",".join(INDEX_SECIDS) + "&fields=f2,f3,f4,f12,f14")
        j = stock_fetch.http_json(url, timeout=12)
        diff = ((j.get("data") or {}).get("diff") or [])
        out = []
        for r in diff:
            out.append({"name": r.get("f14"), "code": r.get("f12"),
                        "price": (r.get("f2") or 0) / 100.0,
                        "chg": (r.get("f3") or 0) / 100.0})
        return out
    except Exception:
        return []


def load_state():
    if os.path.exists(STATE_PATH):
        try:
            return json.load(io.open(STATE_PATH, encoding="utf-8"))
        except Exception:
            pass
    return {"updated": "", "lastWeeklyConfirm": "", "stocks": {}, "events": []}


def save_state(state):
    state["updated"] = datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")
    io.open(STATE_PATH, "w", encoding="utf-8").write(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def color_num(v, suffix="%", digits=2):
    if v is None:
        return '<span style="color:#888">—</span>'
    cls = "#c00000" if v > 0 else ("#008000" if v < 0 else "#555555")
    sign = "+" if v > 0 else ""
    return '<span style="color:%s">%s%s%s</span>' % (cls, sign, format(v, ".%df" % digits), suffix)


def metrics_of(d):
    """从快照取口径三修指标；旧快照缺字段时按同一函数补算。"""
    m = dict(d.get("metrics") or stock_fetch.calc_metrics(d))
    if not m.get("volTag") and m.get("vol") is not None:
        v = m["vol"]
        m["volTag"] = "低波" if v < 25 else ("中波" if v < 35 else "高波")
    return m


def load_research():
    """读取研究增强包（每周由 WorkBuddy 会话内连接器刷新并随仓库提交）。"""
    try:
        return json.load(io.open(RESEARCH_PATH, encoding="utf-8"))
    except Exception:
        return {"updated": "", "stocks": {}}


def light_tag(light):
    cls = "red" if light == "红灯" else ("yellow" if light == "黄灯" else "green")
    return '<span class="tag %s">%s</span>' % (cls, light or "绿灯")


CSS = ("body{font-family:-apple-system,'Segoe UI','Microsoft YaHei',sans-serif;font-size:13px;color:#222;line-height:1.6}"
       "h2{font-size:15px;font-weight:500;margin:16px 0 8px}"
       "h3{font-size:14px;font-weight:500;margin:18px 0 8px}"
       "table{border-collapse:collapse;width:100%;font-size:12px}"
       "th,td{border:1px solid #ddd;padding:5px 7px;text-align:left;vertical-align:top}"
       "th{background:#f5f6f8;font-weight:500}"
       "td.n{text-align:right;white-space:nowrap}"
       "td.note{color:#666;font-size:11px;max-width:240px}"
       ".box{padding:10px 12px;background:#f7f8fa;border:1px solid #e5e7eb;border-radius:6px}"
       ".act{padding:10px 12px;border:1px solid #e5e7eb;border-radius:6px;margin:6px 0}"
       ".act.red{background:#fdf3f3;border-left:3px solid #c00000}"
       ".act.yellow{background:#fdfaf0;border-left:3px solid #b8860b}"
       ".tag{display:inline-block;padding:1px 6px;border-radius:4px;font-size:11px;margin-right:6px}"
       ".tag.red{background:#fdeaea;color:#a00000}"
       ".tag.yellow{background:#fdf3d8;color:#8a6200}"
       ".tag.gray{background:#eef0f3;color:#555}"
       ".tag.green{background:#eaf6ee;color:#166534}"
       ".foot{color:#888;font-size:11px;margin-top:16px;border-top:1px solid #eee;padding-top:8px}")


def build_report(html, snap, seed, note, state, indices, today, force=False):
    stocks = snap.get("stocks") or {}
    rmap = load_research().get("stocks") or {}
    good_price = [s for s in seed.get("stocks", []) if s.get("group") == "good_price"]
    good_wait = [s for s in seed.get("stocks", []) if s.get("group") == "good_wait"]
    updated = snap.get("updated") or "—"
    want = [str(s.get("code")) for s in seed.get("stocks", [])]
    fresh = sum(1 for c in want if str((stocks.get(c) or {}).get("fetchedAt", "")).startswith(today))
    fresh_txt = "今日已更新 %d/%d" % (fresh, len(want))

    old_stocks = state.get("stocks") or {}
    new_state = {"updated": "", "lastWeeklyConfirm": state.get("lastWeeklyConfirm", ""),
                 "stocks": {}, "events": list(state.get("events") or [])[-200:]}
    events = []          # 当日新发生的分级事件（用于决定是否推送）
    event_log = []       # 落盘留痕的事件（供决策日志月度归因）
    active_red, active_yellow = [], []
    rows_price, rows_wait, chgs = [], [], []

    # 距首批触发 5% 内只提醒最近 3 只，避免首屏被"留意"淹没
    near_candidates = []
    for s in good_price:
        c = str(s.get("code"))
        d = stocks.get(c)
        if not d:
            continue
        t1, _ = parse_triggers(s.get("trigger"))
        p = price_of(d)
        if p and t1:
            dist = (p / t1 - 1) * 100
            if 0 < dist <= 5:
                near_candidates.append((dist, c))
    near_set = set(c for _, c in sorted(near_candidates)[:3])

    for s in good_price + good_wait:
        c = str(s.get("code"))
        d = stocks.get(c)
        if not d:
            continue
        m = metrics_of(d)
        r = rmap.get(c) or {}
        disc = r.get("discount") or 1.0
        dy3_raw = m.get("dy3")
        dy3_eff = (dy3_raw * disc) if (dy3_raw is not None and disc != 1.0) else dy3_raw
        m_q = dict(m)
        m_q["dy3"] = dy3_eff
        q, reasons = stock_fetch.quality_of(m_q, d.get("industry"))
        if disc != 1.0 and reasons:
            reasons = ["3年均息 %.2f%%→%.2f%%（预期下修8折）低于4%%" % (dy3_raw or 0, dy3_eff or 0)
                       if x.startswith("3年均息") else x for x in reasons]
        light = r.get("light") or "绿灯"
        p, chg = price_of(d), chg_of(d)
        if chg is not None:
            chgs.append(chg)
        t1, t2 = parse_triggers(s.get("trigger"))
        dist = (p / t1 - 1) * 100 if (p and t1) else None
        old = old_stocks.get(c) or {}
        oq = old.get("quality")
        q_down = (oq in Q_RANK and Q_RANK[q] > Q_RANK[oq])
        is_gp = s.get("group") == "good_price"

        if is_gp:
            if dist is not None and dist <= 0 and q != "降级" and light == "红灯":
                level = "留意"
                why = "现价 %.2f ≤ 首批触发 %.2f，但公告红灯（%s）" % (
                    p, t1, "；".join(r.get("flags") or ["风险事件"]))
                action = "暂停买入，先核验公告原文与风险释放情况"
            elif dist is not None and dist <= 0 and q != "降级":
                level = "需动作"
                why = "现价 %.2f ≤ 首批触发 %.2f，且质量闸门%s" % (p, t1, "正常" if q == "正常" else "仅 1 项留意")
                action = "可按纪律分批建首批；买入前人工核对财报、分红可持续性与行业趋势"
            elif dist is not None and dist <= 0:
                level = "留意"
                why = "已到触发价 %.2f，但质量降级（%s）" % (t1, "；".join(reasons))
                action = "暂停买入，先复核基本面；必要时从好价格组移出"
            elif dist is not None and dist <= 5 and c in near_set:
                level = "留意"
                why = "距首批触发还需跌 %.1f%%" % dist
                action = "挂价格提醒，不主动操作"
            elif q_down or q == "降级":
                level = "留意"
                why = ("质量由 %s 降为 %s（%s）" % (oq or "—", q, "；".join(reasons))) if q_down else ("质量降级（%s）" % "；".join(reasons))
                action = "复核并考虑移出好价格组，暂停加仓"
            else:
                level = "静默"
                why, action = "", ""
        else:
            if q_down or q == "降级":
                level = "留意"
                why = ("质量由 %s 降为 %s（%s）" % (oq or "—", q, "；".join(reasons))) if q_down else ("质量降级（%s）" % "；".join(reasons))
                action = "从等回调清单降级，取消等待"
            elif dist is not None and dist <= 0:
                level = "留意"
                why = "已达等待上限 %.2f，且质量%s" % (t1, "正常" if q == "正常" else "留意")
                action = "转入好价格组复核，确认估值分位与触发条件后再考虑"
            else:
                level = "静默"
                why, action = "", ""

        if level != "静默" and not why:
            why = "质量 %s" % q
            action = action or "按纪律观察，暂不操作"

        addon = []
        if disc != 1.0:
            addon.append("2026E净利同比 %+.1f%%，3年均息 %.2f%%→%.2f%%（8折）" % (
                r.get("npYoy26") or 0, dy3_raw or 0, dy3_eff or 0))
        if light != "绿灯" and level != "静默" and light not in why:
            addon.append("公告%s：%s" % (light, "；".join(r.get("flags") or [])[:80] or "见明细"))
        if addon and level != "静默":
            why += "；" + "；".join(addon)
        why = why.replace("<", "＜").replace(">", "＞")

        # 状态变化才产生新事件，避免同一信号天天推送
        is_new = force or (level != "静默" and (level != (old.get("lastLevel") or "静默") or q_down))
        hist = list(old.get("history") or [])
        if q_down:
            hist.append("%s 质量 %s→%s（%s）" % (today, oq or "—", q, "；".join(reasons)))
        if level != "静默" and level != old.get("lastLevel"):
            hist.append("%s %s→%s" % (today, old.get("lastLevel") or "静默", level))
        if is_new:
            ev = {"date": today, "code": c, "name": d.get("name"), "level": level,
                  "price": p, "trigger": t1, "why": why, "action": action,
                  "quality": q, "dy3": dy3_eff, "dy3Raw": dy3_raw, "discount": disc,
                  "targetPrice": r.get("targetPrice"), "targetChg": r.get("targetChg"),
                  "npYoy26": r.get("npYoy26"), "light": light,
                  "vol": m.get("vol"), "volTag": m.get("volTag"), "fcfCover": m.get("fcfCover")}
            if level != "静默":
                events.append({"level": level, "code": c, "name": d.get("name"), "why": why, "action": action})
                event_log.append(ev)
        if level == "需动作":
            active_red.append("%s %s" % (c, d.get("name")))
        elif level == "留意":
            active_yellow.append("%s %s" % (c, d.get("name")))

        new_state["stocks"][c] = {
            "stage": s.get("group"), "addedAt": old.get("addedAt") or today,
            "lastLevel": level, "lastNotified": (today if is_new else old.get("lastNotified") or ""),
            "quality": q, "history": hist[-30:],
        }

        vol_txt = ("%.1f%% %s" % (m["vol"], m.get("volTag"))) if m.get("vol") is not None else "—"
        q_tag = '<span class="tag %s">%s</span>' % (
            "gray" if q == "正常" else ("yellow" if q == "留意" else "red"), q)
        dist_txt = ("<strong>已触发 %.1f%%</strong>" % dist) if (dist is not None and dist <= 0) else (
            "还需跌 %.1f%%" % dist if dist is not None else "—")
        dy3_txt = ("%.2f%%" % dy3_eff) if dy3_eff is not None else "—"
        if disc != 1.0:
            dy3_txt += "<br><span style='color:#b8860b'>8折前 %.2f%%</span>" % (dy3_raw or 0)
        metrics_txt = ("3年均息 %s（单点 %.2f%%）｜FCF覆盖 %sx｜波动 %s｜%s" % (
            ("%.2f%%" % dy3_eff) if dy3_eff is not None else "—", m.get("dy12") or 0,
            "—" if m.get("fcfCover") is None else "%.2f" % m["fcfCover"],
            vol_txt, "；".join(reasons) or "闸门通过"))
        fwd_txt = ("目标 %.2f（%s）<br>26E净利 %+.1f%%｜%d家" % (
            r["targetPrice"], color_num(r.get("targetChg"), "%", 1),
            r.get("npYoy26") or 0, r.get("instCount") or 0)) if r.get("targetPrice") else "—"
        notice_txt = light_tag(light) + (
            "<br><span style='color:#666'>%s</span>" % esc((r.get("flags") or [""])[0])[:90]
            if r.get("flags") else "")
        if is_gp:
            rows_price.append(
                "<tr><td>%s</td><td>%s</td><td class='n'>%s</td><td class='n'>%s</td>"
                "<td class='n'>%s</td><td class='n'>%s</td><td class='n'>%s</td><td class='n'>%s</td>"
                "<td>%s</td><td class='note'>%s</td><td class='note'>%s</td><td class='note'>%s<br>%s</td></tr>" % (
                    esc(c), esc(d.get("name")),
                    ("%.2f" % p) if p else "—", color_num(chg),
                    ("%.2f" % t1) if t1 else esc(s.get("trigger", "—")),
                    ("%.2f" % t2) if t2 else "—", dist_txt,
                    dy3_txt, q_tag, fwd_txt, notice_txt,
                    esc(metrics_txt), esc(s.get("note", ""))))
        else:
            rows_wait.append(
                "<tr><td>%s</td><td>%s</td><td class='n'>%s</td><td class='n'>%s</td>"
                "<td class='n'>%s</td><td class='n'>%s</td><td class='n'>%s</td><td>%s</td>"
                "<td class='note'>%s</td><td class='note'>%s</td><td class='note'>%s<br>%s</td></tr>" % (
                    esc(c), esc(d.get("name")),
                    ("%.2f" % p) if p else "—", color_num(chg),
                    dy3_txt,
                    ("%.2f" % m["vol"]) if m.get("vol") is not None else "—",
                    ("距上限 +%.1f%%" % dist) if dist is not None else esc(s.get("trigger", "—")),
                    q_tag, fwd_txt, notice_txt,
                    esc(metrics_txt), esc(s.get("note", ""))))

    # 第一段：今日动作
    if events:
        act_parts = []
        for e in events:
            cls = "red" if e["level"] == "需动作" else "yellow"
            act_parts.append(
                "<div class='act %s'><span class='tag %s'>%s</span><strong>%s %s</strong>｜%s"
                "<br><span style='color:#666'>建议动作：%s</span></div>" % (
                    cls, cls, "需动作" if cls == "red" else "留意",
                    esc(e["code"]), esc(e["name"] or ""), esc(e["why"]), esc(e["action"])))
        actions_html = "".join(act_parts)
    else:
        actions_html = ("<div class='box'>今日无新触发信号。当前持续状态：需动作 %d 只%s，留意 %d 只%s。"
                        "网页版明细随时可看，本邮件遵循「平时安静、有事才响」。</div>" % (
                            len(active_red), ("（" + esc("、".join(active_red)) + "）") if active_red else "",
                            len(active_yellow), ("（" + esc("、".join(active_yellow)) + "）") if active_yellow else ""))

    # 第二段：组合与基准
    idx_rows = "".join(
        "<tr><td>%s</td><td class='n'>%.2f</td><td class='n'>%s</td></tr>" % (
            esc(x["name"]), x["price"], color_num(x["chg"])) for x in indices)
    pool_chg = sum(chgs) / len(chgs) if chgs else None
    idx_rows += ("<tr><td><strong>观察池等权（%d 只）</strong></td><td class='n'>—</td><td class='n'>%s</td></tr>" % (
        len(chgs), color_num(pool_chg)))
    hold_html = ""
    hc = os.environ.get("HOLDING_CODE", "").strip()
    if hc and hc in stocks:
        try:
            cost = float(os.environ.get("HOLDING_COST", "0"))
            shares = int(os.environ.get("HOLDING_SHARES", "0"))
            stop = float(os.environ.get("HOLDING_STOP", "0"))
            p = price_of(stocks[hc])
            pl = (p / cost - 1) * 100 if (p and cost) else None
            mv = p * shares if (p and shares) else None
            hold_html = (
                "<h3>持仓风控 · %s</h3>"
                "<p>现价 <strong>%.2f</strong>｜成本 %.3f｜%d 股｜市值 %.0f 元｜浮盈/亏 %s｜硬止损 %.2f</p>" % (
                    esc(hc), p or 0, cost, shares, mv or 0, color_num(pl), stop))
        except Exception:
            pass

    n_red = sum(1 for e in events if e["level"] == "需动作")
    n_yellow = sum(1 for e in events if e["level"] == "留意")
    level = "需动作" if n_red else ("留意" if n_yellow else "无动作")
    subject = "【%s】%s｜需动作 %d · 留意 %d" % (level, today, n_red, n_yellow)
    rdate = load_research().get("consensusDate") or "—"
    summary = "行情截至 %s｜%s｜%s｜一致预期 %s｜基准：红利低波" % (esc(updated), esc(note), esc(fresh_txt), esc(rdate))

    body = (
        "<html><head><meta charset='utf-8'><style>%s</style></head><body>"
        "<h2>今日动作（%s）</h2>%s"
        "<h3>组合与基准</h3><div class='box'>%s</div>"
        "<table><thead><tr><th>指数 / 组合</th><th class='n'>点位</th><th class='n'>当日涨跌</th></tr></thead>"
        "<tbody>%s</tbody></table>%s"
        "<h3>一、好公司 · 好价格（%d 只）</h3>"
        "<table><thead><tr><th>代码</th><th>名称</th><th class='n'>现价</th><th class='n'>涨跌</th>"
        "<th class='n'>首批触发</th><th class='n'>加码触发</th><th class='n'>距离</th>"
        "<th class='n'>3年均息(折后)</th><th>质量</th><th>前瞻一致预期</th><th>公告红绿灯</th><th>口径三修明细 / 逻辑与硬伤</th></tr></thead><tbody>%s</tbody></table>"
        "<h3>二、好公司 · 等回调（%d 只）</h3>"
        "<table><thead><tr><th>代码</th><th>名称</th><th class='n'>现价</th><th class='n'>涨跌</th>"
        "<th class='n'>3年均息(折后)</th><th class='n'>年化波动</th><th class='n'>距离</th>"
        "<th>质量</th><th>前瞻一致预期</th><th>公告红绿灯</th><th>口径三修明细 / 逻辑与硬伤</th></tr></thead><tbody>%s</tbody></table>"
        "<p class='foot'>口径：3 年平均股息率＝分红所属年度近 3 个完整年度已实施派息均值÷现价；"
        "FCF 覆盖＝近 2 年报 (经营现金流−购建长期资产)/总股本 ÷ 3 年均每股派息（金融类豁免）；"
        "年化波动率＝近 250 交易日日收益标准差×√250（&lt;25%% 低波 / 25~35%% 中波 / &gt;35%% 高波）。"
        "质量闸门 4 项（3 年均息≥4%%、年报 ROE≥10%%、FCF 覆盖≥1.2x、OCF/净利≥0.8），0 项不过=正常 / 1 项=留意 / ≥2 项=降级。"
        "前瞻折扣：机构一致预期当年净利同比 &lt; −10%% 时，3 年均息 ×0.8 后再过闸门与触发判断；公告红灯时「需动作」降级为「留意」。<br>"
        "研究增强包（一致预期与公告红绿灯）每周刷新，来源 AlphaClue，仅作交叉验证；触发价与风控位仅为观察纪律，推送为信号而非买入通知书，每条均需人工核验财报、分红可持续性与行业趋势。<br>"
        "免责声明：以上基于公开数据与量化筛选，仅供参考，不构成投资建议。市场有风险，投资需谨慎。</p>"
        "</body></html>" % (CSS, esc(level), actions_html, summary, idx_rows, hold_html,
                            len(good_price), "".join(rows_price), len(good_wait), "".join(rows_wait)))
    if event_log:
        seen = set((str(x.get("date")), str(x.get("code")), str(x.get("level"))) for x in new_state["events"])
        for ev in event_log:
            key = (ev["date"], ev["code"], ev["level"])
            if key not in seen:
                new_state["events"].append(ev)
                seen.add(key)
        new_state["events"] = new_state["events"][-200:]

    text = "%s %s｜%s｜需动作 %d 留意 %d" % (level, today, note, n_red, n_yellow)
    return subject, body, text, level, new_state, events


def build_weekly_quiet(state, today, note, updated, fresh_txt):
    """全周无动作时的周五一行确认。"""
    stocks = state.get("stocks") or {}
    red = ["%s %s" % (c, v.get("quality", "")) for c, v in stocks.items() if v.get("lastLevel") == "需动作"]
    yel = [c for c, v in stocks.items() if v.get("lastLevel") == "留意"]
    subject = "【本周无动作】%s｜观察名单静默确认" % today
    body = ("<html><head><meta charset='utf-8'><style>%s</style></head><body>"
            "<div class='box'>本周无新触发信号（数据截至 %s｜%s｜%s）。"
            "持续状态：需动作 %d 只%s，留意 %d 只%s。按「平时安静、有事才响」规则，仅周五发送本行确认；"
            "完整明细请打开在线工作台查看。</div>"
            "<p class='foot'>免责声明：以上基于公开数据，仅供参考，不构成投资建议。</p></body></html>" % (
                CSS, esc(updated), esc(note), esc(fresh_txt),
                len(red), ("：" + esc("、".join(red))) if red else "",
                len(yel), ("：" + esc("、".join(yel))) if yel else ""))
    text = "本周无动作 %s｜%s" % (today, note)
    return subject, body, text


def send_mail(subject, body, text):
    user = os.environ.get("QQ_EMAIL_USER", "").strip()
    code = os.environ.get("QQ_EMAIL_AUTH_CODE", "").strip()
    to = os.environ.get("QQ_EMAIL_TO", user).strip()
    if not user or not code:
        raise RuntimeError("缺少 QQ_EMAIL_USER 或 QQ_EMAIL_AUTH_CODE 环境变量")
    msg = MIMEMultipart("alternative")
    msg["From"] = user
    msg["To"] = to
    msg["Subject"] = Header(subject, "utf-8")
    msg.attach(MIMEText(text, "plain", "utf-8"))
    msg.attach(MIMEText(body, "html", "utf-8"))
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=20) as srv:
        srv.login(user, code)
        srv.sendmail(user, [to], msg.as_string())
    print("MAIL SENT -> %s | %s" % (to, subject))


def main():
    args = sys.argv[1:]
    dry = "--dry-run" in args
    force = "--force" in args
    check_only = "--check-only" in args
    if check_only:
        ok, note = is_trading_day()
        print("TRADING:", ok, "|", note)
        if os.environ.get("GITHUB_OUTPUT"):
            with io.open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
                f.write("is_trading=%s\n" % ("true" if ok else "false"))
        return
    html = io.open(HTML_PATH, encoding="utf-8").read()
    snap = stock_fetch.read_snapshot(html)
    seed = stock_fetch.read_watch_seed(html)
    if not snap.get("stocks") or not seed.get("stocks"):
        raise RuntimeError("快照或观察名单为空")

    trading, note = (True, "本地强制模式") if force else is_trading_day()
    print("TRADING:", trading, "|", note)
    if os.environ.get("GITHUB_OUTPUT"):
        with io.open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write("is_trading=%s\n" % ("true" if trading else "false"))
    if not trading:
        print("SKIP: 非交易日，不发送邮件")
        return

    today_dt = datetime.now(CN_TZ)
    today = today_dt.strftime("%Y-%m-%d")
    state = load_state()
    indices = fetch_indices()
    subject, body, text, level, new_state, events = build_report(
        html, snap, seed, note, state, indices, today, force)
    save_state(new_state)

    want = [str(s.get("code")) for s in seed.get("stocks", [])]
    stocks = snap.get("stocks") or {}
    fresh = sum(1 for c in want if str((stocks.get(c) or {}).get("fetchedAt", "")).startswith(today))
    fresh_txt = "今日已更新 %d/%d" % (fresh, len(want))

    if os.environ.get("GITHUB_OUTPUT"):
        with io.open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write("level=%s\nevents=%d\n" % (level, len(events)))

    if not events and not force:
        if today_dt.weekday() == 4 and state.get("lastWeeklyConfirm") != today:
            new_state["lastWeeklyConfirm"] = today
            save_state(new_state)
            subject, body, text = build_weekly_quiet(new_state, today, note, snap.get("updated") or "—", fresh_txt)
            print("WEEKLY QUIET CONFIRM")
        else:
            print("SILENT: 无新事件，不推送（周五将发一行确认）")
            return
    if dry:
        io.open(PREVIEW_PATH, "w", encoding="utf-8").write(body)
        print("DRY RUN:", subject, "| events", len(events))
        print("PREVIEW:", PREVIEW_PATH)
        return
    send_mail(subject, body, text)


if __name__ == "__main__":
    main()
