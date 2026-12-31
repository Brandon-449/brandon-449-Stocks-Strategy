#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把研究增强包与决策日志内联进单文件工作台 HTML（幂等，可安全重复运行）。

用法：
  python sync_inline.py            # 内联 research/watch_research.json、decision_log.json 与 market_state.json
  python sync_inline.py --check    # 只校验三个块存在且 JSON 合法
"""
import io
import json
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
HTML = os.path.join(BASE, "股票策略工作台.html")
RESEARCH = os.path.join(BASE, "research", "watch_research.json")
DECISION = os.path.join(BASE, "decision_log.json")
MARKET = os.path.join(BASE, "market_state.json")

BLOCKS = [
    ("RESEARCH", "window.__RESEARCH__", RESEARCH),
    ("DECISION_LOG", "window.__DECISION_LOG__", DECISION),
    ("MARKET", "window.__MARKET__", MARKET),
]
DEFAULTS = {"RESEARCH": {"updated": "", "stocks": {}},
            "DECISION_LOG": {"updated": "", "events": []},
            "MARKET": {"asOf": "", "indicators": [], "dimensions": []}}


def _safe_json(obj):
    """防止内容中出现 </script> 提前闭合脚本标签。"""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")


def _make_block(tag, var, obj):
    return ("/*__%s_START__*/\n%s = %s;\n/*__%s_END__*/" % (
        tag, var, _safe_json(obj), tag))


def _load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        return json.load(io.open(path, encoding="utf-8"))
    except Exception as exc:
        print("WARN %s: %s" % (os.path.basename(path), exc))
        return default


def main():
    html = io.open(HTML, encoding="utf-8").read()
    check_only = "--check" in sys.argv[1:]
    for tag, var, path in BLOCKS:
        s = "/*__%s_START__*/" % tag
        e = "/*__%s_END__*/" % tag
        if check_only:
            if s not in html or e not in html:
                print("MISSING %s block" % tag)
                return 1
            body = html.split(s, 1)[1].split(e, 1)[0]
            txt = body.split("=", 1)[1].strip().rstrip(";")
            try:
                obj = json.loads(txt.replace("<\\/", "</"))
                print("OK %s (%d chars)" % (tag, len(txt)))
            except Exception as exc:
                print("BAD %s JSON: %s" % (tag, exc))
                return 1
            continue
        obj = _load_json(path, DEFAULTS.get(tag, {}))
        block = _make_block(tag, var, obj)
        if s in html and e in html:
            a = html.index(s)
            b = html.index(e) + len(e)
            html = html[:a] + block + html[b:]
        else:
            anchor = "/*__WATCH_SEED_END__*/"
            if anchor not in html:
                raise RuntimeError("找不到 __WATCH_SEED_END__ 锚点")
            html = html.replace(anchor, anchor + "\n" + block, 1)
        print("INLINE %s <- %s" % (tag, os.path.relpath(path, BASE)))
    if not check_only:
        io.open(HTML, "w", encoding="utf-8").write(html)
        print("HTML bytes", os.path.getsize(HTML))
    return 0


if __name__ == "__main__":
    sys.exit(main())
