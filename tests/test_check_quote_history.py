"""scripts/check_quote_history.py 的单元测试。

覆盖:交易日历比对、内部空洞识别、覆盖率判定、脏数据(坏 OHLC / 非正价 /
非交易日 bar)检出,以及「完全没同步」和「上市首日到今天全覆盖」两个边界。
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import check_quote_history as chq  # noqa: E402


DDL = """
CREATE TABLE stocks (
    code TEXT PRIMARY KEY, name TEXT, exchange TEXT,
    list_date TEXT, delist_date TEXT);
CREATE TABLE trade_calendar (date TEXT PRIMARY KEY);
CREATE TABLE daily_quotes (
    code TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL,
    volume REAL, amount REAL, adj_factor REAL, source TEXT);
"""


def _cal(con, *days: str) -> None:
    con.executemany(
        "INSERT INTO trade_calendar(date) VALUES (?)", [(d,) for d in days])


def _bar(con, code: str, d: str, close: float = 10.0, *, high: float = 11.0,
         low: float = 9.0, open_: float = 10.0, factor: float = 1.0,
         source: str = "akshare") -> None:
    con.execute(
        "INSERT INTO daily_quotes(code,date,open,high,low,close,volume,amount,"
        "adj_factor,source) VALUES (?,?,?,?,?,?,0,0,?,?)",
        (code, d, open_, high, low, close, factor, source))


@pytest.fixture()
def con():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript(DDL)
    yield c
    c.close()


def test_full_coverage_is_ok(con):
    con.execute("INSERT INTO stocks VALUES ('600138','中青旅','SH','2020-01-02',NULL)")
    _cal(con, "2020-01-02", "2020-01-03", "2020-01-06")
    for d in ("2020-01-02", "2020-01-03", "2020-01-06"):
        _bar(con, "600138", d)

    rep = chq.check_code(con, "600138", None, None)
    assert rep["coverage"] == 1.0
    assert rep["missing_days"] == []
    assert rep["interior_gap_count"] == 0
    assert "OK" in rep["verdict"]


def test_missing_day_is_reported(con):
    con.execute("INSERT INTO stocks VALUES ('600138','中青旅','SH','2020-01-02',NULL)")
    _cal(con, "2020-01-02", "2020-01-03", "2020-01-06")
    _bar(con, "600138", "2020-01-02")
    _bar(con, "600138", "2020-01-06")

    rep = chq.check_code(con, "600138", None, None)
    assert rep["missing_days"] == ["2020-01-03"]
    assert rep["coverage"] == pytest.approx(2 / 3, abs=1e-4)
    assert rep["interior_gap_count"] == 1
    assert rep["interior_gaps"] == [("2020-01-03", "2020-01-03")]


def test_unsynced_code_reports_zero_bars(con):
    con.execute("INSERT INTO stocks VALUES ('600138','中青旅','SH','2020-01-02',NULL)")
    _cal(con, "2020-01-02", "2020-01-03")

    rep = chq.check_code(con, "600138", None, None)
    assert rep["bars"] == 0
    assert "未同步" in rep["verdict"]


def test_dirty_rows_are_flagged(con):
    con.execute("INSERT INTO stocks VALUES ('600138','中青旅','SH','2020-01-02',NULL)")
    _cal(con, "2020-01-02", "2020-01-03")
    _bar(con, "600138", "2020-01-02")
    # close > high → 坏 OHLC;open <= 0 → 非正价
    _bar(con, "600138", "2020-01-03", close=99.0, high=11.0, low=9.0, open_=0.0)

    rep = chq.check_code(con, "600138", None, None)
    assert rep["bad_ohlc"] == 1
    assert rep["nonpos_price"] == 1


def test_bar_on_non_trading_day_is_flagged(con):
    con.execute("INSERT INTO stocks VALUES ('600138','中青旅','SH','2020-01-02',NULL)")
    _cal(con, "2020-01-02", "2020-01-03")
    _bar(con, "600138", "2020-01-02")
    _bar(con, "600138", "2020-01-04")  # 周末,不在日历里

    rep = chq.check_code(con, "600138", None, None)
    assert rep["non_trading_days_with_bars"] == ["2020-01-04"]


def test_window_defaults_to_list_and_delist_dates(con):
    con.execute(
        "INSERT INTO stocks VALUES ('600138','中青旅','SH','2020-01-02','2020-06-30')")
    _cal(con, "2020-01-02", "2020-03-01", "2020-06-30", "2020-09-01")
    for d in ("2020-01-02", "2020-03-01", "2020-06-30", "2020-09-01"):
        _bar(con, "600138", d)

    rep = chq.check_code(con, "600138", None, None)
    # 退市后的 bar 不该被算进覆盖区间
    assert rep["window"] == ["2020-01-02", "2020-06-30"]
    assert rep["expected_trading_days"] == 3
    assert rep["coverage"] == 1.0


def test_check_all_ranks_by_coverage(con):
    con.execute("INSERT INTO stocks VALUES ('600138','A','SH','2020-01-02',NULL)")
    con.execute("INSERT INTO stocks VALUES ('000001','B','SZ','2020-01-02',NULL)")
    con.execute("INSERT INTO stocks VALUES ('000002','C','SZ','2020-01-02',NULL)")
    _cal(con, "2020-01-02", "2020-01-03")
    _bar(con, "600138", "2020-01-02")
    _bar(con, "600138", "2020-01-03")
    _bar(con, "000001", "2020-01-02")

    rep = chq.check_all(con, "2020-01-02", "2020-01-03", top=10)
    assert rep["expected_trading_days"] == 2
    assert rep["codes_with_bars"] == 2
    assert rep["codes_without_any_bar"] == 1
    assert rep["worst"][0]["code"] == "000001"
    assert rep["never_synced_sample"][0]["code"] == "000002"


def test_check_all_never_synced_is_not_window_gap(con):
    """有 bar 但在窗口之外 ≠ 从未同步;两个计数必须分开。"""
    con.execute("INSERT INTO stocks VALUES ('600138','A','SH','2019-01-02',NULL)")
    con.execute("INSERT INTO stocks VALUES ('000001','B','SZ','2020-01-02',NULL)")
    _cal(con, "2019-01-02", "2020-01-02", "2020-01-03")
    _bar(con, "600138", "2019-01-02")  # 只有窗口前的 bar
    _bar(con, "000001", "2020-01-02")

    rep = chq.check_all(con, "2020-01-02", "2020-01-03", top=10)
    assert rep["stocks_total"] == 2
    assert rep["codes_with_bars"] == 1
    assert rep["codes_without_any_bar"] == 0
    assert rep["codes_no_bar_in_window"] == 1
    assert rep["never_synced_sample"] == []


def test_check_all_denominator_follows_list_date(con):
    """新股的覆盖率分母是「上市之后」的交易日,不该因历史短被判缺失。"""
    con.execute("INSERT INTO stocks VALUES ('301661','NEW','SZ','2020-01-03',NULL)")
    con.execute("INSERT INTO stocks VALUES ('600138','OLD','SH','2020-01-02',NULL)")
    _cal(con, "2020-01-02", "2020-01-03", "2020-01-06")
    _bar(con, "301661", "2020-01-03")
    _bar(con, "301661", "2020-01-06")
    _bar(con, "600138", "2020-01-02")

    rep = chq.check_all(con, "2020-01-02", "2020-01-06", top=10)
    new = next(r for r in rep["worst"] if r["code"] == "301661")
    assert new["expected_trading_days"] == 2
    assert new["coverage"] == 1.0
    # 最差榜被真正缺数据的 600138 占据,而不是刚上市的新股
    assert rep["worst"][0]["code"] == "600138"


def test_check_all_ignores_non_trading_day_bars(con):
    con.execute("INSERT INTO stocks VALUES ('600138','A','SH','2020-01-02',NULL)")
    _cal(con, "2020-01-02", "2020-01-03")
    _bar(con, "600138", "2020-01-02")
    _bar(con, "600138", "2020-01-04")  # 周末脏 bar,不该把覆盖刷成 100%

    rep = chq.check_all(con, "2020-01-02", "2020-01-03", top=10)
    assert rep["worst"][0]["bars"] == 1
    assert rep["worst"][0]["coverage"] == pytest.approx(0.5)


def test_check_all_reports_bar_codes_missing_from_roster(con):
    """名册里没有的代码没法算分母,应单独报出而不是混进最差榜。"""
    con.execute("INSERT INTO stocks VALUES ('600138','A','SH','2020-01-02',NULL)")
    _cal(con, "2020-01-02", "2020-01-03")
    _bar(con, "600138", "2020-01-02")
    _bar(con, "600138", "2020-01-03")
    _bar(con, "301661", "2020-01-03")  # 名册里没有这只

    rep = chq.check_all(con, "2020-01-02", "2020-01-03", top=10)
    assert [r["code"] for r in rep["worst"]] == ["600138"]
    assert rep["worst"][0]["coverage"] == 1.0
    assert rep["bar_codes_not_in_roster"] == 1
    assert rep["bar_codes_not_in_roster_sample"][0]["code"] == "301661"


def test_null_price_row_is_flagged_not_crashing(con):
    con.execute("INSERT INTO stocks VALUES ('600138','A','SH','2020-01-02',NULL)")
    _cal(con, "2020-01-02")
    con.execute("INSERT INTO daily_quotes(code,date,open,high,low,close,volume,"
                "amount,adj_factor,source) VALUES ('600138','2020-01-02',"
                "10.0,NULL,NULL,10.0,0,0,1.0,'akshare')")

    rep = chq.check_code(con, "600138", None, None)
    assert rep["bad_ohlc"] == 1

