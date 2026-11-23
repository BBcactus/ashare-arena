"""DB-first 读路径（item 117）：定格后只读库、库空报缺口、别把缺库当上游故障。

三个契约点：
1. `locked_first` 的三条分支（未定格走实时 / 定型+库空报缺口 / 结构上不覆盖才回源）；
2. 池子定型后库空不回源（`LockedFirstSnapshot`）——覆盖涨停/炸板/跌停/强势/龙虎榜全套；
3. 板块资金流库空时**不降级到新浪**（换源补不出当天主力净流入，只会把缺库说成能用）。
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from app.marketdata.application.get_snapshot import GetSectorFlow, GetSectorFlowHistory
from app.marketdata.domain.models import SectorFlow, SectorFlowPoint
from app.marketdata.infrastructure.db_first import locked_first
from app.marketdata.infrastructure.db_snapshot import LockedFirstSnapshot, LockedFirstZtReasons
from app.shared.kernel.errors import DataUnavailable, LocalDataMissing
from app.shared.kernel.time import CN_TZ

TODAY = date(2026, 11, 23)


async def test_locked_first_reads_live_when_not_locked() -> None:
    called: list[str] = []

    async def read_db() -> str:
        called.append("db")
        return "db"

    async def read_live() -> str:
        called.append("live")
        return "live"

    assert await locked_first(locked=False, label="x", read_db=read_db, read_live=read_live) == "live"
    assert called == ["live"]


async def test_locked_first_reports_gap_without_upstream() -> None:
    called: list[str] = []

    async def read_db() -> str:
        called.append("db")
        raise DataUnavailable("本地库没有 2026-11-21 涨停池")

    async def read_live() -> str:
        called.append("live")
        return "live"

    with pytest.raises(LocalDataMissing, match="本地库没有 2026-11-21 涨停池"):
        await locked_first(locked=True, label="涨停池", read_db=read_db, read_live=read_live)
    assert called == ["db"]


async def test_locked_first_falls_back_only_when_explicitly_allowed() -> None:
    async def read_db() -> str:
        raise DataUnavailable("库里没有")

    async def read_live() -> str:
        return "live"

    result = await locked_first(
        locked=True,
        label="K 线",
        read_db=read_db,
        read_live=read_live,
        fallback_when_empty=True,
    )
    assert result == "live"


class _EmptyDb:
    async def get_zt_pool(self, trade_date: date | None = None):
        raise DataUnavailable("本地库没有涨停池")

    async def get_zb_pool(self, trade_date: date | None = None):
        raise DataUnavailable("本地库没有炸板池")

    async def get_dt_pool(self, trade_date: date | None = None):
        raise DataUnavailable("本地库没有跌停池")

    async def get_sprint_pool(self, trade_date: date | None = None):
        raise DataUnavailable("本地库没有强势股池")

    async def get_lhb_detail(self, trade_date: date | None = None, **kwargs):
        raise DataUnavailable("本地库没有龙虎榜明细")

    async def get_dragon_tiger(self, trade_date: date | None = None):
        raise DataUnavailable("本地库没有龙虎榜")

    async def get_sector_flow(self, kind: str = "industry", **kwargs):
        raise DataUnavailable("本地库没有板块资金流")

    async def get_zt_reasons(self, trade_date: date | None = None):
        raise DataUnavailable("本地库没有涨停原因")


class _CountingLive:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name: str):
        async def _call(*args, **kwargs):
            self.calls.append(name)
            return []

        return _call


@pytest.mark.parametrize(
    "method",
    [
        "get_zt_pool",
        "get_zb_pool",
        "get_dt_pool",
        "get_sprint_pool",
        "get_lhb_detail",
        "get_dragon_tiger",
        "get_sector_flow",
    ],
)
async def test_pool_reads_never_hit_upstream_after_lock(method: str) -> None:
    """历史日（已定格）库空 → 缺口，live 一次都不许调（轮询下回源就是持续重试）。"""
    live = _CountingLive()
    port = LockedFirstSnapshot(_EmptyDb(), live)  # type: ignore[arg-type]

    if method == "get_sector_flow":
        # 板块资金流没有 trade_date 参数，定格判定读的是「现在」——注入 15:30 之后，
        # 不再依赖跑测试的墙上时间（否则 15:30 前跑必红）。
        call = port.get_sector_flow(now=_flow_moment(15, 30))
    else:
        call = getattr(port, method)(date(2026, 11, 20))

    with pytest.raises(LocalDataMissing):
        await call

    assert live.calls == []


def _flow_moment(hour: int, minute: int) -> datetime:
    return datetime(2026, 11, 20, hour, minute, tzinfo=CN_TZ)


async def test_sector_flow_reads_live_before_lock() -> None:
    """15:30 前库里还不是终值：走实时源（库空也不影响这次读）。"""
    live = _CountingLive()
    port = LockedFirstSnapshot(_EmptyDb(), live)  # type: ignore[arg-type]

    assert await port.get_sector_flow(now=_flow_moment(15, 29)) == []

    assert live.calls == ["get_sector_flow"]


async def test_sector_flow_reads_db_after_lock() -> None:
    """15:30 起只读库：库空报缺口，不回源（与池子同一口径）。"""
    live = _CountingLive()
    port = LockedFirstSnapshot(_EmptyDb(), live)  # type: ignore[arg-type]

    with pytest.raises(LocalDataMissing):
        await port.get_sector_flow(now=_flow_moment(15, 30))

    assert live.calls == []


async def test_zt_reasons_read_db_after_close() -> None:
    live = _CountingLive()
    port = LockedFirstZtReasons(_EmptyDb(), live)  # type: ignore[arg-type]

    with pytest.raises(LocalDataMissing, match="涨停原因"):
        await port.get_zt_reasons(date(2026, 11, 20))

    assert live.calls == []


class _FlowPort:
    """库读适配器替身：只验用例层的 evidence / as_of 口径。"""

    def __init__(self, points: list[SectorFlowPoint], error: Exception | None = None) -> None:
        self.points = points
        self.error = error

    async def get_sector_flow_history(self, sector_code: str, days: int = 90):
        if self.error:
            raise self.error
        return self.points

    async def get_sector_flow(self, kind: str = "industry"):
        if self.error:
            raise self.error
        return []


def _point(day: date) -> SectorFlowPoint:
    return SectorFlowPoint(
        trade_date=day,
        main_net=Decimal(12345678),
        main_pct=Decimal("0.0123"),
        small_net=Decimal(-1),
        mid_net=Decimal(-2),
        big_net=Decimal(3),
        super_net=Decimal(4),
        close=Decimal("1234.56"),
        change_pct=Decimal("0.0089"),
        source="db",
    )


async def test_flow_history_reports_db_source_and_point_as_of() -> None:
    day = date(2026, 11, 21)
    result = await GetSectorFlowHistory(_FlowPort([_point(day)])).execute("BK0473")

    assert result.ok
    assert result.fact["count"] == 1
    assert result.fact["points"][0]["source"] == "db"
    assert result.evidence is not None and "本地" in result.evidence
    # 读库时数据时点是最后一根日线 15:00，不是「现在」
    assert result.as_of == datetime(2026, 11, 21, 15, 0, tzinfo=CN_TZ)


async def test_flow_history_missing_db_day_is_gap() -> None:
    result = await GetSectorFlowHistory(
        _FlowPort([], error=DataUnavailable("本地库没有 BK0473 的板块资金流历史"))
    ).execute("BK0473")

    assert not result.ok
    assert "板块资金流历史" in (result.gap or "")


class _SinaFallback:
    def __init__(self) -> None:
        self.calls = 0

    async def get_sector_flow(self, kind: str = "industry") -> list[SectorFlow]:
        self.calls += 1
        return []


async def test_sector_flow_local_gap_does_not_fall_back_to_sina() -> None:
    """盘后库空：新浪没有主力净流入字段，换源只会把「库缺一天」伪装成可用。"""
    fallback = _SinaFallback()
    port = _FlowPort(
        [],
        error=LocalDataMissing("本地库没有 2026-11-20 板块资金流（等采集补齐）"),
    )

    result = await GetSectorFlow(port, fallback=fallback).execute("industry")  # type: ignore[arg-type]

    assert not result.ok
    assert fallback.calls == 0
    assert "板块资金流" in (result.gap or "")
