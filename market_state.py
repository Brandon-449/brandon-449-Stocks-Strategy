#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""市场位置层（P0.5-1，吸收李大霄体系）：自上而下的市场温度。

只回答两件事：现在市场在什么位置、该用什么姿态和多少现金。
**不修改任何个股的触发价、质量闸门与安全边际**。

输入：screen/universe.json（全 A 快照，含总市值/PE/PB/近 12 个月股息率）+ 10 年期国债收益率。
输出：market_state.json（工作台通过 sync_inline.py 内联展示，邮件摘要引用一行）。

云端兼容：GitHub Actions 仓库没有 screen/universe.json。首次本地计算后，聚合统计量
（raw 字段）随 market_state.json 落盘；云端运行时若快照缺失，就用 raw + 当日 10 年期
国债重新判定，不需要重新拉全 A。

用法：
  python market_state.py            # 计算并写入 market_state.json（有快照则用快照，无则用 raw）
  python market_state.py --quiet    # 同上，只打印一行摘要
"""
import io
import json
import os
import re
import statistics as st
import sys
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import stock_fetch as sf

UNIVERSE_PATH = os.path.join(BASE, "screen", "universe.json")
OUT_PATH = os.path.join(BASE, "market_state.json")

# ---- 口径参数（全部可追溯，改动必须同步文档） ---------------------------------
GDP_NOMINAL = 140.0       # 万亿元，名义 GDP 近似值；巴菲特指数只做数量级参考
TOP_N = 300               # 蓝筹代理：按总市值取前 300 只
CASH_FLOOR = 20           # 现金下限 %（用户 2026-12-31 确认：取 20%，不采用李大霄 30%）
# 估值维度（3 项子信号，满足 >=2 项算该维度确认）
VAL_BROKEN_PB = 10.0      # 全 A 破净占比 >= 10%
VAL_TOP_PE = 20.0         # Top300 PE(TTM) 中位数 <= 20
VAL_TOP_DY3 = 30.0        # Top300 中股息率 >=3% 的占比 >= 30%
# 股债差维度（满足任一项算确认；Top300 >= 2.5pct 记为"强"）
SPREAD_ALL = 1.0          # 全 A 加权股息率 − 10Y >= +1.0 pct
SPREAD_TOP = 1.5          # Top300 加权股息率 − 10Y >= +1.5 pct
SPREAD_STRONG = 2.5       # Top300 加权股息率 − 10Y >= +2.5 pct（历史高位近似）
# 顶部参考（阈值源自美股口径，仅作参考尺，不作硬触发）
BUFFETT_WARN = 120.0
BUFFETT_HIGH = 130.0


def _med(vals):
    vals = [v for v in vals if v is not None]
    return st.median(vals) if vals else None


def _wavg_dy(rows):
    tot = sum((r.get("mktcap") or 0) for r in rows if r.get("dy12") is not None)
    if not tot:
        return None
    return sum((r.get("dy12") or 0) * (r.get("mktcap") or 0)
               for r in rows if r.get("dy12") is not None) / tot


def _r(v, d=2):
    return None if v is None else round(float(v), d)


def _agg_pe(rows):
    """整体法合并 PE（吸收黄阳）：总市值 ÷ 总归母净利，亏损公司分子分母都计入。
    返回 (pe, 总市值万亿, 归母合计万亿, 亏损家数, 有效家数)。仅统计 PE 非空非 0 的样本。"""
    mc = pr = 0.0
    loss = valid = 0
    for r in rows:
        pe = r.get("pe")
        m = r.get("mktcap") or 0
        if not pe or pe == 0 or m <= 0:
            continue
        valid += 1
        mc += m
        pr += m / pe
        if pe < 0:
            loss += 1
    pe_agg = (mc / pr) if pr > 0 else None
    return (pe_agg, mc / 1e4, pr / 1e4, loss, valid)


def _snapshot_date():
    """快照行情时点：优先取 screen_build.py 里声明的 VAL_DATE（估值快照交易日），否则退回文件生成日。"""
    try:
        src = io.open(os.path.join(BASE, "screen_build.py"), encoding="utf-8").read()
        m = re.search(r'VAL_DATE\s*=\s*"(\d{4}-\d{2}-\d{2})"', src)
        if m:
            return m.group(1)
    except Exception:
        pass
    try:
        return datetime.fromtimestamp(os.path.getmtime(UNIVERSE_PATH)).strftime("%Y-%m-%d")
    except Exception:
        return ""


def stats_from_universe(universe=None):
    """把全 A 快照压成一份轻量聚合统计（可随 JSON 落盘，供云端复用）。"""
    if universe is None:
        universe = json.load(io.open(UNIVERSE_PATH, encoding="utf-8"))
    rows = [r for r in universe.values() if r.get("mktcap")]
    if not rows:
        raise RuntimeError("全 A 快照为空，先运行 screen_build.py")
    rows.sort(key=lambda r: -(r.get("mktcap") or 0))
    top = rows[:TOP_N]
    pe_agg_all, mc_all, pr_all, loss_all, valid_all = _agg_pe(rows)
    pe_agg_top, mc_top, pr_top, loss_top, valid_top = _agg_pe(top)
    return {
        "asOf": _snapshot_date(),
        "count": len(rows),
        "topN": TOP_N,
        "totalWy": round(sum(r["mktcap"] for r in rows) / 1e4, 2),   # 万亿元
        "dyAll": _r(_wavg_dy(rows)),
        "dyTop": _r(_wavg_dy(top)),
        "peAll": _r(_med([r.get("pe") for r in rows if (r.get("pe") or 0) > 0]), 1),
        "pbAll": _r(_med([r.get("pb") for r in rows if (r.get("pb") or 0) > 0])),
        "peTop": _r(_med([r.get("pe") for r in top if (r.get("pe") or 0) > 0]), 1),
        "pbTop": _r(_med([r.get("pb") for r in top if (r.get("pb") or 0) > 0])),
        "brokenPct": round(100.0 * sum(1 for r in rows if (r.get("pb") or 9) < 1) / len(rows), 1),
        "dy3Top": round(100.0 * sum(1 for r in top if (r.get("dy12") or 0) >= 3) / max(len(top), 1), 1),
        # 整体法合并 PE（含亏损）与归母合计（近似，由 市值÷PE 反推）
        "peAggAll": _r(pe_agg_all, 2),
        "peAggTop": _r(pe_agg_top, 2),
        "profitAllWy": _r(pr_all, 2),
        "profitTopWy": _r(pr_top, 2),
        "lossAll": loss_all,
        "lossTop": loss_top,
        "validAll": valid_all,
        "validTop": valid_top,
        "gdp": GDP_NOMINAL,
    }


def compute(stats, rf):
    """由聚合统计 + 10 年期国债，输出市场位置 dict（不落盘）。"""
    if rf is None:
        raise RuntimeError("缺少 10 年期国债收益率")
    topN = stats.get("topN") or TOP_N
    total_wy = float(stats["totalWy"])
    buffett = total_wy / GDP_NOMINAL * 100.0
    dy_all, dy_top = stats.get("dyAll"), stats.get("dyTop")
    spread_all = (dy_all - rf) if dy_all is not None else None
    spread_top = (dy_top - rf) if dy_top is not None else None
    pe_all, pb_all = stats.get("peAll"), stats.get("pbAll")
    pe_top, pb_top = stats.get("peTop"), stats.get("pbTop")
    pe_agg_all, pe_agg_top = stats.get("peAggAll"), stats.get("peAggTop")
    broken_pct = stats.get("brokenPct") or 0
    dy3_top = stats.get("dy3Top") or 0
    # PE 子项以整体法为准（黄阳口径：总市值÷总归母，亏损进分母），旧 raw 缺字段时退回中位数
    pe_for_signal = pe_agg_top if pe_agg_top is not None else pe_top

    # ---- 五维判底：能算的只有估值与股债差，其余三维必须标「无数据」----
    val_hits = [broken_pct >= VAL_BROKEN_PB, pe_for_signal is not None and pe_for_signal <= VAL_TOP_PE,
                dy3_top >= VAL_TOP_DY3]
    val_hit = sum(1 for x in val_hits if x)
    val_detail = "破净占比 %.1f%%%s ｜ Top%d 整体法PE %.2f%s（中位 %.1f 对照）｜ 股息≥3%%占比 %.1f%%%s" % (
        broken_pct, "≥10%" if val_hits[0] else "<10%",
        topN, pe_for_signal or 0, "≤20" if val_hits[1] else ">20", pe_top or 0,
        dy3_top, "≥30%" if val_hits[2] else "<30%")

    sp_hits = [spread_all is not None and spread_all >= SPREAD_ALL,
               spread_top is not None and spread_top >= SPREAD_TOP]
    sp_hit = sum(1 for x in sp_hits if x)
    sp_strong = spread_top is not None and spread_top >= SPREAD_STRONG
    sp_detail = "全A %+.2fpct%s ｜ Top%d %+.2fpct%s" % (
        spread_all or 0, "≥+1.0" if sp_hits[0] else "<+1.0", topN,
        spread_top or 0, "≥+1.5" if sp_hits[1] else "<+1.5")
    if sp_strong:
        sp_detail += "（Top%d 达 %.1fpct，接近历史高位档 %.1fpct）" % (topN, spread_top or 0, SPREAD_STRONG)

    dims = [
        {"key": "valuation", "name": "估值", "status": "确认" if val_hit >= 2 else "未确认",
         "hit": val_hit, "of": 3, "detail": val_detail},
        {"key": "spread", "name": "股债差", "status": "确认" if sp_hit >= 1 else "未确认",
         "hit": sp_hit, "of": 2, "detail": sp_detail},
        {"key": "wind", "name": "风向标与资金", "status": "无数据", "hit": None, "of": None,
         "detail": "汇金 / 社保 / 险资 / 北向 / 两融等无稳定数据源，按规则无数据不得默认满足"},
        {"key": "sentiment", "name": "情绪极值", "status": "无数据", "hit": None, "of": None,
         "detail": "成交额、换手、新股连续破发等未接入"},
        {"key": "supply", "name": "供给与政策", "status": "无数据", "hit": None, "of": None,
         "detail": "IPO 节奏、减持规模、政策口径未接入"},
    ]
    confirmed = sum(1 for d in dims if d["status"] == "确认")

    # ---- 顶部参考：巴菲特指数（阈值来自美股口径，仅作参考尺）----
    if buffett >= BUFFETT_HIGH:
        top_status = "警戒（≥%.0f%%，仅参考）" % BUFFETT_HIGH
    elif buffett >= BUFFETT_WARN:
        top_status = "提示（≥%.0f%%，仅参考）" % BUFFETT_WARN
    else:
        top_status = "未触发（<%.0f%%，仅参考）" % BUFFETT_WARN

    # ---- 结论与姿态 ----
    if buffett >= BUFFETT_HIGH:
        zone, zone_name = "top", "大顶区"
        verdict = "巴菲特指数 ≥%.0f%%（仅参考）" % BUFFETT_HIGH
        posture, posture_note = "淡泊：分批兑现", "暂停新增买入，按纪律分批兑现；现金不低于 %d%%" % CASH_FLOOR
    elif confirmed >= 4:
        zone, zone_name = "bottom", "大底区"
        verdict = "五维中 %d 维确认（≥4）" % confirmed
        posture, posture_note = "勇气：分批买入", "可按纪律分批买入，现金可降至下限 %d%%；单批不超过计划 1/3" % CASH_FLOOR
    elif confirmed == 3:
        zone, zone_name = "lower", "偏底部"
        verdict = "五维中 %d 维确认（疑似）" % confirmed
        posture, posture_note = "谨慎偏多：分批", "只在已触发的好价格上分批，现金不低于 %d%%；单批不超过计划 1/3" % CASH_FLOOR
    else:
        zone, zone_name = "mid", "中间区"
        verdict = "五维中仅 %d 维确认，不足以判定底部（非极端位置）" % confirmed
        posture, posture_note = ("坚持：少交易 + 分批",
                                 "只执行已触发的好价格纪律，不追高；现金不低于 %d%%；单只≤20%%、单行业≤40%%" % CASH_FLOOR)

    indicators = [
        {"name": "全A总市值", "value": "%.1f 万亿" % total_wy, "note": "%d 只加总（全A快照聚合）" % (stats.get("count") or 0)},
        {"name": "巴菲特指数", "value": "%.1f%%" % buffett, "note": "总市值 ÷ 名义GDP %.0f 万亿（仅参考）" % GDP_NOMINAL},
        {"name": "10年期国债", "value": "%.2f%%" % rf, "note": "东财 RPTA_WEB_TREASURYYIELD"},
        {"name": "股债差 · 全A加权", "value": "%+.2fpct" % (spread_all or 0), "note": "加权股息 %.2f%% − 10Y" % (dy_all or 0)},
        {"name": "股债差 · Top%d加权" % topN, "value": "%+.2fpct" % (spread_top or 0),
         "note": "Top%d 加权股息 %.2f%% − 10Y（蓝筹代理口径）" % (topN, dy_top or 0)},
        {"name": "整体法 PE 全A / Top%d" % topN,
         "value": ("%.2f / %.2f" % (pe_agg_all, pe_agg_top)) if (pe_agg_all is not None and pe_agg_top is not None) else "—",
         "note": "总市值÷总归母（亏损计入分母）；归母合计 %.2f / %.2f 万亿，亏损 %s / %s 家" % (
             stats.get("profitAllWy") or 0, stats.get("profitTopWy") or 0,
             stats.get("lossAll") if stats.get("lossAll") is not None else "—",
             stats.get("lossTop") if stats.get("lossTop") is not None else "—")},
        {"name": "PE中位 全A / Top%d" % topN, "value": "%.1f / %.1f" % (pe_all or 0, pe_top or 0), "note": "PE(TTM)；全A含小盘，中位数偏高，仅作对照"},
        {"name": "PB中位 全A / Top%d" % topN, "value": "%.2f / %.2f" % (pb_all or 0, pb_top or 0), "note": "PB(MRQ)"},
        {"name": "破净占比 · 全A", "value": "%.1f%%" % broken_pct, "note": "PB<1 的只数占比"},
        {"name": "股息≥3%%占比 · Top%d" % topN, "value": "%.1f%%" % dy3_top, "note": "近 12 个月已实施股息率"},
    ]

    return {
        "asOf": stats.get("asOf") or "",
        "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": "全A快照聚合（screen/universe.json）+ 10年期国债（东财）",
        "cashFloor": CASH_FLOOR,
        "confirmed": confirmed,
        "total": len(dims),
        "zone": zone,
        "zoneName": zone_name,
        "verdict": verdict,
        "posture": posture,
        "postureNote": posture_note,
        "dimensions": dims,
        "indicators": indicators,
        "top": {"buffett": _r(buffett, 1), "warn": BUFFETT_WARN, "high": BUFFETT_HIGH,
                "status": top_status,
                "note": ("阈值 %.0f / %.0f / 150%% 源自美股口径，A股仅作数量级参考；"
                         "成交额、新股破发等顶部信号未接入") % (BUFFETT_WARN, BUFFETT_HIGH)},
        "rules": ("五维判底：估值（破净≥%.0f%%、Top%d 整体法PE≤%.0f、股息≥3%%占比≥%.0f%%，满足≥2 项确认）；"
                  "股债差（全A≥+%.1fpct 或 Top%d≥+%.1fpct 确认）；其余三维无数据不计分。"
                  "≥4 维=大底区/勇气，=3 维=偏底部/分批，≤2 维=中间区/坚持；"
                  "巴菲特指数≥%.0f%% 只作顶部参考、不作硬触发。"
                  "整体法 PE＝总市值÷总归母（亏损公司分子分母都计入）；PE 中位数仅作对照。") % (
            VAL_BROKEN_PB, topN, VAL_TOP_PE, VAL_TOP_DY3, SPREAD_ALL, topN, SPREAD_TOP, BUFFETT_HIGH),
        "caveats": ("只给市场姿态与现金下限，不改任何个股触发价与质量闸门；"
                    "Top%d 为按总市值取的蓝筹代理，不是官方沪深300/上证50股息率；"
                    "本层为纪律参考，不构成择时建议。" % topN),
        "raw": stats,
    }


def build(save=True, rf=None):
    """有全 A 快照就用快照重算聚合；没有（如云端 Actions）就用上次落盘的 raw 重算判定。"""
    macro = sf.load_macro()
    rf = macro.get("rf") if rf is None else rf
    stats = None
    if os.path.exists(UNIVERSE_PATH):
        try:
            stats = stats_from_universe()
        except Exception:
            stats = None
    if stats is None:
        prev = {}
        if os.path.exists(OUT_PATH):
            try:
                prev = json.load(io.open(OUT_PATH, encoding="utf-8"))
            except Exception:
                prev = {}
        stats = prev.get("raw")
        if not stats:
            raise RuntimeError("缺少全A快照聚合统计（screen/universe.json 或 market_state.json 的 raw 字段）")
    state = compute(stats, rf)
    if save:
        io.open(OUT_PATH, "w", encoding="utf-8").write(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    return state


def summary_line(state):
    """邮件摘要用一行文案。"""
    return "市场位置：%s · %s（五维确认 %d/%d；全A股债差 %s；现金下限 %d%%）" % (
        state["zoneName"], state["posture"], state["confirmed"], state["total"],
        next((i["value"] for i in state["indicators"] if i["name"].startswith("股债差 · 全A")), "—"),
        state["cashFloor"])


def main():
    state = build(save=True)
    if "--quiet" in sys.argv[1:]:
        print(summary_line(state))
        return 0
    print("市场位置 %s ｜ %s ｜ %s（确认 %d/%d）" % (
        state["asOf"], state["zoneName"], state["verdict"], state["confirmed"], state["total"]))
    for d in state["dimensions"]:
        print("  [%s] %s：%s" % (d["status"], d["name"], d["detail"]))
    for it in state["indicators"]:
        print("  %-16s %-12s %s" % (it["name"], it["value"], it["note"]))
    print("  姿态：%s —— %s" % (state["posture"], state["postureNote"]))
    print("  顶部参考：%s" % state["top"]["status"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
