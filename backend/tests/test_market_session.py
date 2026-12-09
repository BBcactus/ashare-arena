"""市场时段（item 284）：`market_session()` + `GET /market/session`。

覆盖三件事：
1. `market_session` 纯函数的时段映射（交易日早盘/午休/午盘/盘后、集合竞价边界）；
2. 休市与节日名（周末无名「休市」、国庆「国庆休市」、劳动节/中秋同名）；
3. 端点响应的字段形状、`now_text` 北京时间格式与预估年份 gap。
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from datetime import datetime

import pytest
from starlette.testclient import TestClient

from app.main import app
from app.marketdata.application.market_session import GetMarketSession
from app.marketdata.domain.trading_days import (
    HOLIDAY_NAMES,
    holiday_name,
    market_session,
    validate_holidays,
)
from app.shared.kernel.time import CN_TZ

URL = "/api/v1/market/session"
NOW_TEXT = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


def at(year: int, month: int, day: int, hour: int = 10, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=CN_TZ)


# ---------- 1. 交易日时段映射 ----------


@pytest.mark.parametrize(
    ("moment", "label"),
    [
        (at(2026, 11, 18, 8, 30), "盘前"),
        (at(2026, 11, 18, 9, 15), "集合竞价"),  # 开盘集合竞价边界（可撤单）
        (at(2026, 11, 18, 9, 20), "集合竞价"),
        (at(2026, 11, 18, 9, 25), "集合竞价"),  # 开盘价已定、连续竞价未开始
        (at(2026, 11, 18, 9, 30), "早盘"),
        (at(2026, 11, 18, 11, 30), "午休"),
        (at(2026, 11, 18, 13, 0), "午盘"),
        (at(2026, 11, 18, 14, 57), "收盘集合竞价"),
        (at(2026, 11, 18, 15, 0), "盘后"),
    ],
)
def test_trading_day_phase_labels(moment, label: str):
    session = market_session(moment)
    assert session.is_trading_day is True
    assert session.label == label
    assert session.holiday is None


# ---------- 2. 休市与节日名 ----------


def test_weekend_is_closed_without_name():
    session = market_session(at(2026, 11, 21))  # 周六
    assert session.is_trading_day is False
    assert session.label == "休市"
    assert session.holiday is None


@pytest.mark.parametrize(
    ("moment", "holiday"),
    [
        (at(2026, 10, 1), "国庆"),
        (at(2025, 10, 1), "国庆"),
        (at(2026, 5, 1), "劳动节"),
        (at(2026, 2, 17), "春节"),
        (at(2027, 9, 15), "中秋节"),
    ],
)
def test_holiday_name_labels(moment, holiday: str):
    session = market_session(moment)
    assert session.is_trading_day is False
    assert session.holiday == holiday
    assert session.label == f"{holiday}休市"


def test_every_named_holiday_is_a_closed_day():
    for day, name in HOLIDAY_NAMES.items():
        assert holiday_name(day) == name
        assert market_session(at(day.year, day.month, day.day)).label == f"{name}休市"


def test_names_cover_three_years_and_required_festivals():
    assert {day.year for day in HOLIDAY_NAMES} == {2025, 2026, 2027}
    assert {name for name in HOLIDAY_NAMES.values()} >= {
        "元旦",
        "春节",
        "清明节",
        "劳动节",
        "端午节",
        "中秋节",
        "国庆",
    }


def test_shipped_names_pass_validation():
    assert validate_holidays() == []


def test_name_outside_date_table_is_rejected():
    errors = validate_holidays(
        {"2026": ["2026-10-01", "2026-10-02"] * 5, "_names": {"2026-10-03": "国庆"}}
    )
    assert any("_names" in error and "不在休市日期表里" in error for error in errors)


def test_weekend_name_is_rejected():
    weekdays = [f"2026-01-{day:02d}" for day in (5, 6, 7, 8, 9, 12, 13, 14, 15, 16)]
    errors = validate_holidays(
        {"2026": weekdays, "_names": {"2026-01-10": "元旦"}}  # 周六
    )
    assert any("周末不需要名字" in error for error in errors)


def test_empty_name_is_rejected():
    errors = validate_holidays({"2026": ["2026-10-01"] * 10, "_names": {"2026-10-01": " "}})
    assert any("节日名不能为空" in error for error in errors)


def test_non_iso_name_key_is_rejected():
    errors = validate_holidays({"2026": ["2026-10-01"] * 10, "_names": {"2026-10-32": "国庆"}})
    assert any("不是 YYYY-MM-DD" in error for error in errors)


# ---------- 3. 时段闸门字段（S3） ----------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("moment", "phase", "can_place", "can_cancel"),
    [
        (at(2026, 11, 18, 9, 19), "call_auction_open", True, True),
        (at(2026, 11, 18, 9, 20), "call_auction_locked", True, False),
        (at(2026, 11, 18, 9, 25), "auction_settled", True, True),
        (at(2026, 11, 18, 10, 0), "morning", True, True),
        (at(2026, 11, 18, 11, 30), "lunch_break", False, False),
        (at(2026, 11, 18, 14, 57), "closing_auction", True, False),
        (at(2026, 11, 18, 15, 0), "closed", False, False),
    ],
)
async def test_session_flags_follow_order_window(moment, phase, can_place, can_cancel):
    result = await GetMarketSession(clock=lambda: moment).execute()

    assert result.fact["phase"] == phase
    assert result.fact["can_place"] is can_place
    assert result.fact["can_cancel"] is can_cancel


@pytest.mark.asyncio
async def test_session_flags_are_closed_on_holiday():
    result = await GetMarketSession(clock=lambda: at(2026, 10, 1, 10, 0)).execute()

    assert result.fact["session_label"] == "国庆休市"
    assert result.fact["phase"] == "closed"
    assert result.fact["can_place"] is False
    assert result.fact["can_cancel"] is False


# ---------- 4. 端点 ----------

class FakeContainer:
    def __init__(self, now) -> None:
        # 路由的 `_container` 用 get_quote 判断容器是否启动；本用例只需要时段
        self.get_quote = object()
        self.get_market_session = GetMarketSession(clock=lambda: now)


@contextmanager
def _client(now):
    had = hasattr(app.state, "marketdata")
    previous = getattr(app.state, "marketdata", None)
    app.state.marketdata = FakeContainer(now)
    try:
        yield TestClient(app)
    finally:
        if had:
            app.state.marketdata = previous
        else:
            del app.state.marketdata


def test_endpoint_non_trading_day_returns_closed_and_holiday():
    with _client(at(2026, 10, 1, 10, 0)) as client:
        response = client.get(URL)

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["gap"] is None
    fact = data["fact"]
    assert fact["session_label"] == "国庆休市"
    assert fact["is_trading_day"] is False
    assert fact["holiday"] == "国庆"
    assert NOW_TEXT.match(fact["now_text"])


def test_endpoint_trading_day_morning_and_now_text_format():
    with _client(at(2026, 11, 18, 10, 5)) as client:
        response = client.get(URL)

    data = response.json()["data"]
    assert data["fact"]["now_text"] == "2026-11-18 10:05:00"
    assert data["fact"]["session_label"] == "早盘"
    assert data["fact"]["is_trading_day"] is True
    assert data["fact"]["holiday"] is None


def test_endpoint_estimated_year_reports_gap():
    with _client(at(2027, 9, 15, 10, 0)) as client:
        response = client.get(URL)

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["gap"] == "trading_calendar.estimated"
    assert data["fact"]["session_label"] == "中秋节休市"
