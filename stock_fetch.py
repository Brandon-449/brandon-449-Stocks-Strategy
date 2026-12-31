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
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HTML_PATH = os.path.join(BASE_DIR, "股票策略工作台.html")
RESEARCH_PATH = os.path.join(BASE_DIR, "research", "watch_research.json")
# 门槛口径（吸收龟龟框架）：II = max(3.5%, 10年期国债收益率 + 2%)，随研究包每周刷新
HURDLE_FLOOR = 3.5
HURDLE_SPREAD = 2.0
DEFAULT_RF10Y = 1.8
# 净现金保护等级 → 买入上限价折扣（保护越强，允许的估值折扣越少）
CASH_DISCOUNT = {"无保护": 0.70, "轻度": 0.75, "强": 0.80, "极强": 0.85}
# 排除闸门（吸收李大霄体系，P0.5-2）
LISTING_MIN_YEARS = 3.0    # 上市不满 3 年 = 次新股，硬性剔除
DIV_MIN_YEARS = 5          # 近 5 个完整年度须有现金分红；0 次 = 铁公鸡，硬性剔除
GOODWILL_WARN_PCT = 30.0   # 商誉/净资产 > 30% = 黄灯警示（计入「留意」）
# 前瞻下修分档（吸收黄阳「利润-市值背离」检验，P0.5-4）：一致预期当年净利同比
DISCOUNT_BASE = -10.0      # < -10% → ×0.8
DISCOUNT_DEEP = -30.0      # <= -30% → ×0.6
DISCOUNT_BASE_MULT = 0.8
DISCOUNT_DEEP_MULT = 0.6
TTM_DROP_HARD = -30.0      # 非金融 TTM 净利同比 <= -30%
PAYOUT_HARD = 70.0         # 且上一年度派息率 >= 70% → 降级 + 红灯（分红下修风险）
PAYOUT_HIGH = 90.0         # 派息率 > 90% 且 TTM 净利同比 < 0 → 黄灯警示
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


def _ttm_np(fin_map, qdate):
    """滚动四季归母净利：上年年报 + 本期累计 − 上年同期累计。缺任一项返回 None。"""
    if not qdate or len(qdate) < 6:
        return None
    y = int(qdate[:4])
    n = qdate[4:]
    cur = fin_map.get(qdate)
    prev_same = fin_map.get("%d%s" % (y - 1, n))
    fy = fin_map.get("%dQ4" % (y - 1))
    if not (cur and prev_same and fy):
        return None
    a, b, c = cur.get("PARENT_NETPROFIT"), prev_same.get("PARENT_NETPROFIT"), fy.get("PARENT_NETPROFIT")
    if a is None or b is None or c is None:
        return None
    return float(c) + (float(a) - float(b))


def ttm_profit_of(d):
    """最新报告期 TTM 归母净利（亿元）与同比（%）。同比基数为负或缺失时留空。"""
    fin = {}
    for x in d.get("fin", []):
        q = x.get("QDATE")
        if q and re.match(r"^\d{4}Q[1-4]$", q):
            fin[q] = x
    qs = sorted(fin)
    if not qs:
        return {"ttmNp": None, "ttmNpPrev": None, "ttmNpYoy": None, "ttmDate": None}
    q = qs[-1]
    y = int(q[:4])
    n = q[4:]
    t1 = _ttm_np(fin, q)
    t0 = _ttm_np(fin, "%d%s" % (y - 1, n))
    yoy = round((t1 / t0 - 1) * 100, 1) if (t1 is not None and t0 and t0 > 0) else None
    return {"ttmNp": round(t1 / 1e8, 1) if t1 is not None else None,
            "ttmNpPrev": round(t0 / 1e8, 1) if t0 is not None else None,
            "ttmNpYoy": yoy, "ttmDate": q}


