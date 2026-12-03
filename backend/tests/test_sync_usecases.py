"""落库用例单测（假端口 + 假仓储，不连库）。"""
from __future__ import annotations

from datetime import date

import pytest

from app.marketdata.application.sync import SyncSectorFlowHistory, SyncSectorMembers
from app.marketdata.domain.models import (
    SectorFlowPoint,
    SectorMember,
    StockThemeRow,
)
from app.shared.kernel.errors import DataUnavailable


class _SnapPort:
    def __init__(self, *, flow=None, members=None, fail_boards=()):
        self._flow = flow or []
        self._members = members or []
        self._fail = set(fail_boards)

    async def get_sector_flow_history(self, code, days=90):
        if code in self._fail:
            raise DataUnavailable(f"{code} boom")
        return self._flow

    async def get_sector_members(self, code):
        if code in self._fail:
            raise DataUnavailable(f"{code} boom")
        return self._members


class _Repo:
    def __init__(self, codes, latest=None):
        self._codes = codes
        self.latest = latest or {}
        self.flows: dict[str, int] = {}
        self.members: dict[str, list[str]] = {}
        self.commits = 0

    async def list_sector_codes(self, kind=None):
        return list(self._codes)

    async def list_sector_flow_latest(self):
        return dict(self.latest)

    async def upsert_sector_flow(self, board_code, points, *, ingested_at):
        self.flows[board_code] = len(points)
        return len(points)

    async def replace_sector_members(self, board_code, board_name, codes, *, ingested_at, source=None):
        self.members[board_code] = list(codes)
        return len(codes)

    async def commit(self):
        self.commits += 1


def _point(day: date) -> SectorFlowPoint:
    return SectorFlowPoint(
        trade_date=day,
        main_net=1,
        main_pct=0.01,
        small_net=0,
        mid_net=0,
        big_net=0,
        super_net=0,
        close=1,
        change_pct=0.01,
    )


@pytest.mark.asyncio
async def test_sector_flow_history_backfills_listed_boards():
    repo = _Repo(["BK0475", "BK0816"])
    port = _SnapPort(flow=[_point(date(2026, 11, 18)), _point(date(2026, 11, 19))])
    result = await SyncSectorFlowHistory(port, repo).execute()
    assert result.fact["boards"] == 2
    assert result.fact["rows"] == 4
    assert repo.commits == 1


@pytest.mark.asyncio
async def test_sector_flow_history_skips_boards_already_current():
    repo = _Repo(
        ["BK0475", "BK0816"],
        latest={"BK0475": date(2026, 11, 20), "BK0816": date(2026, 11, 19)},
    )
    port = _SnapPort(flow=[_point(date(2026, 11, 20))])
    result = await SyncSectorFlowHistory(port, repo).execute(trade_date=date(2026, 11, 20))
    assert result.fact["skipped"] == 1
    assert list(repo.flows) == ["BK0816"]


@pytest.mark.asyncio
async def test_sector_flow_history_all_current_makes_no_requests():
    repo = _Repo(
        ["BK0475"],
        latest={"BK0475": date(2026, 11, 20)},
    )
    port = _SnapPort(flow=[_point(date(2026, 11, 20))])
    result = await SyncSectorFlowHistory(port, repo).execute(trade_date=date(2026, 11, 20))
    assert result.fact["rows"] == 0
    assert result.fact["skipped"] == 1
    assert repo.flows == {}


@pytest.mark.asyncio
async def test_sector_flow_history_is_stale_against_target_date_not_local_max():
    """全库停在 11-20 时，11-23 必须重新采集——本地最大日期不能当「已最新」的基准。

    回归的是 2026-11-23 线上现象：所有板块本地最新都停在 11-20，旧逻辑取
    `max(latest)` 得到 11-20，把 1050 个板块全判成「已回填到最新」永久跳过，
    任务每天记 ok、页面永远 11-20。
    """
    repo = _Repo(
        ["BK0475", "BK0816"],
        latest={"BK0475": date(2026, 11, 20), "BK0816": date(2026, 11, 20)},
    )
    port = _SnapPort(flow=[_point(date(2026, 11, 20)), _point(date(2026, 11, 23))])
    result = await SyncSectorFlowHistory(port, repo).execute(trade_date=date(2026, 11, 23))
    assert result.fact["skipped"] == 0
    assert result.fact["trade_date"] == "2026-11-23"
    assert sorted(repo.flows) == ["BK0475", "BK0816"]


@pytest.mark.asyncio
async def test_sector_flow_history_weekend_target_falls_back_to_friday():
    """周末手动触发不发请求：目标交易日回退到周五，本地已到周五即全部跳过。"""
    repo = _Repo(["BK0475"], latest={"BK0475": date(2026, 11, 20)})
    port = _SnapPort(flow=[_point(date(2026, 11, 20))])
    result = await SyncSectorFlowHistory(port, repo).execute(trade_date=date(2026, 11, 21))
    assert result.fact["trade_date"] == "2026-11-20"
    assert result.fact["skipped"] == 1
    assert repo.flows == {}


@pytest.mark.asyncio
async def test_sector_flow_history_reports_gap_when_all_fail():
    repo = _Repo(["BK0475"])
    port = _SnapPort(fail_boards={"BK0475"})
    result = await SyncSectorFlowHistory(port, repo).execute()
    assert result.fact is None
    assert "BK0475" in result.gap
    assert repo.commits == 0


@pytest.mark.asyncio
async def test_sector_members_replaces_codes():
    repo = _Repo(["BK0475"])
    port = _SnapPort(
        members=[
            SectorMember(
                sector_code="BK0475", code="600000", name="浦发银行", price=10, change_pct=0.01, amount=1, turnover_pct=0.01
            ),
            SectorMember(
                sector_code="BK0475", code="600036", name="招商银行", price=20, change_pct=0.01, amount=1, turnover_pct=0.01
            ),
        ]
    )
    result = await SyncSectorMembers(port, repo).execute()
    assert result.fact["rows"] == 2
    assert repo.members["BK0475"] == ["600000", "600036"]


class _ThemePort:
    async def get_stock_themes(self, codes, concurrency=4):
        return {"600000": StockThemeRow(code="600000", name="浦发银行", themes=("银行",))}


class _ThemeRepo:
    def __init__(self):
        self.rebuilt: list[date] = []
        self.commits = 0

    async def upsert_stock_themes(self, trade_date, rows, *, ingested_at):
        return len(rows)

    async def rebuild_theme_daily(self, trade_date, *, ingested_at):
        self.rebuilt.append(trade_date)
        return 7

    async def commit(self):
        self.commits += 1


@pytest.mark.asyncio
async def test_stock_themes_rebuilds_daily_from_zt_pool_only():
    """题材榜必须按当日涨停池重算，不能拿三池并集数家数（曾出现 65 家 vs 实际 6 家）。"""
    from app.marketdata.application.sync_extras import SyncStockThemes

    repo = _ThemeRepo()
    result = await SyncStockThemes(_ThemePort(), repo).execute(
        ["600000"], trade_date=date(2026, 11, 19)
    )
    assert result.gap is None
    assert repo.rebuilt == [date(2026, 11, 19)]
    assert result.fact["themes"] == 7
    assert repo.commits == 1
