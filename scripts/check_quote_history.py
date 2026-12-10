#!/usr/bin/env python3
"""行情历史完整性核查:按交易日历逐日比对「已存 bar」与「应有 bar」。

Why this exists: `quanti doctor` 的 data_freshness 只看**最新一根 bar** 是不是
追到最近交易日 —— 一只股票只要最近有数据就算「新鲜」,哪怕它 2010-2025 的
历史整段是空的(后台同步器冷启动只回补 lookback 天数,CLI `sync --quotes` 又
是增量的,两者都不会补回被截断的历史)。本脚本做的是**覆盖度**核查:

  * 单只: 按 `stocks.list_date`(退市股取 delist_date)→ 最近交易日之间的
    交易日历,逐日列出缺失日、统计覆盖率、检出内部空洞(中间缺一段)、
    坏 OHLC / 非正价 / 非交易日 bar / 复权因子缺失。
  * 全市场: 一次 SQL 聚合出每只股票在窗口内的 bar 数与首末日期,覆盖率的分母
    按各股自己的存续区间(上市日/退市日与窗口取交集)算,按覆盖率排序输出最差
    的一批;「全库从未同步」与「窗口内无 bar」分开统计,用于快速定位「哪些代码
    还没同步好」。

数据存放位置: 行情/名册/日历都在 **market.db**(表 `daily_quotes` / `stocks` /
`trade_calendar`),账户与持仓在 **paper.db**(live 则是 live.db)。market.db
以 ATTACH 方式挂到账户库上,所以 SQL 里表名不用带前缀。

用法(仓库根):
    python scripts/check_quote_history.py 600138
    python scripts/check_quote_history.py 600138 000001 --json
    python scripts/check_quote_history.py --all --start 2020-01-01 --top 30
"""

from __future__ import annotations