def attribution_of(d):
    """近一年收益归因（吸收黄阳：市值倍数 = 利润TTM倍数 × PE倍数）。
    PE 取东财 RPT_VALUEANALYSIS_DET 的 PE_TTM 日频序列，利润倍取财报 TTM。"""
    vmap = {}
    for v in d.get("val", []) or []:
        dt = str(v.get("TRADE_DATE") or "")[:10]
        pe = v.get("PE_TTM")
        if dt and pe and pe > 0:
            vmap[dt] = float(pe)
    out = {"peNow": None, "pe1yAgo": None, "peRatio": None, "profitRatio": None,
           "mcapRatio": None, "attrFrom": None, "attrTo": None, "attrType": None}
    if not vmap:
        return out
    dates = sorted(vmap)
    d1 = dates[-1]
    try:
        target0 = (datetime.strptime(d1, "%Y-%m-%d") - timedelta(days=365)).strftime("%Y-%m-%d")
    except Exception:
        return out
    d0 = None
    for dt in dates:
        if dt <= target0:
            d0 = dt
    if not d0:
        return out
    pe0, pe1 = vmap[d0], vmap[d1]
    out.update({"peNow": round(pe1, 2), "pe1yAgo": round(pe0, 2),
                "peRatio": round(pe1 / pe0, 2), "attrFrom": d0, "attrTo": d1})
    yoy = ttm_profit_of(d).get("ttmNpYoy")
    if yoy is None or pe0 <= 0:
        return out
    per = pe1 / pe0
    pr = round(1 + yoy / 100.0, 2)
    if pr > 1.0 and 0.95 <= per <= 1.05:
        typ = "利润驱动"
    elif pr > 1.0 and per > 1.05:
        typ = "戴维斯双击"
    elif pr > 1.0:
        typ = "杀估值不杀业绩"
    elif per > 1.0:
        typ = "估值扩张撑市值"
    else:
        typ = "双杀"
    out.update({"profitRatio": pr, "mcapRatio": round(pr * per, 2), "attrType": typ})
    return out


