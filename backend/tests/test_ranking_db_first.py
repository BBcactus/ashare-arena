"""排行读库（item 172）：盘后读库 / 盘中走实时 / 换手率在库内算，三条都要钉住。

这片的验收点就是「读路径不再打上游」，所以测试直接盯调用次数：定格时段里 `live` 一次都不能被调到。
"""
from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.marketdata.application.get_ranking import GetRanking
from app.marketdata.domain.models import RankingItem, RankingPage
from app.marketdata.infrastructure.db_ranking import (
    DB_EVIDENCE,
    DbRankingAdapter,
    LockedFirstRanking,
)
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ, combine_cn

TRADE_DATE = date(2026, 11, 24)


def _at(hh: int, mm: int) -> datetime:
    return datetime(2026, 11, 24, hh, mm, tzinfo=CN_TZ)


# ------------------------------------------------------------------ 读库适配器
class _Result:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows

    def all(self) -> list[SimpleNamespace]:
        return self._rows


class _Session:
    """只回答适配器问的两个问题：最新交易日、当日截面行数，然后给一批行。"""

    def __init__(
        self,
        *,
        latest: date | None,
        total: int | None = None,
        rows: list[SimpleNamespace] | None = None,
    ) -> None:
        self._scalars = [latest, total]
        self._rows = rows or []
        self.statements: list[object] = []

    async def scalar(self, stmt):
        self.statements.append(stmt)
        return self._scalars.pop(0)

    async def execute(self, stmt):
        self.statements.append(stmt)
        return _Result(self._rows)


class _Scope:
    def __init__(self, session: _Session) -> None:
        self._session = session

    def __call__(self) -> _Scope:
        return self

    async def __aenter__(self) -> _Session:
        return self._session

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _row(**overrides) -> SimpleNamespace:
    base = {
        "code": "000001",
        "name": "平安银行",
        "close": Decimal("12.300"),
        "change_pct": Decimal("0.0123"),
        "volume": 12_345_600,  # 股
        "amount": Decimal("1512345678.00"),
        "float_shares": 823_040_000,
        "ingested_at": datetime(2026, 11, 24, 15, 12, tzinfo=CN_TZ),
    }
    return SimpleNamespace(**{**base, **overrides})


async def test_db_ranking_computes_turnover_from_volume_and_float_shares() -> None:
    adapter = DbRankingAdapter(_Scope(_Session(latest=TRADE_DATE, total=1, rows=[_row()])))

    page = await adapter.get_ranking_page(sort="turnover_rate", page=1, page_size=20)

    assert page.total == 1
    item = page.items[0]
    assert item.source == "db"
    assert item.turnover_rate == Decimal("0.0150")  # 1234.56 万股 / 8.23 亿股
    assert item.volume == 12_345_600
    # 事实时点 = max(当日收盘 15:00, 入库时刻)：这条 15:12 入库，所以用入库时刻
    assert item.as_of == combine_cn(TRADE_DATE, time(15, 12))


async def test_db_ranking_as_of_is_close_time_when_ingested_before_close() -> None:
    row = _row(ingested_at=datetime(2026, 11, 24, 14, 58, tzinfo=CN_TZ))
    adapter = DbRankingAdapter(_Scope(_Session(latest=TRADE_DATE, total=1, rows=[row])))

    page = await adapter.get_ranking_page()

    assert page.items[0].as_of == combine_cn(TRADE_DATE, time(15, 0))


async def test_db_ranking_leaves_turnover_null_when_float_shares_missing() -> None:
    adapter = DbRankingAdapter(
        _Scope(_Session(latest=TRADE_DATE, total=1, rows=[_row(float_shares=None)]))
    )

    page = await adapter.get_ranking_page()

    # 缺分母 → None（前端显示「—」），不是 0
    assert page.items[0].turnover_rate is None


