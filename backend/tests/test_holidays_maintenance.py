"""休市表维护机制（`docs/time-semantics.md` §3「休市表维护」）。

`is_trading_day` 的正确性只有两个来源：**表里有没有这一天** 和 **表的写法对不对**。
后者是纯机械的，所以用测试钉死；前者靠年份覆盖检查 + 预估年份提醒（谁在什么时候补）。

覆盖四件事：
1. 现网 `holidays.json` 通过结构校验，年份覆盖「当年 + 下一年」；
2. 畸形表能被抓出来（周末、年份不符、非 ISO、重复、空表、少排）；
3. 已知日期的交易日断言（春节 / 国庆 / 调休上班的周六 / 普通周一）；
4. 预估年份的提醒口径：当年还在预估 = error，下一年预估 = warning。
"""
from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path

import pytest

from app.marketdata.domain.trading_days import (
    ESTIMATED_YEARS,
    HOLIDAY_YEARS,
    MIN_HOLIDAYS_PER_YEAR,
    is_trading_day,
    validate_holidays,
)
from app.marketdata.domain.trading_days import (
    holiday_issues as issues,
)

CHECK_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_holidays.py"


def _load_check_script():
    spec = importlib.util.spec_from_file_location("check_holidays", CHECK_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------- 1. 现网表结构 ----------


def test_shipped_table_is_valid():
    assert validate_holidays() == []


def test_table_covers_current_and_next_year():
    """A股休市表必须同时有当年和下一年：跨年前排不出下一年 = 1 月起判错交易日。"""
    for year in (date.today().year, date.today().year + 1):
        assert year in HOLIDAY_YEARS, f"{year} 年休市表缺失"


def test_years_are_sorted_and_parsed_as_int():
    assert list(HOLIDAY_YEARS) == sorted(HOLIDAY_YEARS)
    assert all(isinstance(year, int) for year in HOLIDAY_YEARS)


def test_estimated_years_exist_in_table():
    """`_estimated_years` 里写了表里没有的年份，说明键拼错了。"""
    assert ESTIMATED_YEARS <= set(HOLIDAY_YEARS)


# ---------- 2. 畸形表要被抓出来 ----------


def test_weekend_entry_is_rejected():
    errors = validate_holidays({"2026": [f"2026-01-{day:02d}" for day in range(3, 20)]})
    assert any("周末" in error for error in errors)
    assert any("2026-01-03" in error for error in errors)  # 周六


def test_year_mismatch_is_rejected():
    errors = validate_holidays({"2026": ["2027-01-01"]})
    assert any("年份与键不符" in error for error in errors)


def test_non_iso_and_non_canonical_dates_are_rejected():
    assert any("不是 YYYY-MM-DD" in e for e in validate_holidays({"2026": ["2026/01/01"]}))
    # `date.fromisoformat` 认 20260101，但表里要可检索的规范写法
    assert any("不是规范写法" in e for e in validate_holidays({"2026": ["20260101"]}))


def test_duplicate_date_is_rejected():
    errors = validate_holidays({"2026": ["2026-01-01", "2026-01-01"]})
    assert any("重复" in error for error in errors)


def test_empty_table_is_rejected():
    assert any("没有任何年份键" in error for error in validate_holidays({}))


def test_unfinished_year_is_rejected():
    errors = validate_holidays({"2026": ["2026-01-01"]})
    assert any(str(MIN_HOLIDAYS_PER_YEAR) in error for error in errors)


def test_misparsed_estimated_year_is_rejected():
    errors = validate_holidays({"2026": [], "_estimated_years": ["2027"]})
    assert any("_estimated_years" in error for error in errors)


# ---------- 3. 已知日期（国务院 2026 年放假安排） ----------


@pytest.mark.parametrize(
    "day",
    [
        date(2026, 2, 16),  # 春节 周一
        date(2026, 2, 17),  # 春节
        date(2026, 2, 20),  # 春节 周五
        date(2026, 10, 1),  # 国庆 周四
        date(2026, 10, 8),  # 国庆 周四
        date(2026, 1, 2),  # 元旦调休 周五
    ],
)
def test_known_holidays_are_closed(day: date):
    assert is_trading_day(day) is False


@pytest.mark.parametrize(
    "day",
    [
        date(2026, 11, 23),  # 周一
        date(2026, 9, 30),  # 国庆前一天 周三
        date(2026, 10, 9),  # 国庆后第一天 周五
        date(2025, 1, 27),  # 2025 春节前一天 周一
    ],
)
def test_known_trading_days_are_open(day: date):
    assert is_trading_day(day) is True


def test_weekend_makeup_workday_is_still_closed():
    """调休上班的周六（2026-02-14 春节前补班）股市同样不开市，不必也不会进休市表。"""
    day = date(2026, 2, 14)
    assert day.weekday() == 5
    assert is_trading_day(day) is False


# ---------- 4. 预估年份的提醒口径 ----------


def test_current_year_estimated_is_error():
    """当年还在用预估表 = 休市日会被当交易日，必须阻塞。"""
    errors, _ = issues(date(2027, 3, 1))
    assert any("2027 年休市表仍是预估" in error for error in errors)


def test_next_year_estimated_is_only_warning():
    errors, warnings = issues(date(2026, 11, 23))
    assert errors == []
    assert any("2027 年休市表是预估" in warning for warning in warnings)


def test_missing_year_is_error_for_current_year():
    errors, warnings = issues(date(2024, 1, 1))
    assert any("2024 年休市表缺失" in error for error in errors)
    assert warnings == []  # 2025 在表里，不许瞎报


# ---------- 5. CI 门闸脚本 ----------


def test_check_script_passes_on_shipped_table(capsys: pytest.CaptureFixture[str]):
    module = _load_check_script()
    assert module.main(["--today", "2026-11-23"]) == 0
    assert "休市表校验通过" in capsys.readouterr().out


def test_check_script_fails_when_year_missing(capsys: pytest.CaptureFixture[str]):
    module = _load_check_script()
    assert module.main(["--today", "2030-01-02"]) == 1
    assert "ERROR" in capsys.readouterr().out
