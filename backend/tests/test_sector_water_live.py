"""盘中板块水位（item 270）：share 分母 / crowd 历史 / 新鲜度 / 读路径切换。

不连库、不联网，判定要盯住四件事：

1. **share 分母与收盘同口径**：同 kind 全部板块（含动态板块）成交额之和，不是全市场个股
   成交额总和、也不是只用静态板块——11-27 实测行业 0.9999、概念含动态 1.0311，只用静态
   概念板块会虚高 20%+；
2. **crowd 分母只用已收盘历史**：不足 5 日给 None + gap，不拿当天实时值凑；
3. **动态板块不给水位**（成分名单每天重算），但仍进分母；
4. **读路径只查库**：盘中 source=local + 那一拍的 as_of；`sector_daily` 当天已定格就切回收盘值。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta
from decimal import Decimal

import pytest

from app.marketdata.application.board_history import GetSectorWater
from app.marketdata.application.sector_flow_local import (
    GAP_WATER_DYNAMIC,
    GAP_WATER_HISTORY,
    WATER_HISTORY_DAYS,
    crowd_base,
    live_capture_usable,
    live_sector_water,
    share_crowd,
    share_ratio,
)
from app.shared.kernel.time import CN_TZ

DAY = date(2026, 11, 24)


def _at(hour: int, minute: int = 0, *, day: date = DAY) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=CN_TZ)


def _history(*shares: str) -> list[Decimal]:
    return [Decimal(value) for value in shares]


# ---------------------------------------------------------------- share 分母


def test_share_denominator_counts_every_board_of_the_kind() -> None:
    """分母 = 同 kind 全部板块之和：含动态板块，但排除别的 kind。"""
    fact = live_sector_water(
        amounts={
            "BK1": Decimal(300),  # 静态板块
            "BK2": Decimal(100),  # 静态板块
            "BK9": Decimal(600),  # 动态板块：进分母，但自己不给水位
            "BK7": Decimal(999),  # concept：别的 kind，完全不计
        },
        board_names={"BK1": "银行", "BK2": "证券", "BK9": "昨日连板", "BK7": "融资融券"},
        board_kinds={"BK1": "industry", "BK2": "industry", "BK9": "industry", "BK7": "concept"},
        history={},
        kind="industry",
    )

    assert fact["denominator"] == "1000"
    assert fact["board_count"] == 3
    assert fact["skipped_dynamic"] == 1
    shares = {row["board_code"]: row["share"] for row in fact["boards"]}
    # 300/1000 = 0.3，100/1000 = 0.1；若错用「全市场个股成交额」或漏算动态板块都会变
    assert shares == {"BK1": 0.3, "BK2": 0.1}
    assert [row["rank"] for row in fact["boards"]] == [1, 2]


def test_share_is_rounded_to_closing_precision() -> None:
    """精度与 `upsert_sector_daily` 一致（0.0001），早晚切换才不因精度跳变。"""
    fact = live_sector_water(
        amounts={"BK1": Decimal(1), "BK2": Decimal(2)},
        board_names={"BK1": "银行", "BK2": "证券"},
        board_kinds={"BK1": "industry", "BK2": "industry"},
        history={},
        kind="industry",
    )

    shares = {row["board_code"]: row["share"] for row in fact["boards"]}
    assert shares == {"BK2": 0.6667, "BK1": 0.3333}


def test_dynamic_board_gets_gap_not_a_number() -> None:
    fact = live_sector_water(
        amounts={"BK9": Decimal(600), "BK1": Decimal(400)},
        board_names={"BK9": "昨日连板", "BK1": "银行"},
        board_kinds={"BK9": "industry", "BK1": "industry"},
        history={},
        kind="industry",
    )

    dynamic = [row for row in fact["falling"] if row["board_code"] == "BK9"]
    assert len(dynamic) == 1
    assert dynamic[0]["gap"] == GAP_WATER_DYNAMIC
    assert dynamic[0]["share"] is None
    assert dynamic[0]["amount"] is None
    assert [row["board_code"] for row in fact["boards"]] == ["BK1"]


# ---------------------------------------------------------------- crowd


def test_crowd_uses_five_day_closing_mean() -> None:
    fact = live_sector_water(
        amounts={"BK1": Decimal(300), "BK2": Decimal(700)},
        board_names={"BK1": "银行", "BK2": "证券"},
        board_kinds={"BK1": "industry", "BK2": "industry"},
        history={"BK1": _history("0.2", "0.2", "0.2", "0.2", "0.2")},
        kind="industry",
    )

    bank = next(row for row in fact["boards"] if row["board_code"] == "BK1")
    assert bank["share"] == 0.3
    assert bank["crowd_base"] == 0.2
    assert bank["crowd"] == 1.5
    assert bank["crowd_days"] == 5
    assert "crowd_gap" not in bank

    sec = next(row for row in fact["boards"] if row["board_code"] == "BK2")
    assert sec["crowd"] is None
    assert sec["crowd_days"] == 0
    assert sec["crowd_gap"] == GAP_WATER_HISTORY


def test_crowd_is_null_when_history_shorter_than_five_days() -> None:
    """历史不足 5 日不编造：4 天均值当 5 日会系统性抬高 crowd。"""
    fact = live_sector_water(
        amounts={"BK1": Decimal(300), "BK2": Decimal(700)},
        board_names={"BK1": "银行", "BK2": "证券"},
        board_kinds={"BK1": "industry", "BK2": "industry"},
        history={"BK1": _history("0.2", "0.2", "0.2", "0.2")},
        kind="industry",
    )

    bank = next(row for row in fact["boards"] if row["board_code"] == "BK1")
    assert bank["crowd"] is None
    assert bank["crowd_base"] is None
    assert bank["crowd_days"] == 4
    assert bank["crowd_gap"] == GAP_WATER_HISTORY


def test_water_is_limited_but_reports_full_board_count() -> None:
    fact = live_sector_water(
        amounts={f"BK{i}": Decimal(i) for i in range(1, 21)},
        board_names={f"BK{i}": f"板块{i}" for i in range(1, 21)},
        board_kinds={f"BK{i}": "industry" for i in range(1, 21)},
        history={},
        kind="industry",
        limit=3,
    )

    assert fact["board_count"] == 20
    assert len(fact["boards"]) == 3
    assert fact["boards"][0]["board_code"] == "BK20"


# ---------------------------------------------------------------- 新鲜度


@pytest.mark.parametrize(
    ("captured", "now", "expected"),
    [
        (_at(10, 0), _at(10, 3), True),
        (_at(10, 0), _at(10, 6), False),  # 超过两拍（2 分钟一拍 → 4 分钟）
        (_at(11, 25), _at(12, 30), True),  # 午休沿用上午最后一拍
        (_at(11, 25), _at(12, 50), True),  # 90 分钟上限内
        (_at(11, 20), _at(13, 1), False),  # 跨过午休就该重新采
        (_at(14, 55), _at(15, 20), True),  # 收盘后到定格前沿用最后一拍
        (_at(14, 55), _at(15, 40), False),  # 超过快照 TTL
        (_at(10, 0), _at(10, 5, day=DAY + timedelta(days=1)), False),  # 跨日
        (_at(10, 10), _at(10, 0), False),  # 未来拍不认
        (None, _at(10, 0), False),
    ],
)
def test_live_capture_usable(captured: datetime | None, now: datetime, expected: bool) -> None:
    assert live_capture_usable(captured_at=captured, now=now) is expected


def test_water_history_days_is_five() -> None:
    assert WATER_HISTORY_DAYS == 5


# ---------------------------------------------------------------- 读路径


class _FakeRepo:
    def __init__(
        self,
        *,
        latest_daily: date | None = None,
        captured_at: datetime | None = None,
        closing: dict | None = None,
    ) -> None:
        self.latest_daily = latest_daily
        self.captured_at = captured_at
        self.closing = closing or {
            "kind": "industry",
            "trade_date": "2026-11-23",
            "boards": [
                {
                    "board_code": "BK1",
                    "board_name": "银行",
                    "share": 0.25,
                    "crowd": 1.2,
                    "rank": 1,
                }
            ],
        }
        self.sector_water_calls = 0
        self.history_calls = 0

    async def sector_daily_latest(self, *, kind: str) -> date | None:
        return self.latest_daily

    async def latest_sector_flow_capture(self, *, trade_date: date) -> datetime | None:
        return self.captured_at

    async def sector_live_board_amounts(self, *, captured_at: datetime) -> dict:
        return {
            "amounts": {"BK1": Decimal(300), "BK2": Decimal(700)},
            "names": {"BK1": "银行", "BK2": "证券"},
            "kinds": {"BK1": "industry", "BK2": "industry"},
        }

    async def sector_share_history(
        self, *, kind: str, before: date, days: int = 5
    ) -> dict[str, list[Decimal]]:
        self.history_calls += 1
        assert before == DAY  # 当天不能进 crowd 均值
        return {"BK1": _history("0.2", "0.2", "0.2", "0.2", "0.2")}

    async def sector_water(self, *, kind: str, limit: int) -> dict:
        self.sector_water_calls += 1
        return {**self.closing, "kind": kind}


@asynccontextmanager
async def _scope_of(repo: object):
    yield repo


def _tool(repo: object, *, now: datetime) -> GetSectorWater:
    return GetSectorWater(lambda: _scope_of(repo), clock=lambda: now)


async def test_water_reads_live_snapshot_intraday() -> None:
    repo = _FakeRepo(captured_at=_at(10, 5))
    result = await _tool(repo, now=_at(10, 6)).execute(kind="industry", limit=8)

    assert result.ok
    assert result.fact["source"] == "local"
    assert result.fact["data_source"] == "sector_flow_tick"
    assert result.fact["captured_at"] == _at(10, 5).isoformat()
    assert result.fact["trade_date"] == DAY.isoformat()
    assert result.as_of == _at(10, 5)
    assert repo.sector_water_calls == 0  # 有实时值就不读收盘表
    bank = next(row for row in result.fact["boards"] if row["board_code"] == "BK1")
    assert bank["share"] == 0.3
    assert bank["crowd"] == 1.5


async def test_water_falls_back_to_closing_when_capture_is_stale() -> None:
    repo = _FakeRepo(captured_at=_at(9, 35))
    result = await _tool(repo, now=_at(10, 30)).execute()

    assert result.ok
    assert result.fact["source"] == "sector_daily"
    assert result.fact["live_gap"] == "sector_water.live_unavailable"
    assert repo.sector_water_calls == 1
    assert repo.history_calls == 0


async def test_water_prefers_closing_once_today_is_ingested() -> None:
    """15:25 后 `sector_daily` 已有当天值 → 盘中值立刻让位，不留两套口径。"""
    repo = _FakeRepo(latest_daily=DAY, captured_at=_at(15, 3))
    result = await _tool(repo, now=_at(15, 30)).execute()

    assert result.ok
    assert result.fact["source"] == "sector_daily"
    assert "live_gap" not in result.fact
    assert result.as_of == datetime.combine(DAY, time(15, 25), tzinfo=CN_TZ)
    assert repo.history_calls == 0


async def test_water_missing_when_no_data_at_all() -> None:
    repo = _FakeRepo(latest_daily=None, captured_at=None, closing={"boards": []})
    result = await _tool(repo, now=_at(10, 0)).execute()

    assert result.ok is False
    assert result.gap == "sector_water.empty"


# ---------------------------------------------------------------------------
# 统一口径：crowd_base / share_crowd（全项目唯一实现，收盘/盘中/选股共用）
# ---------------------------------------------------------------------------


def test_crowd_base_requires_full_closing_window() -> None:
    """不足 5 个已收盘交易日给 None，不拿更短窗口凑数。"""
    assert crowd_base([]) is None
    assert crowd_base([Decimal("0.01")] * (WATER_HISTORY_DAYS - 1)) is None
    assert crowd_base([Decimal("0.01")] * WATER_HISTORY_DAYS) == Decimal("0.01")
    # 多给的天数被忽略：只取前 5 个（由近到远），不是全窗口均值
    assert crowd_base([Decimal("0.02")] * 5 + [Decimal(9)]) == Decimal("0.02")


def test_crowd_base_rejects_non_positive_denominator() -> None:
    """分母 <= 0 返回 None（除零不产生 inf）。"""
    assert crowd_base([Decimal(0)] * WATER_HISTORY_DAYS) is None
    assert crowd_base([Decimal("0.01")] * 4 + [Decimal("-0.05")]) is None


def test_share_crowd_matches_window_and_quantizes() -> None:
    """crowd = 当日 share / 前 5 个已收盘交易日均值，量化到 0.001。"""
    history = [Decimal("0.01")] * WATER_HISTORY_DAYS
    assert share_crowd(Decimal("0.02"), history) == Decimal("2.000")
    # 当日 share 缺失 → None（不编造）
    assert share_crowd(None, history) is None
    # 历史不足 → None
    assert share_crowd(Decimal("0.02"), [Decimal("0.01")] * 4) is None


def test_share_ratio_30_day_baseline() -> None:
    """板块自身水位用同一函数、window=30：25 天 0.002 + 5 天 0.01，当日 0.02 → 6.0。"""
    history = [Decimal("0.01")] * 5 + [Decimal("0.002")] * 25
    assert share_ratio(Decimal("0.02"), history, window=30) == Decimal("6.000")
    # 30 日窗口不足（只有 5 天已收盘）→ None，不拿更短窗口凑数
    assert share_ratio(Decimal("0.02"), [Decimal("0.01")] * 5, window=30) is None
    # crowd 是 window=5 的特例：同一份历史取前 5 天 → 2.0（与 6.0 不同窗，别混）
    assert share_crowd(Decimal("0.02"), history) == Decimal("2.000")
