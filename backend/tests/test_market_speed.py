"""行情观测补齐的纯内存单测：五档结构、单票竞价、个股/板块涨速。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal

from app.marketdata.application.board_history import GetAuction
from app.marketdata.application.get_speed import GetSectorSpeed, GetStockSpeed
from app.marketdata.domain.models import Depth, DepthLevel, MinuteBar
from app.shared.kernel.time import combine_cn, now_cn, trade_date_of

_TODAY = trade_date_of(now_cn())


def _bar(moment: datetime, close: str, *, klt: int = 1) -> MinuteBar:
    price = Decimal(close)
    return MinuteBar(
        bar_time=moment,
        open=price,
        high=price,
        low=price,
        close=price,
        volume=100,
        amount=None,
        klt=klt,
    )


class _MinutePort:
    def __init__(self, bars: list[MinuteBar]) -> None:
        self.bars = bars
        self.calls: list[dict] = []

    async def get_minute_bars(self, code: str, *, klt: int = 5, count: int = 240):
        self.calls.append({"code": code, "klt": klt, "count": count})
        return list(self.bars)


def test_depth_payload_has_five_bids_and_asks():
    moment = combine_cn(_TODAY, datetime.min.time())
    depth = Depth(
        code="600000",
        bids=tuple(
            DepthLevel(price=Decimal(f"10.0{i}"), qty=100 * i) for i in range(5, 0, -1)
        ),
        asks=tuple(DepthLevel(price=Decimal(f"10.1{i}"), qty=100 * i) for i in range(1, 6)),
        ts=moment,
        ingested_at=moment,
    )
    payload = depth.to_payload()
    assert payload["code"] == "600000"
    assert [level["price"] for level in payload["bids"]] == [
        "10.05",
        "10.04",
        "10.03",
        "10.02",
        "10.01",
    ]
    assert [level["qty"] for level in payload["asks"]] == [100, 200, 300, 400, 500]
    assert set(payload["bids"][0]) == {"price", "qty"}
    assert payload["source"] == "tencent"


def test_stock_speed_slope_and_actual_window():
    start = combine_cn(_TODAY, datetime.min.time()).replace(hour=9, minute=30)
    port = _MinutePort(
        [
            _bar(start, "10.00"),
            _bar(start + timedelta(minutes=1), "10.05"),
            _bar(start + timedelta(minutes=2), "10.10"),
        ]
    )
    result = asyncio.run(GetStockSpeed(port).execute("600000", window_seconds=60))
    assert result.fact is not None
    assert result.fact["speed_pct"] == "0.004975"
    assert result.fact["speed_per_min_pct"] == "0.004975"
    assert result.fact["window_seconds"] == 60
    assert result.fact["base_price"] == "10.05"
    assert result.gap is None
    assert port.calls[0]["klt"] == 1


def test_stock_speed_window_uses_older_bar_when_gap():
    """停牌/缺口时基准取「不晚于 t-window 的最后一根」，实际窗口要如实回报。"""
    start = combine_cn(_TODAY, datetime.min.time()).replace(hour=9, minute=30)
    port = _MinutePort(
        [
            _bar(start, "10.00"),
            _bar(start + timedelta(minutes=5), "10.50"),
        ]
    )
    result = asyncio.run(GetStockSpeed(port).execute("600000", window_seconds=60))
    assert result.fact is not None
    assert result.fact["base_price"] == "10.00"
    assert result.fact["window_seconds"] == 300
    assert result.fact["speed_pct"] == "0.05"


def test_stock_speed_marks_missing_and_short_window():
    short = _MinutePort([_bar(combine_cn(_TODAY, datetime.min.time()), "10.00")])
    result = asyncio.run(GetStockSpeed(short).execute("600000"))
    assert result.fact is None
    assert result.gap is not None and result.gap.startswith("speed.no_data")

    empty = _MinutePort([])
    result = asyncio.run(GetStockSpeed(empty).execute("600000"))
    assert result.fact is None
    assert result.gap is not None and result.gap.startswith("speed.no_data")


def test_stock_speed_marks_stale_day_but_keeps_fact():
    yesterday = _TODAY - timedelta(days=1)
    start = combine_cn(yesterday, datetime.min.time()).replace(hour=14, minute=59)
    port = _MinutePort([_bar(start, "10.00"), _bar(start + timedelta(minutes=1), "10.02")])
    result = asyncio.run(GetStockSpeed(port).execute("600000", window_seconds=60))
    assert result.fact is not None
    assert result.gap is not None and result.gap.startswith("speed.stale")


class _SectorRepo:
    def __init__(
        self,
        *,
        names: dict[str, str],
        latest: datetime | None,
        base: datetime | None,
        levels: dict[datetime, dict],
    ) -> None:
        self.names = names
        self.latest = latest
        self.base = base
        self.levels = levels
        self.calls: list[str] = []

    async def sector_names_kinds(self):
        self.calls.append("names")
        return self.names, {code: "industry" for code in self.names}

    async def latest_sector_flow_capture(self, *, trade_date):
        self.calls.append("latest")
        return self.latest

    async def sector_flow_capture_at_or_before(self, *, trade_date, at_or_before):
        self.calls.append("base")
        return self.base

    async def sector_tick_level(self, *, board_code, captured_at):
        self.calls.append("level")
        return self.levels[captured_at]


def _scope(repo):
    @asynccontextmanager
    async def _cm():
        yield repo

    return _cm


def test_sector_speed_difference_of_mean_change():
    latest = now_cn().replace(microsecond=0)
    base = latest - timedelta(seconds=120)
    repo = _SectorRepo(
        names={"BK0475": "半导体"},
        latest=latest,
        base=base,
        levels={
            base: {"change_pct": Decimal("0.01"), "member_count": 50, "amount": Decimal(1)},
            latest: {"change_pct": Decimal("0.015"), "member_count": 50, "amount": Decimal(2)},
        },
    )
    result = asyncio.run(GetSectorSpeed(_scope(repo)).execute("bk0475", window_seconds=120))
    assert result.fact is not None
    assert result.fact["code"] == "BK0475"
    assert result.fact["name"] == "半导体"
    assert result.fact["change_pct"] == "0.015"
    assert result.fact["base_change_pct"] == "0.01"
    assert result.fact["speed_pct"] == "0.005"
    assert result.fact["window_seconds"] == 120
    assert result.fact["member_count"] == 50


def test_sector_speed_marks_not_found_dynamic_and_stale():
    missing = _SectorRepo(names={}, latest=None, base=None, levels={})
    result = asyncio.run(GetSectorSpeed(_scope(missing)).execute("BK0001"))
    assert result.fact is None and result.gap is not None
    assert result.gap.startswith("sector.not_found")

    dynamic = _SectorRepo(names={"BK9999": "昨日连板"}, latest=None, base=None, levels={})
    result = asyncio.run(GetSectorSpeed(_scope(dynamic)).execute("BK9999"))
    assert result.fact is None and result.gap is not None
    assert result.gap.startswith("sector_speed.dynamic_members")

    stale = _SectorRepo(
        names={"BK0475": "半导体"},
        latest=now_cn() - timedelta(hours=3),
        base=None,
        levels={},
    )
    result = asyncio.run(GetSectorSpeed(_scope(stale)).execute("BK0475"))
    assert result.fact is None and result.gap is not None
    assert result.gap.startswith("sector_speed.stale")


def _auction_row(code: str = "600000") -> dict:
    return {
        "code": code,
        "auction_price": Decimal("10.50"),
        "prev_close": Decimal("10.00"),
        "change_pct": Decimal("0.05"),
        "limit_up": Decimal("11.00"),
        "is_limit": False,
        "auction_volume": 1000,
        "auction_amount": Decimal(10500),
        "match_ratio": Decimal("0.01"),
        "captured_at": combine_cn(_TODAY, datetime.min.time()).replace(hour=9, minute=25),
    }


class _AuctionRepo:
    def __init__(self, *, rows: list[dict], trade_date: date | None = _TODAY) -> None:
        self.rows = rows
        self.trade_date = trade_date
        self.single_calls: list[dict] = []
        self.top_calls = 0

    async def auction_top(self, *, trade_date, limit, offset):
        self.top_calls += 1
        return {"trade_date": self.trade_date, "total": len(self.rows), "rows": self.rows}

    async def auction_one(self, *, code, trade_date):
        self.single_calls.append({"code": code, "trade_date": trade_date})
        return {"trade_date": self.trade_date, "total": len(self.rows), "rows": self.rows}


def test_auction_single_hit_reads_db_and_skips_list_path():
    repo = _AuctionRepo(rows=[_auction_row()])
    result = asyncio.run(GetAuction(_scope(repo)).execute(code="600000"))
    assert result.fact is not None
    assert result.fact["code"] == "600000"
    assert len(result.fact["rows"]) == 1
    assert result.fact["pagination"]["total"] == 1
    assert "窗口外" in (result.evidence or "")
    # 单票路径只查 auction_one，不依赖 09:25–09:31 的列表采集窗口
    assert repo.top_calls == 0
    assert repo.single_calls == [{"code": "600000", "trade_date": None}]


def test_auction_single_miss_returns_gap_not_error():
    repo = _AuctionRepo(rows=[])
    result = asyncio.run(GetAuction(_scope(repo)).execute(code="600000"))
    assert result.fact is None
    assert result.gap is not None and result.gap.startswith("auction.empty:600000")
    assert "600000" in result.evidence
