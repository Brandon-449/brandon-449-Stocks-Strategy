#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
股票策略工作台 · 收盘简报与 QQ 邮箱推送
读取 股票策略工作台.html 的内置快照与观察名单，生成结构化收盘简报并通过 SMTP SSL 发送。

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
    """从触发价文案解析首批 / 加码价，例如 '<=207 分批 · <=186 加码'。"""
    nums = [float(x) for x in re.findall(r"[≤<]+\s*(\d+(?:\.\d+)?)", text or "")]
    if not nums:
        ranges = re.findall(r"(\d+(?:\.\d+)?)\s*[～~至-]\s*(\d+(?:\.\d+)?)", text or "")
        if ranges:
            nums = [float(ranges[0][1])]
    return (nums[0] if len(nums) > 0 else None,
            nums[1] if len(nums) > 1 else None)


def is_trading_day():
    """以上证指数最新成交时间戳判断是否交易日；失败时返回 True 避免误跳过。"""
    try:
        j = stock_fetch.http_json(
            "https://push2.eastmoney.com/api/qt/stock/get?secid=1.000001&fields=f86,f43,f58", timeout=12)
        ts = (j.get("data") or {}).get("f86")
        if not ts:
            return True, "指数无时间戳，按交易日处理"
        ts = float(ts)
        if ts > 1e11:
            ts /= 1000.0
        dt = datetime.fromtimestamp(ts, CN_TZ)
        today = datetime.now(CN_TZ).date()
        return dt.date() == today, "上证指数最新成交 " + dt.strftime("%Y-%m-%d %H:%M")
    except Exception as exc:
        return True, "交易日检测异常(%s)，按交易日处理" % type(exc).__name__


def color_num(v, suffix="%", digits=2):
    if v is None:
        return '<span style="color:#888">—</span>'
    cls = "#c00000" if v > 0 else ("#008000" if v < 0 else "#555555")
    sign = "+" if v > 0 else ""
    return '<span style="color:%s">%s%s%s</span>' % (cls, sign, format(v, ".%df" % digits), suffix)