import argparse
import bisect
import json
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ----------------------------------------------------------------- helpers
def _open_raw(market_db: str) -> sqlite3.Connection:
    """只读连 market.db —— 核查不写库,且不应干扰后台同步器的写锁。"""
    con = sqlite3.connect(f"file:{market_db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _calendar(con: sqlite3.Connection, start: date, end: date) -> list[str]:
    rows = con.execute(
        "SELECT date FROM trade_calendar WHERE date>=? AND date<=? ORDER BY date",
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    return [r[0] for r in rows]


def _latest_trade_date(con: sqlite3.Connection, today: date) -> str | None:
    rows = con.execute(
        "SELECT date FROM trade_calendar WHERE date<=? ORDER BY date DESC LIMIT 1",
        (today.isoformat(),),
    ).fetchall()
    return rows[0][0] if rows else None


def _code_window(con: sqlite3.Connection, code: str, start: str | None,
                 end: str | None) -> tuple[str, str, dict]:
    """Resolve the [start, end] window for one code + its roster metadata."""
    meta: dict = {}
    row = con.execute(
        "SELECT code, name, exchange, list_date, delist_date FROM stocks WHERE code=?",
        (code,),
    ).fetchone()
    if row is not None:
        meta = {"code": row["code"], "name": row["name"],
                "exchange": row["exchange"], "list_date": row["list_date"],
                "delist_date": row["delist_date"]}
    lo = start or (meta.get("list_date") or "2015-01-01")
    hi = end or (meta.get("delist_date") or date.today().isoformat())
    return lo, hi, meta


def _internal_gaps(dates: set[str], calendar: set[str]) -> list[tuple[str, str]]:
    """Contiguous runs of missing trading days INSIDE the stored span.

    A leading gap (before the first bar) is a *truncated history*, not an
    interior hole — reported separately by the caller.
    """
    if not dates:
        return []
    gaps: list[tuple[str, str]] = []
    run: list[str] = []
    first, last = min(dates), max(dates)
    for d in sorted(calendar):
        if d < first or d > last:
            continue
        if d in dates:
            if run:
                gaps.append((run[0], run[-1]))
                run = []
        else:
            run.append(d)
    if run:
        gaps.append((run[0], run[-1]))
    return gaps


def _bad_ohlc(row: sqlite3.Row) -> bool:
    """True for impossible bars —— 含价格字段为 NULL 的脏行(None 比较会抛错)。"""
    high, low, close = row["high"], row["low"], row["close"]
    if high is None or low is None or close is None:
        return True
    return high < low or close > high or close < low


# -------------------------------------------------------------- single code
def check_code(con: sqlite3.Connection, code: str, start: str | None,
               end: str | None, max_list: int = 20) -> dict:
    lo, hi, meta = _code_window(con, code, start, end)
    cal = _calendar(con, date.fromisoformat(lo), date.fromisoformat(hi))
    expected = set(cal)

    rows = con.execute(
        "SELECT date, open, high, low, close, volume, amount, adj_factor, source "
        "FROM daily_quotes WHERE code=? AND date>=? AND date<=? ORDER BY date",
        (code, lo, hi),
    ).fetchall()
    have = {r["date"] for r in rows}
    missing = sorted(expected - have)
    extra = sorted(have - expected)  # 非交易日却有 bar(多为脏数据)

    bad_ohlc = sum(1 for r in rows if _bad_ohlc(r))
    nonpos = sum(1 for r in rows
                 if any(r[k] is not None and r[k] <= 0 for k in ("open", "close")))
    no_factor = sum(1 for r in rows if not r["adj_factor"])
    sources = sorted({(r["source"] or "") for r in rows})

    present = len(expected & have)
    coverage = present / len(expected) if expected else 0.0
    interior = _internal_gaps(have, expected)

    # 结论
    if not rows:
        verdict = "未同步(该区间内 0 根 bar)"
    elif not expected:
        verdict = "交易日历未覆盖该区间,无法判定"
    elif coverage >= 0.999 and not bad_ohlc and not nonpos and not extra:
        verdict = "OK(覆盖完整)"
    elif coverage >= 0.95:
        verdict = f"轻微缺失({len(missing)} 个交易日)"
    else:
        verdict = f"严重缺失(覆盖 {coverage:.1%})"

    return {
        "code": code, "name": meta.get("name", ""),
        "exchange": meta.get("exchange", ""),
        "list_date": meta.get("list_date", ""),
        "delist_date": meta.get("delist_date"),
        "window": [lo, hi],
        "bars": len(rows),
        "expected_trading_days": len(expected),
        "present_trading_days": present,
        "coverage": round(coverage, 4),
        "first_bar": rows[0]["date"] if rows else None,
        "last_bar": rows[-1]["date"] if rows else None,
        "missing_days": missing,
        "missing_sample": missing[:max_list],
        "interior_gaps": interior[:max_list],
        "interior_gap_count": len(interior),
        "non_trading_days_with_bars": extra[:max_list],
        "bad_ohlc": bad_ohlc,
        "nonpos_price": nonpos,
        "missing_adj_factor": no_factor,
        "sources": sources,
        "verdict": verdict,
    }


# ------------------------------------------------------------------ all codes
def check_all(con: sqlite3.Connection, start: str, end: str,
              top: int) -> dict:
    """Aggregate coverage per code in [start, end] against the calendar.

    分子只数**落在交易日历上的 bar**(非交易日的脏 bar 不虚增覆盖),分母按该股
    在窗口内的真实存续区间([max(start, 上市日), min(end, 退市日)])取交易日数
    —— 新股/退市股不会因为「历史短」被排进最差榜。从未同步(全库 0 根 bar)与
    「窗口内无 bar」分开统计,两者口径不同,不能相减混用。
    """
    cal = _calendar(con, date.fromisoformat(start), date.fromisoformat(end))
    expected_n = len(cal)
    if not expected_n:
        return {"ok": False, "detail": "该区间内交易日历为空,无法核查", "rows": []}

    rows = con.execute(
        "SELECT d.code, COUNT(*) n, MIN(d.date) mn, MAX(d.date) mx "
        "FROM daily_quotes d JOIN trade_calendar c ON c.date=d.date "
        "WHERE d.date>=? AND d.date<=? GROUP BY d.code",
        (start, end),
    ).fetchall()
    stats = {r["code"]: (r["n"], r["mn"], r["mx"]) for r in rows}

    roster = con.execute(
        "SELECT code, name, list_date, delist_date FROM stocks").fetchall()
    meta = {r["code"]: r for r in roster}

    def _expected_days(code: str) -> int:
        m = meta.get(code)
        lo = max(start, (m["list_date"] if m else None) or start)
        hi = min(end, (m["delist_date"] if m else None) or end)
        if lo > hi:
            return 0
        return bisect.bisect_right(cal, hi) - bisect.bisect_left(cal, lo)

    out, outside_window, orphans = [], 0, []
    for code, (n, mn, mx) in stats.items():
        if code not in meta:
            # 库里有 bar 但名册里没有该代码:要么名册没同步到新股,要么代码格式
            # 不一致。缺上市日就没法算分母,不参与覆盖率排名,单独报出来。
            orphans.append({"code": code, "bars": n,
                            "first_bar": mn, "last_bar": mx})
            continue
        exp = _expected_days(code)
        if not exp:  # 窗口内尚未上市 / 已退市,不参与覆盖率排名
            outside_window += 1
            continue
        out.append({"code": code, "name": meta[code]["name"],
                    "list_date": meta[code]["list_date"],
                    "bars": n, "expected_trading_days": exp,
                    "first_bar": mn, "last_bar": mx,
                    "coverage": round(min(n / exp, 1.0), 4)})
    out.sort(key=lambda d: d["coverage"])
    orphans.sort(key=lambda d: d["bars"])

    total_stocks = len(roster)
    with_bars = sum(1 for code in stats if code in meta)
    never = con.execute(
        "SELECT s.code, s.name FROM stocks s WHERE NOT EXISTS "
        "(SELECT 1 FROM daily_quotes d WHERE d.code=s.code)"
    ).fetchall()

    return {
        "ok": True,
        "window": [start, end],
        "expected_trading_days": expected_n,
        "stocks_total": total_stocks,
        "codes_with_bars": with_bars,
        "codes_without_any_bar": len(never),
        "codes_no_bar_in_window": total_stocks - with_bars,
        "codes_outside_window": outside_window,
        "bar_codes_not_in_roster": len(orphans),
        "bar_codes_not_in_roster_sample": orphans[:top],
        "worst": out[:top],
        "worst_count": len(out),
        "never_synced_sample": [{"code": r["code"], "name": r["name"]}
                                for r in never[:top]],
    }


# --------------------------------------------------------------------- main
def _fmt_code_report(rep: dict) -> str:
    out = [f"{rep['code']} {rep['name']}"
           f"{'(' + rep['exchange'] + ')' if rep['exchange'] else ''}"
           f"  上市 {rep['list_date'] or '?'}"
           + (f" 退市 {rep['delist_date']}" if rep["delist_date"] else "")]
    out.append(f"  核查区间: {rep['window'][0]} ~ {rep['window'][1]}"
               f"  (应有 {rep['expected_trading_days']} 个交易日)")
    if rep["bars"] == 0:
        out.append("  ❌ 库内 0 根 bar —— 该股历史完全没同步")
        out.append(f"     修复: quanti sync --quotes --codes {rep['code']} --refetch")
        return "\n".join(out)
    out.append(f"  已存 bar: {rep['bars']} 根  "
               f"{rep['first_bar']} ~ {rep['last_bar']}  "
               f"source={','.join(rep['sources']) or '?'}")
    out.append(f"  交易日覆盖: {rep['present_trading_days']}/"
               f"{rep['expected_trading_days']} = {rep['coverage']:.2%}"
               f"   → {rep['verdict']}")
    if rep["missing_days"]:
        s = ", ".join(rep["missing_sample"])
        more = f" (共 {len(rep['missing_days'])} 天)" if len(rep["missing_days"]) > len(rep["missing_sample"]) else ""
        out.append(f"  ❌ 缺失交易日: {s}{more}")
    if rep["interior_gap_count"]:
        g = "; ".join(f"{a}~{b}" for a, b in rep["interior_gaps"])
        out.append(f"  ❌ 内部空洞 {rep['interior_gap_count']} 段: {g}")
    if rep["non_trading_days_with_bars"]:
        out.append(f"  ⚠️ 非交易日却有 bar: "
                   f"{', '.join(rep['non_trading_days_with_bars'])}")
    for key, label in (("bad_ohlc", "坏 OHLC"), ("nonpos_price", "非正价"),
                       ("missing_adj_factor", "缺复权因子")):
        if rep[key]:
            out.append(f"  ⚠️ {label}: {rep[key]} 行")
    if rep["coverage"] < 0.999:
        out.append(f"     修复: quanti sync --quotes --codes {rep['code']} --refetch")
    return "\n".join(out)


def _fmt_all_report(rep: dict) -> str:
    if not rep.get("ok"):
        return f"❌ {rep.get('detail')}"
    out = [f"全市场行情覆盖核查  {rep['window'][0]} ~ {rep['window'][1]}"
           f"  (应有 {rep['expected_trading_days']} 个交易日)",
           f"  名册 {rep['stocks_total']} 只 / 窗口内有 bar {rep['codes_with_bars']} 只"
           f" / 窗口内无 bar {rep['codes_no_bar_in_window']} 只"
           f"(其中全库从未同步 {rep['codes_without_any_bar']} 只)"]
    out.append("  覆盖最差的代码(分母按各股上市/退市日算):")
    out.append(f"    {'代码':<8}{'bar数':>7}{'应有':>7}  {'覆盖':>8}  首末日期")
    for r in rep["worst"]:
        out.append(f"    {r['code']:<8}{r['bars']:>7}{r['expected_trading_days']:>7}"
                   f"  {r['coverage']:>7.1%}  {r['first_bar']} ~ {r['last_bar']}")
    if rep["bar_codes_not_in_roster"]:
        out.append(f"  ⚠️ 库里有 bar 但名册查不到 {rep['bar_codes_not_in_roster']} 个代码"
                   "(名册漏同步新股 / 代码格式不一致,未计入上面的排名): "
                   + ", ".join(f"{x['code']}({x['bars']} 根)"
                               for x in rep["bar_codes_not_in_roster_sample"]))
    if rep["never_synced_sample"]:
        out.append("  完全没有任何 bar 的代码(前若干): "
                   + ", ".join(f"{x['code']}({x['name']})"
                               for x in rep["never_synced_sample"][:20]))
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(
        description="行情历史完整性核查(按交易日历比对已存 bar)")
    ap.add_argument("codes", nargs="*", help="股票代码(可多个);不给则配合 --all")
    ap.add_argument("--all", action="store_true", help="全市场聚合核查")
    ap.add_argument("--start", default=None,
                    help="核查起点(默认取该股上市日)")
    ap.add_argument("--end", default=None, help="核查终点(默认今天/退市日)")
    ap.add_argument("--market-db", default=str(ROOT / "data" / "market.db"))
    ap.add_argument("--top", type=int, default=20, help="--all 时列出的最差代码数")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args()

    if not args.all and not args.codes:
        ap.error("给至少一个代码,或加 --all")

    con = _open_raw(args.market_db)
    try:
        if args.all:
            today = date.today()
            start = args.start or (today - timedelta(days=365 * 5)).isoformat()
            end = args.end or today.isoformat()
            rep = check_all(con, start, end, args.top)
            if args.json:
                print(json.dumps(rep, ensure_ascii=False, indent=2))
            else:
                print(_fmt_all_report(rep))
        else:
            reps = [check_code(con, c, args.start, args.end) for c in args.codes]
            if args.json:
                print(json.dumps(reps if len(reps) > 1 else reps[0],
                                 ensure_ascii=False, indent=2))
            else:
                print("\n\n".join(_fmt_code_report(r) for r in reps))
    finally:
        con.close()


if __name__ == "__main__":
    main()