def calc_metrics(d, cashflow=None):
    """口径三修：3 年平均股息率、FCF 覆盖分红倍数、年化波动率（低波标注）。
    兼容旧快照：cashflow 缺失时按需补抓，仅 1 次请求。"""
    snap = d.get("snap") or {}
    price = (snap.get("f43") or snap.get("f60") or 0) / 100.0
    mktcap = snap.get("f116") or 0
    shares = mktcap / price if price > 0 else 0

    # 1) 3 年平均股息率：按分红所属年度汇总已实施派息，取今年之前最近 3 个完整年度
    yrs = {}
    for x in d.get("div", []):
        if x.get("ASSIGN_PROGRESS") == "实施分配" and x.get("PRETAX_BONUS_RMB") is not None and x.get("REPORT_DATE"):
            y = str(x["REPORT_DATE"])[:4]
            yrs[y] = yrs.get(y, 0) + float(x["PRETAX_BONUS_RMB"]) / 10.0
    cur_year = datetime.now().year
    prev3 = sorted([k for k in yrs if int(k) < cur_year], reverse=True)[:3]
    dps3 = sum(yrs[k] for k in prev3) / len(prev3) if prev3 else None
    dy3 = dps3 / price * 100 if (dps3 is not None and price > 0) else None

    # 近 12 个月已除权派息（原单点口径，保留对照）
    cutoff = (datetime.now() - timedelta(days=365)).strftime("%Y-%m-%d")
    dps12 = sum(float(x["PRETAX_BONUS_RMB"]) / 10.0 for x in d.get("div", [])
                if x.get("ASSIGN_PROGRESS") == "实施分配" and x.get("PRETAX_BONUS_RMB") is not None
                and x.get("EX_DIVIDEND_DATE") and str(x["EX_DIVIDEND_DATE"])[:10] >= cutoff)
    dy12 = dps12 / price * 100 if price > 0 else None

    # 2) FCF 覆盖倍数：近 2 个年报 (OCF - capex) / 总股本，除以 3 年平均每股派息
    if cashflow is None:
        cashflow = d.get("cashflow")
    if cashflow is None:
        try:
            cashflow = dc("RPT_DMSK_FN_CASHFLOW", d.get("code", ""), 16, "REPORT_DATE", 1)
        except Exception:
            cashflow = []
    annual = {}
    for r in cashflow or []:
        dt = str(r.get("REPORT_DATE") or "")[:10]
        if dt.endswith("-12-31"):
            annual[dt[:4]] = r
    fcf_list = []
    for y in sorted(annual, reverse=True)[:2]:
        r = annual[y]
        ocf = float(r.get("NETCASH_OPERATE") or 0)
        capex = max(0.0, float(r.get("CONSTRUCT_LONG_ASSET") or 0))
        if shares > 0:
            fcf_list.append((ocf - capex) / shares)
    fcf_ps = sum(fcf_list) / len(fcf_list) if fcf_list else None
    fcf_cover = fcf_ps / dps3 if (fcf_ps is not None and dps3) else None

    # 3) 年化波动率：近 250 个交易日日收益标准差 × sqrt(250)
    closes = [k.get("close") for k in d.get("kline", []) if k.get("close")][-250:]
    vol = None
    if len(closes) > 30:
        rets = [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes)) if closes[i - 1] > 0]
        if len(rets) > 20:
            mu = sum(rets) / len(rets)
            var = sum((r - mu) ** 2 for r in rets) / (len(rets) - 1)
            vol = round(var ** 0.5 * (250 ** 0.5) * 100, 2)

    # 年报口径 ROE 与 OCF/净利（累计季报 ROE 不可直接比）
    fin_annual = [x for x in d.get("fin", []) if str(x.get("REPORTDATE") or "").endswith("-12-31")]
    roe_ann = fin_annual[0].get("WEIGHTAVG_ROE") if fin_annual else None
    ocf_np = None
    if fin_annual and annual:
        y = str(fin_annual[0]["REPORTDATE"])[:4]
        r = annual.get(y)
        np_ = fin_annual[0].get("PARENT_NETPROFIT")
        if r and np_ and float(np_) != 0:
            ocf_np = round(float(r.get("NETCASH_OPERATE") or 0) / float(np_), 2)

    vol_tag = None if vol is None else ("低波" if vol < 25 else ("中波" if vol < 35 else "高波"))

    # 3.5) 排除闸门字段（李大霄体系）：上市年限 / 近 5 个完整年度分红连续性 / 商誉占净资产
    prev5_years = [cur_year - i for i in range(1, DIV_MIN_YEARS + 1)]
    div5 = [y for y in prev5_years if yrs.get(str(y), 0) > 0]
    div_streak = 0
    for y in prev5_years:
        if yrs.get(str(y), 0) > 0:
            div_streak += 1
        else:
            break
    listing = str(d.get("listing") or "")[:10]
    listing_years = None
    if re.match(r"^\d{4}-\d{2}-\d{2}$", listing):
        try:
            listing_years = round((datetime.now() - datetime.strptime(listing, "%Y-%m-%d")).days / 365.25, 2)
        except Exception:
            listing_years = None
    gw = d.get("gw") or {}
    goodwill_ratio = None
    if gw.get("equity"):
        goodwill_ratio = round(float(gw.get("goodwill") or 0) / float(gw["equity"]) * 100, 2)

    # 3.6) TTM 净利同比 / 上一年度派息率 / 近一年收益归因（吸收黄阳体系，P0-2 / P0-3）
    ttm = ttm_profit_of(d)
    ttm_yoy = ttm.get("ttmNpYoy")
    payout = None
    eps_fy = None
    for x in d.get("fin", []):
        if x.get("QDATE") == "%dQ4" % (cur_year - 1):
            eps_fy = x.get("BASIC_EPS")
            break
    fy_div = yrs.get(str(cur_year - 1))
    if eps_fy and eps_fy > 0 and fy_div:
        payout = round(fy_div / eps_fy * 100, 1)
    attr = attribution_of(d)

    # 4) 净现金保护（狭义）：(货币资金+交易性金融资产−有息负债) / 总市值，取最新年报
    try:
        net_cash = net_cash_of(d)
    except Exception:
        net_cash = None
    net_cash_ratio = (round(net_cash / mktcap * 100, 1)
                      if (net_cash is not None and mktcap) else None)
    cash_level = None
    if net_cash_ratio is not None:
        cash_level = ("无保护" if net_cash_ratio < 20 else
                      "轻度" if net_cash_ratio < 40 else
                      "强" if net_cash_ratio < 60 else "极强")

    return {
        "price": rd(price), "dps3": rd(dps3, 3), "dy3": rd(dy3, 2),
        "dps12": rd(dps12, 3), "dy12": rd(dy12, 2),
        "fcfPs": rd(fcf_ps, 3), "fcfCover": rd(fcf_cover, 2),
        "vol": vol, "volTag": vol_tag, "roeAnn": rd(roe_ann, 2), "ocfNpAnn": ocf_np,
        "divYears": len(prev3), "fcfYears": len(fcf_list),
        "netCash": round(net_cash / 1e8, 1) if net_cash is not None else None,
        "netCashRatio": net_cash_ratio, "cashLevel": cash_level,
        "cashDiscount": CASH_DISCOUNT.get(cash_level),
        "bsDate": (d.get("bs") or {}).get("REPORT_DATE"),
        "listingDate": listing or None, "listingYears": listing_years,
        "divYears5": len(div5), "divStreak": div_streak,
        "goodwillRatio": goodwill_ratio, "gwDate": gw.get("date"),
        # P0-2 / P0-3：TTM 净利同比、派息率、近一年收益归因
        "ttmNp": ttm.get("ttmNp"), "ttmNpPrev": ttm.get("ttmNpPrev"),
        "ttmNpYoy": ttm_yoy, "ttmDate": ttm.get("ttmDate"), "payout": payout,
        "peNow": attr.get("peNow"), "pe1yAgo": attr.get("pe1yAgo"),
        "peRatio": attr.get("peRatio"), "profitRatio": attr.get("profitRatio"),
        "mcapRatio": attr.get("mcapRatio"), "attrFrom": attr.get("attrFrom"),
        "attrTo": attr.get("attrTo"), "attrType": attr.get("attrType"),
    }