def build_report(html, snap, seed, note):
    stocks = snap.get("stocks") or {}
    good_price = [s for s in seed.get("stocks", []) if s.get("group") == "good_price"]
    good_wait = [s for s in seed.get("stocks", []) if s.get("group") == "good_wait"]
    updated = snap.get("updated") or "—"
    today = datetime.now(CN_TZ).strftime("%Y-%m-%d")
    want = [str(s.get("code")) for s in seed.get("stocks", [])]
    fresh = sum(1 for c in want if str((stocks.get(c) or {}).get("fetchedAt", "")).startswith(today))
    fresh_txt = "今日已更新 %d/%d" % (fresh, len(want))

    triggered = []
    near = []
    rows_price = []
    for s in good_price:
        c = str(s.get("code"))
        d = stocks.get(c)
        p = price_of(d) if d else None
        chg = chg_of(d) if d else None
        t1, t2 = parse_triggers(s.get("trigger"))
        dist = (p / t1 - 1) * 100 if (p and t1) else None
        status = "已触发" if (dist is not None and dist <= 0) else "观察"
        if status == "已触发":
            triggered.append("%s %s" % (c, s.get("name")))
        elif dist is not None and dist <= 5:
            near.append("%s %s" % (c, s.get("name")))
        dist_txt = ("<strong>已触发 %.1f%%</strong>" % dist) if (dist is not None and dist <= 0) else (
            "还需跌 %.1f%%" % dist if dist is not None else "—")
        rows_price.append(
            "<tr><td>%s</td><td>%s</td><td class='n'>%s</td><td class='n'>%s</td>"
            "<td class='n'>%s</td><td class='n'>%s</td><td>%s</td><td class='note'>%s</td></tr>" % (
                esc(c), esc(s.get("name")),
                ("%.2f" % p) if p else "—", color_num(chg),
                ("%.2f" % t1) if t1 else esc(s.get("trigger", "—")),
                ("%.2f" % t2) if t2 else "—", dist_txt, esc(s.get("note", ""))))

    rows_wait = []
    for s in good_wait:
        c = str(s.get("code"))
        d = stocks.get(c)
        p = price_of(d) if d else None
        chg = chg_of(d) if d else None
        t1, _ = parse_triggers(s.get("trigger"))
        dist = (p / t1 - 1) * 100 if (p and t1) else None
        cond = esc(s.get("trigger", "—"))
        if dist is not None:
            cond += "（距上限 +%.1f%%）" % dist
        rows_wait.append(
            "<tr><td>%s</td><td>%s</td><td class='n'>%s</td><td class='n'>%s</td>"
            "<td>%s</td><td class='note'>%s</td></tr>" % (
                esc(c), esc(s.get("name")),
                ("%.2f" % p) if p else "—", color_num(chg),
                cond, esc(s.get("note", ""))))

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
                "<p>现价 <strong>%.2f</strong>｜成本 %.3f｜%d 股｜市值 %.0f 元｜浮亏/盈 %s｜硬止损 %.2f</p>"
                "<p style='color:#666;font-size:12px'>触发价与风控位仅为纪律参考，触发不等于无条件买入或卖出。</p>" % (
                    esc(hc), p or 0, cost, shares, mv or 0, color_num(pl), stop))
        except Exception:
            pass

    subject = "【观察名单收盘】%s｜好价格已触发 %d 只" % (today, len(triggered))
    summary = ("数据截至 %s｜%s｜%s｜好价格触发 <strong>%d</strong> 只%s｜距触发 5%% 内 %d 只" % (
        esc(updated), esc(note), fresh_txt, len(triggered),
        ("：" + esc("、".join(triggered))) if triggered else "", len(near)))
    css = ("body{font-family:-apple-system,'Segoe UI','Microsoft YaHei',sans-serif;font-size:13px;color:#222;line-height:1.6}"
           "h2{font-size:15px;font-weight:500;margin:18px 0 8px}"
           "h3{font-size:14px;font-weight:500;margin:18px 0 8px}"
           "table{border-collapse:collapse;width:100%;font-size:12px}"
           "th,td{border:1px solid #ddd;padding:5px 7px;text-align:left;vertical-align:top}"
           "th{background:#f5f6f8;font-weight:500}"
           "td.n{text-align:right;white-space:nowrap}"
           "td.note{color:#666;font-size:11px;max-width:280px}"
           ".box{padding:10px 12px;background:#f7f8fa;border:1px solid #e5e7eb;border-radius:6px}"
           ".foot{color:#888;font-size:11px;margin-top:16px;border-top:1px solid #eee;padding-top:8px}")
    body = (
        "<html><head><meta charset='utf-8'><style>%s</style></head><body>"
        "<h2>好公司 · 好价格与等回调清单</h2><div class='box'>%s</div>"
        "<h3>一、好公司 · 好价格（%d 只）</h3>"
        "<table><thead><tr><th>代码</th><th>名称</th><th>现价</th><th>涨跌</th><th>首批触发</th>"
        "<th>加码触发</th><th>距离</th><th>逻辑与硬伤</th></tr></thead><tbody>%s</tbody></table>"
        "<h3>二、好公司 · 等回调（%d 只）</h3>"
        "<table><thead><tr><th>代码</th><th>名称</th><th>现价</th><th>涨跌</th><th>等待条件</th>"
        "<th>距离</th><th>逻辑与硬伤</th></tr></thead><tbody>%s</tbody></table>"
        "%s"
        "<p class='foot'>说明：PE/PB 分位与三策略评分按收盘定格，价格已按本日收盘快照更新；"
        "触发价仅为观察纪律，买入前请核对财报、分红可持续性与行业趋势。<br>"
        "免责声明：以上基于公开数据与量化筛选，仅供参考，不构成投资建议。市场有风险，投资需谨慎。</p>"
        "</body></html>" % (css, summary, len(good_price), "".join(rows_price),
                            len(good_wait), "".join(rows_wait), hold_html))
    text = "观察名单收盘 %s｜%s｜触发 %d 只：%s" % (today, note, len(triggered), "、".join(triggered))
    return subject, body, text, len(triggered)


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

    subject, body, text, n = build_report(html, snap, seed, note)
    if os.environ.get("GITHUB_OUTPUT"):
        with io.open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write("triggered=%d\n" % n)
    if dry:
        out = HTML_PATH.replace(".html", "_邮件预览.html")
        io.open(out, "w", encoding="utf-8").write(body)
        print("DRY RUN:", subject)
        print("PREVIEW:", out)
        return
    send_mail(subject, body, text)


if __name__ == "__main__":
    main()
