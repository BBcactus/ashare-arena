"""外盘行情契约（item 133）：REST `/market/overseas` 用例 + MCP `overseas_get`。

守四件事（都是会被 agent 直接当数字用的口径）：
1. `pct_chg` 是 **ratio**，且用 close/prev_close 现算——库里 `change_pct` 混口径不可信；
2. `as_of` 带 `+08:00`；没收盘的交易日 `is_final=false` 且 `as_of` 是采集时刻，不是收盘时刻；
3. 库里没有的标的给 `null` 行 + `fact.gaps`，不抛异常、不编数；
4. MCP 默认只发核心一组、传 `symbols` 只回子集、`summary` 覆盖每个标的的方向。

全部纯内存（fake repo），不碰真库。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from app.agent.api import mcp_server
from app.marketdata.application.get_overseas import (
    ALL_SECIDS,
    CORE_SECIDS,
    GetOverseas,
    expected_trade_date,
    resolve_symbols,
)
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import CN_TZ

#: 真库最近一次同步的 ingested_at（UTC 15:24 = 北京 23:24，美股场次还没收）。
INGESTED = datetime(2026, 11, 23, 15, 24, 22, tzinfo=UTC)
#: 美股 11-23 场次未收盘的时刻（北京 11-24 01:04）。
BEFORE_US_CLOSE = datetime(2026, 11, 24, 1, 4, tzinfo=CN_TZ)
#: 美股 11-23 场次已收盘（北京 11-24 10:00）。
AFTER_US_CLOSE = datetime(2026, 11, 24, 10, 0, tzinfo=CN_TZ)


def _bar(
    secid: str,
    day: str,
    close: str,
    *,
    change_pct: str | None = None,
    ingested_at: datetime = INGESTED,
) -> dict[str, Any]:
    """照抄 `SqlSyncRepository.overseas_bars` 的行形状（多一个 rn 也不影响用例）。"""
    return {
        "secid": secid,
        "us_date": date.fromisoformat(day),
        "close": Decimal(close),
        "change_pct": None if change_pct is None else Decimal(change_pct),
        "ingested_at": ingested_at,
        "rn": 1,
    }


class _Repo:
    """假仓储：按 secid 返回最近 count+1 根（升序），与真 SQL 语义一致。"""

    def __init__(self, rows: dict[str, list[dict[str, Any]]]) -> None:
        self.rows = rows
        self.calls: list[tuple[list[str], int]] = []

    async def overseas_bars(self, secids: list[str], *, count: int = 1):
        self.calls.append((list(secids), count))
        return {
            secid: list(self.rows.get(secid) or [])[-(count + 1) :]
            for secid in secids
        }


def _scope(repo: _Repo):
    @asynccontextmanager
    async def _cm():
        yield repo

    return _cm


def _use_case(repo: _Repo) -> GetOverseas:
    return GetOverseas(_scope(repo))


# ---------------------------------------------------------------- 涨跌幅口径


async def test_pct_chg_is_ratio_and_ignores_stored_change_pct():
    """库里 change_pct 历史行是百分数（3.11），下发的必须是 ratio（+1.50%）。"""
    repo = _Repo(
        {
            "100.NDX": [
                _bar("100.NDX", "2026-11-20", "20000.000", change_pct="3.11"),
                _bar("100.NDX", "2026-11-23", "20300.000", change_pct="150.0"),
            ]
        }
    )
    result = await _use_case(repo).execute("100.NDX", now=BEFORE_US_CLOSE)
    item = result.to_dict()["fact"]["items"][0]
    assert item["pct_chg"] == pytest.approx(0.015)
    assert abs(item["pct_chg"]) <= 1
    assert item["close"] == 20300.0  # 点位是 float，不是字符串
    assert item["prev_close"] == 20000.0
    assert repo.calls == [(["100.NDX"], 1)]


async def test_count_returns_newest_first_with_chained_prev_close():
    repo = _Repo(
        {
            "100.HSI": [
                _bar("100.HSI", "2026-11-19", "100.0"),
                _bar("100.HSI", "2026-11-20", "110.0"),
                _bar("100.HSI", "2026-11-23", "121.0"),
            ]
        }
    )
    result = await _use_case(repo).execute("HSI", count=2, now=AFTER_US_CLOSE)
    items = result.to_dict()["fact"]["items"]
    assert [row["trade_date"] for row in items] == ["2026-11-23", "2026-11-20"]
    assert [row["pct_chg"] for row in items] == [pytest.approx(0.1), pytest.approx(0.1)]
    assert [row["prev_close"] for row in items] == [110.0, 100.0]
    assert repo.calls == [(["100.HSI"], 2)]


async def test_count_bounds_are_rejected():
    repo = _Repo({})
    with pytest.raises(InvalidArgument):
        await _use_case(repo).execute("HSI", count=521)
    with pytest.raises(InvalidArgument):
        await _use_case(repo).execute("HSI", count=0)


# ---------------------------------------------------------------- 时间与 final/stale


async def test_us_bar_before_close_is_not_final_and_as_of_is_ingested_at():
    repo = _Repo(
        {
            "100.NDX": [
                _bar("100.NDX", "2026-11-20", "20000.0"),
                _bar("100.NDX", "2026-11-23", "20300.0"),
            ]
        }
    )
    result = await _use_case(repo).execute("100.NDX", now=BEFORE_US_CLOSE)
    item = result.to_dict()["fact"]["items"][0]
    assert item["is_final"] is False
    # 北京 23:24 采集（UTC 15:24）→ 出口必须是 +08:00，且不能拿「次日 05:00 收盘」冒充
    assert item["as_of"] == "2026-11-23T23:24:22+08:00"
    assert item["synced_at"] == "2026-11-23T23:24:22+08:00"


async def test_us_bar_after_close_is_final_with_close_moment_as_as_of():
    repo = _Repo(
        {
            "100.NDX": [
                _bar("100.NDX", "2026-11-20", "20000.0"),
                _bar("100.NDX", "2026-11-23", "20300.0"),
            ]
        }
    )
    result = await _use_case(repo).execute("100.NDX", now=AFTER_US_CLOSE)
    item = result.to_dict()["fact"]["items"][0]
    assert item["is_final"] is True
    assert item["as_of"] == "2026-11-24T05:00:00+08:00"
    assert item["as_of"].endswith("+08:00")


async def test_asia_bar_is_final_on_the_same_evening():
    """恒指 11-23 当日 16:00 就收完了，北京 11-24 01:04 读它必须是 final。"""
    repo = _Repo({"100.HSI": [_bar("100.HSI", "2026-11-20", "100.0"), _bar("100.HSI", "2026-11-23", "101.0")]})
    result = await _use_case(repo).execute("HSI", now=BEFORE_US_CLOSE)
    item = result.to_dict()["fact"]["items"][0]
    assert item["is_final"] is True
    assert item["as_of"] == "2026-11-23T16:00:00+08:00"


async def test_europe_bar_settles_after_beijing_midnight():
    """富时 16:30 GMT 收 = 北京次日 00:30：00:00 读它必须还没定格。"""
    rows = {"100.FTSE": [_bar("100.FTSE", "2026-11-20", "10346.34"), _bar("100.FTSE", "2026-11-23", "10480.82")]}
    before = await _use_case(_Repo(rows)).execute("FTSE", now=datetime(2026, 11, 24, 0, 0, tzinfo=CN_TZ))
    item = before.to_dict()["fact"]["items"][0]
    assert item["is_final"] is False
    after = await _use_case(_Repo(rows)).execute("FTSE", now=datetime(2026, 11, 24, 0, 31, tzinfo=CN_TZ))
    settled = after.to_dict()["fact"]["items"][0]
    assert settled["is_final"] is True
    assert settled["as_of"] == "2026-11-24T00:30:00+08:00"


async def test_one_missing_session_is_not_stale_but_two_is():
    """日经 11-23 休市（最新 11-20）是正常；落后到 11-18 才算过期。"""
    rows = {
        "100.N225": [_bar("100.N225", "2026-11-19", "30000.0"), _bar("100.N225", "2026-11-20", "30100.0")],
        "100.DJIA": [_bar("100.DJIA", "2026-11-17", "40000.0"), _bar("100.DJIA", "2026-11-18", "40100.0")],
    }
    result = await _use_case(_Repo(rows)).execute("N225,DJIA", now=BEFORE_US_CLOSE)
    by_symbol = {row["symbol"]: row for row in result.to_dict()["fact"]["items"]}
    assert by_symbol["100.N225"]["stale"] is False
    assert by_symbol["100.DJIA"]["stale"] is True
    assert expected_trade_date("100.N225", BEFORE_US_CLOSE) == date(2026, 11, 23)


# ---------------------------------------------------------------- 缺数据


async def test_unknown_but_valid_secid_returns_null_row_and_gap():
    """`100.XXX` 是合法 secid 但库里没有：给 null 行 + gaps，不 500、不编数。"""
    repo = _Repo({"100.NDX": [_bar("100.NDX", "2026-11-20", "20000.0"), _bar("100.NDX", "2026-11-23", "20300.0")]})
    result = await _use_case(repo).execute("100.NDX,100.FTSE", now=AFTER_US_CLOSE)
    fact = result.to_dict()["fact"]
    assert result.gap is None  # 有一个标的读到了，信封层不算缺口
    by_symbol = {row["symbol"]: row for row in fact["items"]}
    assert by_symbol["100.NDX"]["close"] == 20300.0
    missing = by_symbol["100.FTSE"]
    assert missing == {
        "symbol": "100.FTSE",
        "name": "英国富时100",
        "trade_date": None,
        "close": None,
        "pct_chg": None,
        "prev_close": None,
        "as_of": None,
        "is_final": False,
        "stale": True,
        "synced_at": None,
        "source": None,
    }
    assert any("100.FTSE" in gap for gap in fact["gaps"])


async def test_all_missing_keeps_null_rows_and_sets_envelope_gap():
    result = await _use_case(_Repo({})).execute("100.FTSE", now=AFTER_US_CLOSE)
    payload = result.to_dict()
    assert payload["gap"] and "100.FTSE" in payload["gap"]
    assert payload["fact"]["items"][0]["close"] is None
    assert payload["as_of"].endswith("+08:00")


# ---------------------------------------------------------------- symbols 解析


def test_resolve_symbols_accepts_secid_short_name_and_chinese():
    assert resolve_symbols("HSI, 100.NDX,恒生") == ["100.HSI", "100.NDX"]
    assert resolve_symbols("ixic") == ["100.NDX"]
    assert resolve_symbols(None) == list(ALL_SECIDS)
    assert resolve_symbols(None, default=CORE_SECIDS) == list(CORE_SECIDS)


def test_resolve_symbols_rejects_unknown_and_empty():
    with pytest.raises(InvalidArgument):
        resolve_symbols("FOO,HSI")
    with pytest.raises(InvalidArgument):
        resolve_symbols(" , ")


# ---------------------------------------------------------------- MCP 工具


class _Recorder:
    """替身 `_request`：记下调用，返回固定 envelope（可替换）。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.response: dict[str, Any] = {
            "fact": {"items": [], "gaps": []},
            "gap": None,
            "evidence": "stub",
            "as_of": "2026-11-23T23:24:22+08:00",
        }

    async def __call__(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"method": method, "path": path, **kwargs})
        return self.response


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    recorder = _Recorder()
    monkeypatch.setattr(mcp_server, "_request", recorder)
    return recorder