async def test_db_ranking_reports_gap_when_no_kline_at_all() -> None:
    adapter = DbRankingAdapter(_Scope(_Session(latest=None)))

    with pytest.raises(DataUnavailable, match="还没有日线"):
        await adapter.get_ranking_page()


async def test_db_ranking_reports_gap_when_day_has_no_rows() -> None:
    adapter = DbRankingAdapter(_Scope(_Session(latest=TRADE_DATE, total=0)))

    with pytest.raises(DataUnavailable, match="日线截面"):
        await adapter.get_ranking_page()


# --------------------------------------------------------------- 定格择时
class _FakePort:
    def __init__(self, tag: str, *, boom: bool = False) -> None:
        self.source_note = tag
        self.calls: list[str] = []
        self._boom = boom

    async def get_ranking_page(self, **kwargs) -> RankingPage:
        self.calls.append("page")
        if self._boom:
            raise DataUnavailable(f"{self.source_note} 库里没有")
        return RankingPage(items=[], total=0)

    async def get_ranking(self, **kwargs) -> list[RankingItem]:
        self.calls.append("count")
        return []


async def test_locked_first_ranking_reads_db_after_close() -> None:
    db, live = _FakePort(DB_EVIDENCE), _FakePort("upstream")
    port = LockedFirstRanking(db, live, clock=lambda: _at(15, 40))

    await port.get_ranking_page(page=1, page_size=20)

    assert db.calls == ["page"]
    assert live.calls == []  # 定格后一次都不打上游
    assert port.source_note == DB_EVIDENCE


async def test_locked_first_ranking_reads_live_before_close() -> None:
    db, live = _FakePort(DB_EVIDENCE), _FakePort("upstream")
    port = LockedFirstRanking(db, live, clock=lambda: _at(10, 30))

    await port.get_ranking_page(page=1, page_size=20)

    assert db.calls == []
    assert live.calls == ["page"]
    assert port.source_note == "upstream"


async def test_locked_first_ranking_falls_back_when_db_empty() -> None:
    """库空仍允许回源：首次部署当日日线还没采，宁可慢一次也别给空列表。"""
    db, live = _FakePort(DB_EVIDENCE, boom=True), _FakePort("upstream")
    port = LockedFirstRanking(db, live, clock=lambda: _at(15, 40))

    await port.get_ranking_page(page=1, page_size=20)

    assert db.calls == ["page"]
    assert live.calls == ["page"]


# ------------------------------------------------------- 用例的证据口径
async def test_get_ranking_evidence_follows_port() -> None:
    items = [
        RankingItem(
            code="000001",
            name="平安银行",
            price=Decimal("12.300"),
            change_pct=Decimal("0.0123"),
            volume=12_345_600,
            amount=Decimal("1512345678.00"),
            turnover_rate=Decimal("0.0150"),
            as_of=combine_cn(TRADE_DATE, time(15, 0)),
            ingested_at=combine_cn(TRADE_DATE, time(15, 12)),
            source="db",
        )
    ]
    port = _FakePort(DB_EVIDENCE)
    port.get_ranking_page = lambda **kwargs: _page(items)  # type: ignore[method-assign]

    result = await GetRanking(port).execute(page=1, page_size=20)

    assert result.evidence == DB_EVIDENCE
    assert result.fact["items"][0]["source"] == "db"
    assert result.fact["items"][0]["turnover_rate"] == "0.0150"


async def test_get_ranking_without_source_note_reports_upstream() -> None:
    class _Plain:
        async def get_ranking_page(self, **kwargs) -> RankingPage:
            return await _FakePort("x").get_ranking_page(**kwargs)

        async def get_ranking(self, **kwargs) -> list[RankingItem]:
            return []

    result = await GetRanking(_Plain()).execute(page=1, page_size=20)

    assert result.evidence is not None and "clist" in result.evidence


async def _page(items: list[RankingItem]) -> RankingPage:
    return RankingPage(items=items, total=len(items))
