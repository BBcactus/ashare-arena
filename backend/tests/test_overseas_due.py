"""外盘日线「按各市场本地收盘各采一次」的判定单测（假端口 + 假仓储，不连库）。

背景（2026-12-04 反馈）：外盘原来统一在 16:20 采一次——恒指 16:00 收还能拿到，
日经 14:00 / 韩指 14:30 要等到 16:20 才入库，而欧美要北京次日 00:30 / 05:00 才收，
16:20 采到的永远是上一交易日。改成各市场收盘后各跑一次，每次只采「收盘时刻已过、
且最近一次入库早于该收盘时刻」的标的。
"""
from __future__ import annotations

from datetime import datetime

import pytest

from app.marketdata.application.sync_extras import SyncOverseasKline
from app.marketdata.domain.index_catalog import due_overseas_secids
from app.shared.kernel.time import CN_TZ

HK = ("100.HSI", "恒生指数")
JP = ("100.N225", "日经225")
US = ("100.DJIA", "道琼斯")
DE = ("100.GDAXI", "德国DAX")
ALL = (HK, JP, US, DE)


def _cn(m: int, d: int, h: int, mi: int = 0) -> datetime:
    return datetime(2026, m, d, h, mi, tzinfo=CN_TZ)


def _due(ingested: dict[str, datetime], now: datetime) -> list[str]:
    return [secid for secid, _ in due_overseas_secids(ALL, ingested, now)]


def test_never_ingested_is_due() -> None:
    assert _due({}, _cn(12, 4, 10)) == [HK[0], JP[0], US[0], DE[0]]


def test_hk_waits_for_its_own_close() -> None:
    """港股 16:00 收：10:00 已经不欠（昨天收盘后采过），15:59 还不该采，16:00 之后该采。"""
    fresh = {"100.HSI": _cn(12, 3, 16, 40)}
    assert "100.HSI" not in _due(fresh, _cn(12, 4, 15, 59))
    assert "100.HSI" not in _due(fresh, _cn(12, 4, 10))

    stale = {"100.HSI": _cn(12, 2, 16, 40)}
    assert "100.HSI" in _due(stale, _cn(12, 4, 10))


def test_asia_indices_due_right_after_their_close_not_at_1620() -> None:
    """日经 14:00 收：14:10 就该采，而不是等到 16:20；同一时刻港股还没收（不欠）。"""
    ingested = {
        "100.HSI": _cn(12, 3, 16, 40),  # 港股昨天收盘后采过（今天还没收）
        "100.N225": _cn(12, 3, 16, 40),  # 日经今天 14:00 已收
        "100.DJIA": _cn(12, 4, 5, 40),  # 美股今天 05:00 收盘后采过
        "100.GDAXI": _cn(12, 4, 0, 45),  # 德指今天 00:30 收盘后采过
    }
    due = _due(ingested, _cn(12, 4, 14, 10))
    assert due == ["100.N225"]


def test_us_due_next_morning_after_0500_close() -> None:
    """美股 16:00 ET = 北京次日 05:00：06:00 该采，04:00 还不该采（还没收盘）。"""
    ingested = {"100.DJIA": _cn(12, 3, 16, 40)}
    assert "100.DJIA" in _due(ingested, _cn(12, 4, 6))
    assert "100.DJIA" not in _due(ingested, _cn(12, 4, 4))

    fetched = {"100.DJIA": _cn(12, 4, 5, 40)}
    assert "100.DJIA" not in _due(fetched, _cn(12, 4, 6))


def test_europe_due_after_0030_close() -> None:
    ingested = {"100.GDAXI": _cn(12, 3, 16, 40)}
    assert "100.GDAXI" not in _due(ingested, _cn(12, 4, 0, 10))
    assert "100.GDAXI" in _due(ingested, _cn(12, 4, 0, 45))


class _Bar:
    def __init__(self, close: float) -> None:
        self.trade_date = "2026-12-04"
        self.open = self.high = self.low = self.close = close
        self.volume = 1
        self.amount = 1


class _Port:
    def __init__(self) -> None:
        self.requested: list[str] = []

    async def get_overseas_kline(self, secid: str, *, count: int = 520) -> list:
        self.requested.append(secid)
        return [_Bar(100.0), _Bar(101.0)]


class _Repo:
    def __init__(self, ingested: dict[str, datetime]) -> None:
        self._ingested = ingested
        self.commits = 0

    async def overseas_ingested_at(self) -> dict[str, datetime]:
        return self._ingested

    async def upsert_overseas_kline(self, secid, rows, *, ingested_at):
        return len(rows)

    async def commit(self) -> None:
        self.commits += 1


@pytest.mark.asyncio
async def test_only_due_fetches_only_stale_markets() -> None:
    port = _Port()
    repo = _Repo({"100.HSI": _cn(12, 3, 16, 40), "100.DJIA": _cn(12, 4, 5, 40)})

    result = await SyncOverseasKline(port, repo).execute(
        ALL, only_due=True, now=_cn(12, 4, 6)
    )

    # 港股/美股都已在各自收盘后采过；日经/德指从没采过 → 只有它俩
    assert port.requested == ["100.N225", "100.GDAXI"]
    assert result.ok


@pytest.mark.asyncio
async def test_only_due_with_nothing_due_does_not_hit_upstream() -> None:
    port = _Port()
    repo = _Repo(
        {
            "100.HSI": _cn(12, 4, 16, 40),
            "100.N225": _cn(12, 4, 14, 40),
            "100.DJIA": _cn(12, 4, 5, 40),
            "100.GDAXI": _cn(12, 4, 0, 45),
        }
    )

    result = await SyncOverseasKline(port, repo).execute(
        ALL, only_due=True, now=_cn(12, 4, 17)
    )

    assert port.requested == []
    assert result.fact["skipped"]
    assert repo.commits == 0


@pytest.mark.asyncio
async def test_full_mode_still_fetches_everything() -> None:
    """CLI 手动补历史走全量，不受 only_due 影响。"""
    port = _Port()
    repo = _Repo({secid: _cn(12, 4, 17) for secid, _ in ALL})

    await SyncOverseasKline(port, repo).execute(ALL)

    assert port.requested == [secid for secid, _ in ALL]