def fetch_listing_date(code):
    """上市日期（东财 F10 公司概况 RPT_F10_BASIC_ORGINFO.LISTING_DATE），返回 YYYY-MM-DD 或 None。"""
    code = re.sub(r"\D", "", str(code))[:6]
    suffix = "SH" if code[0] in ("6", "9") else ("BJ" if code[0] in ("4", "8") else "SZ")
    url = ("https://datacenter-web.eastmoney.com/api/data/v1/get?reportName=RPT_F10_BASIC_ORGINFO"
           "&columns=SECURITY_CODE,SECURITY_NAME_ABBR,LISTING_DATE&filter="
           + urllib.parse.quote('(SECUCODE="%s.%s")' % (code, suffix))
           + "&pageSize=1&pageNumber=1&source=WEB&client=WEB")
    j = http_json(url, 12)
    rows = (j.get("result") or {}).get("data") or []
    if not rows or not rows[0].get("LISTING_DATE"):
        return None
    return str(rows[0]["LISTING_DATE"])[:10]


def fetch_rf10y(timeout=12):
    """中国 10 年期国债收益率（%）：东方财富数据中心 RPTA_WEB_TREASURYYIELD.EMM00166466。"""
    url = ("https://datacenter-web.eastmoney.com/api/data/v1/get?reportName=RPTA_WEB_TREASURYYIELD"
           "&columns=SOLAR_DATE,EMM00166466&pageNumber=1&pageSize=1"
           "&sortColumns=SOLAR_DATE&sortTypes=-1&source=WEB&client=WEB")
    j = http_json(url, timeout)
    rows = (j.get("result") or {}).get("data") or []
    if not rows or rows[0].get("EMM00166466") is None:
        return None
    return {"rf": round(float(rows[0]["EMM00166466"]), 2),
            "date": str(rows[0].get("SOLAR_DATE") or "")[:10]}


