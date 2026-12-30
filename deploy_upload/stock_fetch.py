#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
股票策略工作台 · 数据快照抓取器
用途：WorkBuddy 预览面板无法直连外网行情接口时，由本脚本抓取真实公开数据，
      写入 股票策略工作台.html 的内置快照区（window.__STOCK_SNAPSHOT__），
      页面打开即可评价已有快照的股票；用系统浏览器打开时仍可实时直连。

用法：
  python stock_fetch.py 600519 000858 600036
  python stock_fetch.py --list                 # 查看当前快照包含哪些股票
"""
import io
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HTML_PATH = os.path.join(BASE_DIR, "股票策略工作台.html")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 绕过失效的环境代理，直连

START = "/*__SNAPSHOT_START__*/"
END = "/*__SNAPSHOT_END__*/"
SEED_START = "/*__WATCH_SEED_START__*/"
SEED_END = "/*__WATCH_SEED_END__*/"


def http_json(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*", "Referer": "https://quote.eastmoney.com/"})
    with OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    return json.loads(raw)


def secid(code):
    return ("1." if code[0] in ("6", "9") else "0.") + code


def rd(v, d=2):
    try:
        return round(float(v), d)
    except Exception:
        return None


def dc(report, code, page_size, sort_col, page=1):
    url = ("https://datacenter-web.eastmoney.com/api/data/v1/get?reportName=" + report
           + "&columns=ALL&filter=" + urllib.parse.quote('(SECURITY_CODE="%s")' % code)
           + "&pageSize=%d&pageNumber=%d&sortColumns=%s&sortTypes=-1&source=WEB&client=WEB" % (page_size, page, sort_col))
    j = http_json(url)
    if not j.get("success") or not j.get("result") or not j["result"].get("data"):
        return []
    return j["result"]["data"]


def tx_snapshot(code):
    """腾讯行情兜底：东财 push2 偶发断开时使用，输出与东财快照兼容的字段。"""
    prefix = "sh" if code[0] in ("6", "9") else "sz"
    req = urllib.request.Request("https://qt.gtimg.cn/q=%s%s" % (prefix, code),
                                 headers={"User-Agent": UA, "Accept": "*/*"})
    with OPENER.open(req, timeout=10) as resp:
        txt = resp.read().decode("gbk", "replace")
    parts = txt.split('"')[1].split("~")

    def fl(i):
        try:
            return float(parts[i])
        except Exception:
            return None

    def name(i):
        return parts[i] if i < len(parts) else ""

    def pct100(i):
        v = fl(i)
        return None if v is None else int(round(v * 100))

    return {
        "f43": pct100(3), "f57": code, "f58": name(1), "f60": pct100(4),
        "f116": (fl(45) or 0) * 1e8, "f117": (fl(44) or 0) * 1e8, "f127": "",
        "f162": pct100(52), "f167": pct100(46), "f168": pct100(38),
        "f169": pct100(31), "f170": pct100(32), "f171": pct100(43),
        "f48": (fl(37) or 0) * 1e4, "f47": fl(36) or 0,
    }


def fetch_snapshot(code, sid):
    last = None
    for _ in range(2):
        try:
            j = http_json("https://push2.eastmoney.com/api/qt/stock/get?secid=%s&fields=f43,f44,f45,f46,f47,f48,f57,f58,f60,f84,f116,f117,f127,f162,f167,f168,f169,f170,f171,f173" % sid)
            d = j.get("data")
            if d and d.get("f57"):
                return d
            last = RuntimeError("东财快照无数据")
        except Exception as exc:
            last = exc
            time.sleep(1.2)
    try:
        return tx_snapshot(code)
    except Exception:
        raise last or RuntimeError("快照无数据")


def tx_kline(code):
    """腾讯前复权日K兜底，返回近320个交易日。"""
    prefix = "sh" if code[0] in ("6", "9") else "sz"
    j = http_json("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=%s%s,day,,,320,qfq" % (prefix, code), 12)
    node = ((j.get("data") or {}).get(prefix + code) or {})
    rows = node.get("qfqday") or node.get("day") or []
    out = []
    for a in rows:
        if len(a) < 6:
            continue
        out.append({"date": a[0], "open": float(a[1]), "close": float(a[2]), "high": float(a[3]),
                    "low": float(a[4]), "vol": float(a[5]), "amt": 0.0, "turn": 0.0})
    return out


def fetch_kline(code, sid):
    try:
        kl_raw = http_json("https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=%s&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57,f61&klt=101&fqt=1&end=20500101&lmt=300" % sid, 12)
        klines = []
        for line in (kl_raw.get("data") or {}).get("klines", []):
            a = line.split(",")
            klines.append({"date": a[0], "open": float(a[1]), "close": float(a[2]), "high": float(a[3]),
                           "low": float(a[4]), "vol": float(a[5]), "amt": float(a[6]), "turn": float(a[7])})
        if len(klines) >= 30:
            return klines
    except Exception:
        pass
    return tx_kline(code)


def fetch_one(code):
    code = re.sub(r"\D", "", code)[:6]
    if len(code) != 6:
        raise ValueError("代码格式错误: %s" % code)
    sid = secid(code)
    snap = fetch_snapshot(code, sid)
    if not snap.get("f43") and snap.get("f60"):
        # 盘前/集合竞价前实时价为 0：用昨收兜底，避免评分拿到 0 元价格
        snap["f43"] = snap["f60"]
        snap["f170"] = 0
    klines = [{"date": k["date"], "close": rd(k["close"], 2), "high": rd(k["high"], 2),
               "low": rd(k["low"], 2), "vol": rd(k["vol"], 0)} for k in fetch_kline(code, sid)]
    val = []
    for pg in (1, 2):
        rows = dc("RPT_VALUEANALYSIS_DET", code, 1000, "TRADE_DATE", pg)
        if not rows:
            break
        for r in rows:
            val.append({"TRADE_DATE": str(r.get("TRADE_DATE") or "")[:10],
                        "PE_TTM": rd(r.get("PE_TTM")), "PB_MRQ": rd(r.get("PB_MRQ")),
                        "PCF_OCF_TTM": rd(r.get("PCF_OCF_TTM")), "PEG_CAR": rd(r.get("PEG_CAR"))})
    val = val[:1100]
    fin = []
    for r in dc("RPT_LICO_FN_CPD", code, 40, "REPORTDATE", 1):
        fin.append({"REPORTDATE": str(r.get("REPORTDATE") or "")[:10], "QDATE": r.get("QDATE"),
                    "BASIC_EPS": rd(r.get("BASIC_EPS")), "PARENT_NETPROFIT": rd(r.get("PARENT_NETPROFIT")),
                    "WEIGHTAVG_ROE": rd(r.get("WEIGHTAVG_ROE")), "YSTZ": rd(r.get("YSTZ")), "SJLTZ": rd(r.get("SJLTZ")),
                    "BPS": rd(r.get("BPS")), "MGJYXJJE": rd(r.get("MGJYXJJE")), "XSMLL": rd(r.get("XSMLL")),
                    "BOARD_NAME": r.get("BOARD_NAME")})
    div = []
    for r in dc("RPT_SHAREBONUS_DET", code, 30, "REPORT_DATE", 1):
        div.append({"REPORT_DATE": str(r.get("REPORT_DATE") or "")[:10], "PRETAX_BONUS_RMB": rd(r.get("PRETAX_BONUS_RMB"), 4),
                    "ASSIGN_PROGRESS": r.get("ASSIGN_PROGRESS"),
                    "EX_DIVIDEND_DATE": (str(r.get("EX_DIVIDEND_DATE"))[:10] if r.get("EX_DIVIDEND_DATE") else None)})
    bal_rows = dc("RPT_DMSK_FN_BALANCE", code, 1, "REPORT_DATE", 1)
    bal = []
    if bal_rows:
        r = bal_rows[0]
        bal.append({"REPORT_DATE": str(r.get("REPORT_DATE") or "")[:10],
                    "DEBT_ASSET_RATIO": rd(r.get("DEBT_ASSET_RATIO")),
                    "MONETARYFUNDS": rd(r.get("MONETARYFUNDS"), 0), "SHORT_LOAN": rd(r.get("SHORT_LOAN"), 0)})
    industry = snap.get("f127") or (fin[0].get("BOARD_NAME") if fin and fin[0].get("BOARD_NAME") else "—")
    return {
        "code": code, "name": snap.get("f58") or code, "industry": industry,
        "snap": snap, "kline": klines, "val": val, "fin": fin, "div": div, "bal": bal,
        "source": "eastmoney" if snap.get("f127") else "tencent+datacenter",
        "fetchedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def read_snapshot(html):
    m = re.search(re.escape(START) + r"([\s\S]*?)" + re.escape(END), html)
    if not m:
        return {"updated": "", "stocks": {}}
    txt = m.group(1)
    m2 = re.search(r"window\.__STOCK_SNAPSHOT__\s*=\s*(\{[\s\S]*\});", txt)
    if not m2:
        return {"updated": "", "stocks": {}}
    try:
        return json.loads(m2.group(1))
    except Exception:
        return {"updated": "", "stocks": {}}


def write_snapshot(html, snap):
    body = "window.__STOCK_SNAPSHOT__ = " + json.dumps(snap, ensure_ascii=False, separators=(",", ":")) + ";"
    repl = START + "\n" + body + "\n" + END
    pattern = re.compile(re.escape(START) + r"[\s\S]*?" + re.escape(END))
    if pattern.search(html):
        return pattern.sub(lambda _m: repl, html, count=1)
    # 兜底：插到主脚本之前
    marker = "<script>\n(function(){"
    idx = html.find(marker)
    if idx < 0:
        raise RuntimeError("HTML 中未找到快照标记与主脚本位置")
    return html[:idx] + "<script>\n" + repl + "\n</script>\n" + html[idx:]


def read_watch_seed(html):
    """读取网页内置的观察名单（好公司·好价格 / 好公司·等回调）。"""
    m = re.search(re.escape(SEED_START) + r"([\s\S]*?)" + re.escape(SEED_END), html)
    if not m:
        return {}
    m2 = re.search(r"window\.__WATCH_SEED__\s*=\s*(\{[\s\S]*\});", m.group(1))
    if not m2:
        return {}
    try:
        return json.loads(m2.group(1))
    except Exception:
        return {}


def main():
    args = [a for a in sys.argv[1:] if a.strip()]
    html = io.open(HTML_PATH, encoding="utf-8").read()
    snap = read_snapshot(html)
    if "--list" in args:
        print("快照更新时间:", snap.get("updated") or "无")
        for c, d in snap.get("stocks", {}).items():
            print(" ", c, d.get("name"), d.get("fetchedAt"), "估值历史", len(d.get("val", [])), "条 / K线", len(d.get("kline", [])), "条")
        return
    if "--watch" in args or "--group" in args:
        seed = read_watch_seed(html)
        want_group = None
        if "--group" in args:
            gi = args.index("--group")
            if gi + 1 < len(args):
                want_group = args[gi + 1].strip()
        picked = []
        for s in seed.get("stocks", []):
            if want_group and s.get("group") != want_group:
                continue
            c = str(s.get("code") or "")
            if len(c) == 6 and c not in picked:
                picked.append(c)
        if not picked:
            print("观察名单为空或分组无匹配：%s" % (want_group or "all"))
            return
        args = picked
        print("按观察名单抓取 %d 只（%s）" % (len(picked), want_group or "全部分组"))
    codes = []
    for a in args:
        c = re.sub(r"\D", "", a)[:6]
        if len(c) == 6 and c not in codes:
            codes.append(c)
    if not codes:
        print("用法: python stock_fetch.py 600519 000858 ... | --watch [--group good_price|good_wait] | --list")
        return
    data_dir = os.path.join(BASE_DIR, "stock_data")
    if not os.path.isdir(data_dir):
        os.makedirs(data_dir)
    for c in codes:
        t0 = time.time()
        try:
            d = fetch_one(c)
            snap["stocks"][c] = d
            io.open(os.path.join(data_dir, c + ".json"), "w", encoding="utf-8").write(
                json.dumps(d, ensure_ascii=False, separators=(",", ":")))
            print("OK   %s %s  现价 %.2f  PE_TTM %s  PB %s  估值历史 %d  分红 %d  (%.1fs)" % (
                c, d["name"], (d["snap"].get("f43") or 0) / 100, d["val"][0].get("PE_TTM") if d["val"] else "—",
                d["val"][0].get("PB_MRQ") if d["val"] else "—", len(d["val"]), len(d["div"]), time.time() - t0))
        except Exception as exc:
            print("FAIL %s  %s: %s" % (c, type(exc).__name__, exc))
        if len(codes) > 1:
            time.sleep(0.8)
    snap["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    html2 = write_snapshot(html, snap)
    io.open(HTML_PATH, "w", encoding="utf-8").write(html2)
    print("快照已写入 %s（共 %d 只，文件 %.0f KB）" % (os.path.basename(HTML_PATH), len(snap["stocks"]), len(html2.encode("utf-8")) / 1024))


if __name__ == "__main__":
    main()
