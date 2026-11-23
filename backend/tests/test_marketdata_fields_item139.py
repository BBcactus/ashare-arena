"""item 139 字段修复回归：板块涨跌停家数不再冒充、龙虎榜列表带机构席位。

两处缺陷都是「字段给的是假数 / 假空」，这里各钉住一个可复现的口径：

- 板块资金流：东财 clist 只有 f104/f105/f106（涨/跌/平家数），没有板块涨停家数；
  `level.limit_up_count/limit_down_count` 必须恒为 None，`up_count` 不再缺值写 0；
- 龙虎榜：`lhb_seat` 有席位，列表读路径必须把 `seat_type=inst` 的席位名称透出来；
  空数组只表示「该榜单买/卖五席没有机构专用」，不是「没采集」。
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

from app.marketdata.application.get_snapshot import GetDragonTiger, GetSectorFlow
from app.marketdata.domain.models import DragonTiger, SectorFlow
from app.marketdata.infrastructure.db_snapshot import _inst_seat_names
from app.marketdata.infrastructure.eastmoney import parse_sector_flow_row
from app.shared.kernel.time import CN_TZ

AS_OF = datetime(2026, 11, 23, 15, 0, tzinfo=CN_TZ)
INGESTED = datetime(2026, 11, 23, 7, 5, tzinfo=CN_TZ)


# ------------------------------------------------------------ 板块资金流字段


def test_eastmoney_sector_flow_limit_counts_are_never_up_count_aliases() -> None:
    """电子 476 家上涨 ≠ 476 家涨停：limit 两键固定 None，f104/f105 只写涨跌家数。"""
    row = {"f12": "BK1201", "f14": "电子", "f2": 4210.5, "f3": 3.83, "f6": 1234, "f8": 2.1,
           "f62": 987654321, "f104": 476, "f105": 42, "f106": 5, "f184": 3.5}
    flow = parse_sector_flow_row(row, kind="industry", as_of=AS_OF, ingested_at=INGESTED)

    assert flow.up_count == 476
    assert flow.down_count == 42
    assert flow.level["limit_up_count"] is None
    assert flow.level["limit_down_count"] is None


def test_eastmoney_sector_flow_missing_counts_stay_none_not_zero() -> None:
    """f104/f105 缺失时是 None（没采到），不能写成「0 家上涨」。"""
    flow = parse_sector_flow_row(
        {"f12": "BK0475", "f14": "银行", "f3": -0.21},
        kind="industry",
        as_of=AS_OF,
        ingested_at=INGESTED,
    )

    assert flow.up_count is None
    assert flow.down_count is None


class _FlowPort:
    def __init__(self, flows: list[SectorFlow]) -> None:
        self.flows = flows

    async def get_sector_flow(self, kind: str = "industry") -> list[SectorFlow]:
        return self.flows


async def test_sector_flow_fact_declares_limit_count_gap() -> None:
    """fact.gap_fields 必须说清「上游没有板块涨停家数」，别让 agent 当 bug 追。"""
    flows = [
        SectorFlow(
            sector_code="BK0475",
            sector_name="银行",
            net_inflow=Decimal(1),
            level={"limit_up_count": None, "limit_down_count": None, "trade_date": "2026-11-23"},
            as_of=AS_OF,
            source="db",
            up_count=15,
            down_count=23,
            flow_trade_date=date(2026, 11, 23),
        )
    ]
    result = await GetSectorFlow(_FlowPort(flows)).execute("industry")

    assert result.fact is not None
    assert any("limit_up_count" in item and "上游不提供" in item for item in result.fact["gap_fields"])
    assert result.fact["sectors"][0]["up_count"] == 15


async def test_sector_flow_db_null_counts_are_not_rendered_as_zero() -> None:
    """库里没采家数（历史行）→ payload 是 null，并由 notes 说明。"""
    flows = [
        SectorFlow(
            sector_code="BK0475",
            sector_name="银行",
            net_inflow=Decimal(1),
            level={"trade_date": "2026-11-23"},
            as_of=AS_OF,
            source="db",
            up_count=None,
            down_count=None,
            flow_trade_date=date(2026, 11, 23),
        )
    ]
    result = await GetSectorFlow(_FlowPort(flows)).execute("industry")

    row = result.fact["sectors"][0]
    assert row["up_count"] is None
    assert row["down_count"] is None
    assert any("不是 0" in note for note in result.fact["notes"])


# ------------------------------------------------------------ 龙虎榜席位


def _seat(code: str, trade_id: str, side: str, rank: int, name: str, seat_type: str):
    return SimpleNamespace(
        code=code, trade_id=trade_id, side=side, rank=rank, seat_name=name, seat_type=seat_type
    )


def test_inst_seat_names_groups_by_trade_and_side() -> None:
    seats = [
        _seat("002086", "1", "buy", 1, "机构专用", "inst"),
        _seat("002086", "1", "buy", 2, "机构专用", "inst"),  # 同名去重
        _seat("002086", "1", "buy", 3, "华鑫证券上海分公司", "normal"),
        _seat("002086", "1", "sell", 1, "沪股通专用", "north"),
        _seat("300750", "2", "sell", 1, "机构专用", "inst"),
    ]
    names = _inst_seat_names(seats)

    assert names[("002086", "1", "buy")] == ("机构专用",)
    assert ("002086", "1", "sell") not in names  # 北向不是机构专用
    assert names[("300750", "2", "sell")] == ("机构专用",)


class _LhbPort:
    def __init__(self, rows: list[DragonTiger]) -> None:
        self.rows = rows

    async def get_dragon_tiger(self, trade_date: date | None = None) -> list[DragonTiger]:
        return self.rows


async def test_dragon_tiger_payload_carries_seat_names_and_gap_semantics() -> None:
    row = DragonTiger(
        code="002086",
        name="东方海洋",
        trade_date=date(2026, 11, 23),
        net_buy=Decimal("321750888.04"),
        buy_inst=("机构专用",),
        sell_inst=(),
        reason="日涨幅偏离值达 7%",
        as_of=AS_OF,
        ingested_at=INGESTED,
        source="db",
    )
    result = await GetDragonTiger(_LhbPort([row])).execute(date(2026, 11, 23))

    payload = result.fact["rows"][0]
    assert payload["buy_inst"] == ["机构专用"]
    assert payload["sell_inst"] == []
    assert any("空数组表示" in item for item in result.fact["gap_fields"])