def hurdle_of(rf):
    rf = DEFAULT_RF10Y if rf is None else float(rf)
    return round(max(HURDLE_FLOOR, rf + HURDLE_SPREAD), 2)


_HURDLE_CACHE = {}


def load_macro(refresh=False, write_back=False):
    """门槛参数。研究包 research/watch_research.json 的 rf10y 为缓存真源；
    refresh=True 联网取最新 10 年期国债收益率，失败退回缓存/默认值。
    返回 {"rf":1.56,"rfDate":"2026-12-30","hurdle":3.56,"rule":...,"source":...}"""
    if not refresh and _HURDLE_CACHE:
        return dict(_HURDLE_CACHE)
    data = {}
    if os.path.exists(RESEARCH_PATH):
        try:
            data = json.load(io.open(RESEARCH_PATH, encoding="utf-8"))
        except Exception:
            data = {}
    rf = data.get("rf10y")
    rfd = str(data.get("rf10yDate") or "")
    src = "research"
    if refresh:
        try:
            got = fetch_rf10y()
            if got:
                rf, rfd, src = got["rf"], got["date"], "eastmoney"
        except Exception:
            src = "research-cache"
    if rf is None:
        rf, src = DEFAULT_RF10Y, "default"
    out = {"rf": round(float(rf), 2), "rfDate": rfd, "hurdle": hurdle_of(rf),
           "rule": "II = max(3.5%, 10年期国债收益率+2%)", "source": src}
    if write_back and data and (data.get("rf10y") != out["rf"]
                                or data.get("hurdle") != out["hurdle"]):
        data["rf10y"] = out["rf"]
        data["rf10yDate"] = out["rfDate"]
        data["hurdle"] = out["hurdle"]
        data["hurdleRule"] = out["rule"]
        io.open(RESEARCH_PATH, "w", encoding="utf-8").write(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    _HURDLE_CACHE.clear()
    _HURDLE_CACHE.update(out)
    return out


def net_cash_of(d):
    """狭义净现金（最新年报）：货币资金 + 交易性金融资产 − 有息负债。
    有息负债 = 短期借款 + 一年内到期非流动负债 + 长期借款 + 应付债券；金融股不适用。
    不含受限资金，属偏保守下限口径。返回元；不适用/无数据返回 None。"""
    bs = d.get("bs") or {}
    if not bs or is_financial(d.get("industry")):
        return None

    def g(k):
        return float(bs.get(k) or 0)

    cash_like = g("MONETARYFUNDS") + g("TRADE_FINASSET_NOTFVTPL") + g("FVTPL_FINASSET")
    debt = g("SHORT_LOAN") + g("NONCURRENT_LIAB_1YEAR") + g("LONG_LOAN") + g("BOND_PAYABLE")
    return cash_like - debt


def is_financial(industry):
    return any(k in (industry or "") for k in ("银行", "保险", "证券", "多元金融"))


def discount_of(stock_research=None):
    """前瞻下修分档（P0.5-4）：一致预期当年净利同比 < -10% → ×0.8；<= -30% → ×0.6。
    研究包无 npYoy26 时退回 discount 字段（兼容旧数据）。"""
    r = stock_research or {}
    y = r.get("npYoy26")
    if isinstance(y, (int, float)):
        if y <= DISCOUNT_DEEP:
            return DISCOUNT_DEEP_MULT
        if y < DISCOUNT_BASE:
            return DISCOUNT_BASE_MULT
        return 1.0
    try:
        return float(r.get("discount") or 1.0)
    except Exception:
        return 1.0


def valuation_of(m, stock_research=None, macro=None):
    """安全边际与买入上限价（吸收龟龟框架 + 黄阳 TTM 检验）：
    margin = 折后 3 年均息 − 门槛 II；上限价 = 折后每股派息 ÷ II × 净现金保护折扣。
    折后 = 3年均息 × 前瞻下修分档（≤-10% ×0.8，≤-30% ×0.6）；金融股无净现金保护折扣。"""
    macro = macro or load_macro()
    m = m or {}
    hurdle = macro.get("hurdle") or 4.0
    disc = discount_of(stock_research)
    dy3 = m.get("dy3")
    dy3_eff = round(dy3 * disc, 2) if (dy3 is not None and disc != 1.0) else dy3
    margin = round(dy3_eff - hurdle, 2) if dy3_eff is not None else None
    dps3 = m.get("dps3")
    cash_disc = m.get("cashDiscount") or 1.0
    target = round(dps3 * disc / (hurdle / 100.0) * cash_disc, 2) if (dps3 is not None and hurdle) else None
    return {"hurdle": hurdle, "discount": disc, "dy3": dy3, "dy3Eff": dy3_eff,
            "margin": margin, "target": target, "cashDiscount": cash_disc,
            "netCash": m.get("netCash"), "netCashRatio": m.get("netCashRatio"),
            "cashLevel": m.get("cashLevel")}


def exclusion_of(m):
    """排除闸门（吸收李大霄体系，P0.5-2）。
    hard（硬性剔除，质量直接降级）：次新股（上市不满 3 年）、铁公鸡（近 5 个完整年度 0 次现金分红）。
    warn（黄灯，在质量闸门里合并计 1 项，最多致「留意」）：商誉/净资产 > 30%、近 5 年分红不连续。
    数据缺失时跳过，不臆断。返回 {"hard": [...], "warn": [...]}。"""
    m = m or {}
    hard, warn = [], []
    ly = m.get("listingYears")
    if ly is not None and ly < LISTING_MIN_YEARS:
        hard.append("次新股（上市 %s，%.1f 年<3 年）" % (m.get("listingDate") or "—", ly))
    d5 = m.get("divYears5")
    if d5 is not None:
        if d5 == 0:
            hard.append("铁公鸡（近 %d 个完整年度 0 次现金分红）" % DIV_MIN_YEARS)
        elif d5 < DIV_MIN_YEARS:
            warn.append("近 %d 年分红 %d 年不连续" % (DIV_MIN_YEARS, d5))
    gr = m.get("goodwillRatio")
    if gr is not None and gr > GOODWILL_WARN_PCT:
        warn.append("商誉/净资产 %.1f%%>%.0f%%" % (gr, GOODWILL_WARN_PCT))
    return {"hard": hard, "warn": warn}


def quality_of(m, industry="", hurdle=None):
    """质量闸门：4 项各计 1 分，0=正常 / 1=留意 / >=2=降级退出；金融类豁免 FCF 与 OCF/净利。
    3 年均息门槛为浮动 II = max(3.5%, 10年期国债+2%)，缺省读研究包/默认值。
    排除闸门：硬性项（次新/铁公鸡）直接判「降级」；黄灯项合并计 1 项（最多致「留意」）。
    TTM 校验（P0.5-4，非金融）：TTM 净利同比 <= -30% 且 上年度派息率 >= 70% → 直接「降级」。"""
    m = m or {}
    if hurdle is None:
        hurdle = load_macro().get("hurdle") or 4.0
    reasons = []
    if m.get("dy3") is None or m["dy3"] < hurdle:
        reasons.append("3年均息%.1f%%<%.2f%%" % (m.get("dy3") or 0, hurdle))
    if m.get("roeAnn") is None or m["roeAnn"] < 10:
        reasons.append("年报ROE%s<10%%" % ("—" if m.get("roeAnn") is None else "%.1f" % m["roeAnn"]))
    if not is_financial(industry):
        if m.get("fcfCover") is None or m["fcfCover"] < 1.2:
            reasons.append("FCF覆盖%s<1.2x" % ("—" if m.get("fcfCover") is None else "%.1f" % m["fcfCover"]))
        if m.get("ocfNpAnn") is None or m["ocfNpAnn"] < 0.8:
            reasons.append("OCF/净利%s<0.8" % ("—" if m.get("ocfNpAnn") is None else "%.2f" % m["ocfNpAnn"]))
    ex = exclusion_of(m)
    if ex["hard"]:
        return "降级", ex["hard"] + reasons
    # P0.5-4：分配能力否决（黄阳 TTM 背离）——利润腰斩 + 高派息 = 分红下修风险，直接降级
    if not is_financial(industry):
        yoy, po = m.get("ttmNpYoy"), m.get("payout")
        if yoy is not None and yoy <= TTM_DROP_HARD and po is not None and po >= PAYOUT_HARD:
            reasons.append("TTM净利同比%.1f%%≤−%.0f%% 且 上年度派息率%.0f%%≥%.0f%%（分红下修风险）" % (
                yoy, -TTM_DROP_HARD, po, PAYOUT_HARD))
            return "降级", reasons
    q = "正常" if not reasons else ("留意" if len(reasons) == 1 else "降级")
    warn = list(ex["warn"])
    yoy, po = m.get("ttmNpYoy"), m.get("payout")
    if po is not None and po > PAYOUT_HIGH and yoy is not None and yoy < 0:
        warn.append("高派息（%.0f%%>%.0f%%）且 TTM 净利 %+.1f%%" % (po, PAYOUT_HIGH, yoy))
    if warn:
        # 黄灯警示只把「正常」压到「留意」，不把已有 1 项不过的「留意」再推成「降级」
        reasons.append("排除闸门警示：" + "；".join(warn))
        if q == "正常":
            q = "留意"
    return q, reasons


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
    cf_raw = dc("RPT_DMSK_FN_CASHFLOW", code, 16, "REPORT_DATE", 1)
    cashflow = [{"REPORT_DATE": str(r.get("REPORT_DATE") or "")[:10],
                 "NETCASH_OPERATE": rd(r.get("NETCASH_OPERATE"), 0),
                 "CONSTRUCT_LONG_ASSET": rd(r.get("CONSTRUCT_LONG_ASSET"), 0)} for r in cf_raw]
    # 净现金保护用「最新年报」资产负债表：货币资金/交易性金融资产/有息负债
    # 商誉/净资产用「最新报告期」同一张表（季报亦可）
    bs = {}
    gw = {}
    try:
        for i, r in enumerate(dc("RPT_F10_FINANCE_GBALANCE", code, 8, "REPORT_DATE", 1)):
            dt = str(r.get("REPORT_DATE") or "")[:10]
            if i == 0:
                gw = {"date": dt, "goodwill": rd(r.get("GOODWILL"), 0) or 0,
                      "equity": rd(r.get("TOTAL_PARENT_EQUITY"), 0) or 0}
            if not dt.endswith("-12-31"):
                continue
            bs = {"REPORT_DATE": dt}
            for k in ("MONETARYFUNDS", "TRADE_FINASSET_NOTFVTPL", "FVTPL_FINASSET",
                      "SHORT_LOAN", "NONCURRENT_LIAB_1YEAR", "LONG_LOAN", "BOND_PAYABLE"):
                bs[k] = rd(r.get(k), 0) or 0
            break
    except Exception:
        bs = {}
    try:
        listing = fetch_listing_date(code) or ""
    except Exception:
        listing = ""
    industry = snap.get("f127") or (fin[0].get("BOARD_NAME") if fin and fin[0].get("BOARD_NAME") else "—")
    d = {
        "code": code, "name": snap.get("f58") or code, "industry": industry,
        "snap": snap, "kline": klines, "val": val, "fin": fin, "div": div, "bal": bal,
        "bs": bs, "gw": gw, "listing": listing, "cashflow": cashflow,
        "source": "eastmoney" if snap.get("f127") else "tencent+datacenter",
        "fetchedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    d["metrics"] = calc_metrics(d, cashflow)
    return d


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
