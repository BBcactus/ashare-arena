"""板块全景用例：板块榜 / 资金池 / 板块详情（假仓储，不连库）。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal

import pytest

from app.marketdata.application.sector_view import (
    GetSectorBoard,
    GetSectorPool,
    GetSectorProfile,
)
from app.shared.kernel.errors import InvalidArgument, NotFound


class FakeRepo:
    def __init__(self) -> None:
        self.local_history = []
        self.boards = [
            {
                "board_code": "BK1036",
                "board_name": "半导体",
                "kind": "industry",
                "trade_date": date(2026, 11, 20),
                "amount": Decimal(32100000000),
                "share": 0.0546,
                "crowd": 1.143,
                "change_pct": Decimal("0.0212"),
                "turnover_pct": Decimal("0.018"),
                "up_count": 120,
                "down_count": 30,
                "main_net": Decimal(1500000000),
                "zt_count": 4,
                "rank": 2,
                "rank_pct": 0.9,
            },
            {
                "board_code": "BK0475",
                "board_name": "银行",
                "kind": "industry",
                "trade_date": date(2026, 11, 20),
                "amount": Decimal(9000000000),
                "share": 0.0153,
                "crowd": 0.88,
                "change_pct": Decimal("-0.0041"),
                "turnover_pct": Decimal("0.004"),
                "up_count": 8,
                "down_count": 30,
                "main_net": Decimal(-200000000),
                "zt_count": 0,
                "rank": 40,
                "rank_pct": 0.2,
            },
        ]
        self.pool = {
            "kind": "industry",
            "trade_date": date(2026, 11, 20),
            "inflow": [{"board_code": "BK1036", "main_net": Decimal(1500000000)}],
            "outflow": [{"board_code": "BK0475", "main_net": Decimal(-200000000)}],
        }

    async def sector_board_rows(self, *, kind: str = "industry", days: int = 6) -> dict:
        rows = [row for row in self.boards if row["kind"] == kind]
        return {"kind": kind, "trade_date": "2026-11-20", "boards": rows}

    async def sector_daily_latest(self, *, kind: str) -> date | None:
        # 假数据是历史日，盘中 live 路径不该触发；返回 None 让用例回退到日频读列。
        return None

    async def latest_sector_flow_capture(self, *, trade_date: date) -> None:
        return None

    async def sector_board_live_rows(
        self, *, kind: str = "industry", today: date, captured_at, days: int = 6
    ) -> dict:
        raise AssertionError("历史数据不应走盘中 live 路径")

    async def sector_pool_rows(self, *, kind: str = "industry", limit: int = 10) -> dict:
        return self.pool

    async def sector_profile_rows(self, board_code: str, *, days: int = 60) -> dict | None:
        if board_code != "BK1036":
            return None
        return {
            "board": {"board_code": "BK1036", "board_name": "半导体", "kind": "industry"},
            "history": [{"trade_date": "2026-11-20", "share": 0.0546}],
            "share_window": {"avg": 0.051, "last": 0.0546},
            "flow": [{"trade_date": "2026-11-20", "main_net": Decimal(1500000000)}],
        }

    async def sector_local_history_rows(self, board_code: str, *, days: int = 60) -> list[dict]:
        return self.local_history

    async def sector_member_rows(self, board_code: str, *, limit: int = 5000) -> list[dict]:
        return [
            {
                "code": "688981",
                "name": "中芯国际",
                "board_name": "半导体",
                "price": Decimal("88.50"),
                "change_pct": Decimal("0.0321"),
                "amount": Decimal(4560000000),
                "turnover_pct": Decimal("0.0150"),
                "trade_date": date(2026, 11, 20),
            }
        ]


def scope_factory(repo: FakeRepo):
    @asynccontextmanager
    async def scope():
        yield repo

    return scope


async def test_board_returns_ranked_rows_and_filters_by_pinyin() -> None:
    repo = FakeRepo()
    usecase = GetSectorBoard(scope_factory(repo))
    result = await usecase.execute(kind="industry")
    assert result.gap is None
    assert result.fact["count"] == 2
    assert result.fact["boards"][0]["board_name"] == "半导体"

    hit = await usecase.execute(kind="industry", q="bdt")
    assert [row["board_code"] for row in hit.fact["boards"]] == ["BK1036"]

    miss = await usecase.execute(kind="industry", q="zzz")
    assert miss.gap == "sector_board.empty"
    assert miss.fact is None


async def test_board_rejects_unknown_kind() -> None:
    with pytest.raises(InvalidArgument):
        await GetSectorBoard(scope_factory(FakeRepo())).execute(kind="sw1")


async def test_zt_sort_counts_zero_and_missing_and_refreshes_rank():
    repo = FakeRepo()
    repo.boards[0]["zt_count"] = 0
    repo.boards[1]["zt_count"] = 4
    repo.boards.append({**repo.boards[0], "board_code": "BK9999", "zt_count": None})
    result = await GetSectorBoard(scope_factory(repo)).execute(sort="zt")
    assert [row["board_code"] for row in result.fact["boards"]] == ["BK0475", "BK1036", "BK9999"]
    assert [row["rank"] for row in result.fact["boards"]] == [1, 2, 3]


@pytest.mark.parametrize("keyword", ["半导", "bdt", "bandaoti", "bk1036"])
async def test_board_fuzzy_search_accepts_partial_name_pinyin_and_code(keyword):
    result = await GetSectorBoard(scope_factory(FakeRepo())).execute(q=keyword)
    assert [row["board_code"] for row in result.fact["boards"]] == ["BK1036"]


class LiveFakeRepo(FakeRepo):
    """盘中：日频表只到昨天，今天走 sector_flow_tick 快照现算。"""

    def __init__(self) -> None:
        super().__init__()
        self.live_captured_at = None

    async def sector_daily_latest(self, *, kind: str) -> date | None:
        return date(2026, 12, 10)  # 昨天（今天还没收盘定格）

    async def latest_sector_flow_capture(self, *, trade_date: date):
        return self.live_captured_at

    async def sector_board_live_rows(
        self, *, kind: str = "industry", today: date, captured_at, days: int = 6
    ) -> dict:
        rows = [dict(row, trade_date=today) for row in self.boards]
        return {
            "kind": kind,
            "trade_date": today.isoformat(),
            "boards": rows,
            "coverage": {"total": len(rows), "quoted": len(rows), "missing": 0},
        }


async def test_board_intraday_uses_live_tick_snapshot() -> None:
    """盘中当天：数据日=今天、不 stale、as_of 是那一拍的采集时点。"""
    from datetime import datetime as _dt

    from app.shared.kernel.time import CN_TZ

    repo = LiveFakeRepo()
    now = _dt(2026, 12, 11, 10, 0, tzinfo=CN_TZ)
    repo.live_captured_at = _dt(2026, 12, 11, 9, 59, tzinfo=CN_TZ)
    result = await GetSectorBoard(scope_factory(repo)).execute(kind="industry", now=now)

    assert result.fact["trade_date"] == "2026-12-11"
    assert result.fact["stale"] is False
    assert result.fact["data_source"] == "sector_flow_tick"
    assert result.fact["source"] == "local"
    assert result.as_of == repo.live_captured_at
    assert not any("不是今天" in note for note in result.fact["notes"])


async def test_board_intraday_falls_back_when_snapshot_stale() -> None:
    """盘中快照过期（sector-flow-live 没跑）：回退到日频「同日」行并标 stale。"""
    from datetime import datetime as _dt

    from app.shared.kernel.time import CN_TZ

    repo = LiveFakeRepo()
    now = _dt(2026, 12, 11, 10, 0, tzinfo=CN_TZ)
    repo.live_captured_at = _dt(2026, 12, 11, 8, 0, tzinfo=CN_TZ)  # 2 小时前，过期
    result = await GetSectorBoard(scope_factory(repo)).execute(kind="industry", now=now)

    assert result.fact["trade_date"] == "2026-11-20"  # 走 sector_board_rows 的假数据
    assert result.fact["stale"] is True
    assert any("不是今天" in note for note in result.fact["notes"])


async def test_pool_returns_both_sides() -> None:
    result = await GetSectorPool(scope_factory(FakeRepo())).execute(kind="industry", limit=5)
    assert result.gap is None
    assert result.fact["inflow"][0]["board_code"] == "BK1036"
    assert result.fact["outflow"][0]["board_code"] == "BK0475"


async def test_profile_and_not_found() -> None:
    usecase = GetSectorProfile(scope_factory(FakeRepo()))
    result = await usecase.execute("BK1036", days=60)
    assert result.gap is None
    assert result.fact["board"]["board_name"] == "半导体"
    assert result.fact["members"][0]["code"] == "688981"
    # 成分页的行情列与成分列表接口同源（kline_daily 最新一根）
    assert result.fact["members"][0]["price"] == "88.50"
    assert result.fact["members"][0]["change_pct"] == "0.0321"
    # 换手率跟着成分行走（缺日线/股本时是 None，不填 0）
    assert result.fact["members"][0]["turnover_pct"] == "0.0150"
    assert result.fact["members"][0]["trade_date"] == "2026-11-20"
    assert result.fact["member_trade_date"] == "2026-11-20"
    assert result.fact["member_turnover_missing_count"] == 0
    assert result.fact["share_window"]["avg"] == 0.051

    with pytest.raises(NotFound):
        await usecase.execute("BK9999")


async def test_profile_local_history_fallback_never_splices_official_series():
    repo = FakeRepo()
    repo.local_history = [
        {"trade_date": "2026-11-19", "share": Decimal("0.03"), "source": "local_members_daily"},
        {"trade_date": "2026-11-20", "share": Decimal("0.04"), "source": "local_members_daily"},
    ]
    result = await GetSectorProfile(scope_factory(repo)).execute("BK1036")
    assert result.fact["history_source"] == "local_members_daily"
    assert len(result.fact["history"]) == 1
    assert result.fact["history"][0]["share"] == 0.0546
    assert result.fact["local_history"] == repo.local_history


async def test_profile_keeps_official_history_when_it_has_multiple_days():
    class Repo(FakeRepo):
        async def sector_profile_rows(self, board_code, *, days=60):
            payload = await super().sector_profile_rows(board_code, days=days)
            payload["history"].insert(0, {"trade_date": "2026-11-19", "share": 0.05})
            return payload
    repo = Repo()
    repo.local_history = [{"trade_date": "2026-11-19", "share": 0.03}, {"trade_date": "2026-11-20", "share": 0.04}]
    result = await GetSectorProfile(scope_factory(repo)).execute("BK1036")
    assert result.fact["history_source"] == "sector_daily"
