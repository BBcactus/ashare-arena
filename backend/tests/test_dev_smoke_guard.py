"""冒烟脚本守卫：`session_guard` 是纯函数，这里钉死每个边界。

背景：2026-11-23 10:30:59 有人跑了 `scripts/dev_smoke_trading.py`，它发了真实
event 4751，把 agent 3/4 从睡眠里唤醒。脚本本身是「写库 + 下单 + 撮合」的重操作，
所以默认必须是 dry-run，真实执行要么在盘后，要么显式加 `--allow-during-session`。

时段口径（与 `app.marketdata.application.collect_auction` 同一套 A 股时间）：
集合竞价 09:15 开始，15:00 收盘。**午休 11:30–13:00 不单独放行**——午休跑出来的
委托会在 13:00 开盘立刻成交，与盘中跑没有区别，把它排除只会给「午休偷跑」留口子。
所以守卫是一个连续区间，左闭右开 `[09:15, 15:00)`。
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.shared.kernel.time import CN_TZ
from scripts.dev_smoke_trading import (
    SESSION_END,
    SESSION_START,
    _plan_lines,
    main,
    parse_args,
    session_guard,
)

TRADING_DAY = "2026-11-23"  # 周一
NON_TRADING_DAY = "2026-11-22"  # 周日


def _at(clock: str, *, day: str = TRADING_DAY) -> datetime:
    return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=CN_TZ)


def _guard(clock: str, *, trading_day: bool = True, allow: bool = False):
    return session_guard(
        _at(clock, day=TRADING_DAY if trading_day else NON_TRADING_DAY),
        is_trading_day=trading_day,
        allow_during_session=allow,
    )


# ---------------------------------------------------------------- 交易时段边界


def test_session_window_is_0915_to_1500():
    assert SESSION_START.isoformat() == "09:15:00"
    assert SESSION_END.isoformat() == "15:00:00"


@pytest.mark.parametrize(
    "clock",
    ["09:15:00", "09:30:00", "11:30:00", "12:00:00", "13:00:00", "14:59:59"],
)
def test_trading_session_is_rejected_by_default(clock: str):
    guard = _guard(clock)
    assert guard.allowed is False
    assert "真实执行已拒绝" in guard.reason
    assert guard.warning is None


@pytest.mark.parametrize("clock", ["00:00:00", "09:14:59", "15:00:00", "23:59:59"])
def test_outside_session_is_allowed(clock: str):
    guard = _guard(clock)
    assert guard.allowed is True
    assert "不在交易时段" in guard.reason
    assert guard.warning is None


def test_lunch_break_counts_as_session():
    """午休不是安全窗口：13:00 开盘会立刻成交，按盘中处理。"""
    guard = _guard("11:45:00")
    assert guard.allowed is False


# ---------------------------------------------------------------- 非交易日


def test_weekend_is_allowed_without_warning():
    guard = _guard("10:00:00", trading_day=False)
    assert guard.allowed is True
    assert "非交易日" in guard.reason
    assert guard.warning is None


# ---------------------------------------------------------------- 显式越过


def test_allow_during_session_passes_with_loud_warning():
    guard = _guard("10:30:00", allow=True)
    assert guard.allowed is True
    assert "已由 --allow-during-session 放行" in guard.reason
    assert guard.warning is not None
    assert "真实执行" in guard.warning and "唤醒" in guard.warning


def test_allow_during_session_does_not_affect_outside_hours():
    guard = _guard("16:00:00", allow=True)
    assert guard.allowed is True
    assert guard.warning is None


# ---------------------------------------------------------------- 时区


def test_utc_input_is_converted_to_beijing():
    """传进来的时刻可能带 UTC 时区：判断必须换算到北京时间。"""
    # 02:30 UTC = 10:30 北京，交易时段
    moment = datetime(2026, 11, 23, 2, 30, tzinfo=UTC)
    guard = session_guard(moment, is_trading_day=True)
    assert guard.allowed is False
    assert "10:30:00" in guard.reason


# ---------------------------------------------------------------- CLI 默认值


def test_cli_defaults_to_dry_run():
    args = parse_args([])
    assert args.execute is False
    assert args.allow_during_session is False


def test_cli_execute_requires_explicit_flag():
    args = parse_args(["--execute", "--allow-during-session"])
    assert args.execute is True
    assert args.allow_during_session is True


def test_main_refuses_execute_during_session_before_touching_db():
    """真实执行在交易时段必须在连库之前就退出，返回码 2。"""
    assert main(["--execute"], now=_at("10:30:00")) == 2


def test_plan_lines_are_gbk_encodable():
    """Windows 中文控制台是 GBK：打出 `−`（U+2212）会 UnicodeEncodeError 中断 dry-run。"""
    for line in _plan_lines(_at("22:00:00")):
        line.encode("gbk")