async def test_overseas_get_defaults_to_core_group(calls: _Recorder) -> None:
    await mcp_server.overseas_get()
    call = calls.calls[-1]
    assert call["method"] == "GET"
    assert call["path"] == "/api/v1/market/overseas"
    symbols = call["params"]["symbols"].split(",")
    assert set(symbols) == set(CORE_SECIDS)
    assert len(symbols) == len(CORE_SECIDS) == 7


async def test_overseas_get_passes_subset(calls: _Recorder) -> None:
    await mcp_server.overseas_get(symbols="HSI,100.NDX")
    assert calls.calls[-1]["params"] == {"symbols": "HSI,100.NDX"}


async def test_overseas_get_summary_covers_every_symbol(calls: _Recorder) -> None:
    calls.response = {
        "fact": {
            "count": 1,
            "items": [
                {
                    "symbol": "100.NDX",
                    "name": "纳指100",
                    "trade_date": "2026-11-23",
                    "close": "20300.000",
                    "pct_chg": 0.008,
                    "prev_close": "20138.000",
                    "as_of": "2026-11-24T05:00:00+08:00",
                    "is_final": True,
                    "stale": False,
                    "synced_at": "2026-11-23T23:24:22+08:00",
                    "source": "overseas_kline",
                },
                {
                    "symbol": "100.DJIA",
                    "name": "道琼斯",
                    "trade_date": "2026-11-23",
                    "close": "49643.820",
                    "pct_chg": 0.0311,
                    "prev_close": "48147.330",
                    "as_of": "2026-11-24T05:00:00+08:00",
                    "is_final": True,
                    "stale": False,
                    "synced_at": "2026-11-23T23:24:22+08:00",
                    "source": "overseas_kline",
                },
                {
                    "symbol": "100.FTSE",
                    "name": "英国富时100",
                    "trade_date": None,
                    "close": None,
                    "pct_chg": None,
                    "prev_close": None,
                    "as_of": None,
                    "is_final": False,
                    "stale": True,
                    "synced_at": None,
                    "source": None,
                },
            ],
            "gaps": ["100.FTSE: overseas_kline 无记录"],
        },
        "gap": None,
        "evidence": "stub",
        "as_of": "2026-11-24T05:00:00+08:00",
    }
    result = await mcp_server.overseas_get()
    summary = result["fact"]["summary"]
    assert "纳指100 +0.80%" in summary
    assert "道琼斯 +3.11%" in summary
    assert "英国富时100 无数据" in summary
    assert set(result) == {"fact", "gap", "evidence", "as_of"}


async def test_overseas_get_tool_description_states_units_and_gates() -> None:
    """工具描述是 agent 的 prompt：单位、收盘级、两个 gate 必须写在里面。"""
    tools = {tool.name: tool for tool in await mcp_server.server.list_tools()}
    description = tools["overseas_get"].description or ""
    assert "0.0203" in description  # ratio 示例
    assert "+2.03%" in description
    assert "日线" in description and "收盘" in description
    assert "竞价强度" in description and "gate" in description
