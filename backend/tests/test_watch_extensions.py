"""watch 新增事件/板块目标单测：reclaim_ma5 / ladder_break / fund_turn_positive。"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

import pytest

from app.agent.application.watch_evaluator import EvaluateWatches
from app.agent.domain.watch import (
    WatchPoolBatch,
    WatchQuote,
    WatchSectorSnapshot,
    WatchTargetKind,
    fund_turn_positive,
    ladder_break,
    normalize_conditions,
    normalize_watch_target,
    reclaim_ma5,
    watch_target_kind,
)
from app.agent.application.watchlist import AddWatch
from app.shared.kernel.time import CN_TZ
from tests.identity_fixtures import agent_uuid
from tests.test_chat_watchlist import FakeAgentRepo
from tests.test_watch_evaluator import (
    NOW,
    FakeEventStore,
    FakeQuotes,
    FakeWatchRepo,
    _item,
    _quote,
)
from tests.test_watch_events import FakePools, FakeVolumeRatios


class FakeStockFacts:
    def __init__(
        self,
        ma_closes: dict[str, tuple[Decimal, ...]] | None = None,
        prev_limit_days: dict[str, int] | None = None,
    ) -> None:
        self.ma_closes = dict(ma_closes or {})
        self.prev_limit_days = dict(prev_limit_days or {})
        self.ma_calls: list[list[str]] = []
        self.ladder_calls: list[list[str]] = []

    async def get_ma_closes(
        self, codes: Sequence[str], *, as_of: datetime
    ) -> dict[str, tuple[Decimal, ...]]:
        self.ma_calls.append(list(codes))
        return {c: v for c, v in self.ma_closes.items() if c in codes}

    async def get_prev_limit_days(
        self, codes: Sequence[str], *, as_of: datetime
    ) -> dict[str, int]:
        self.ladder_calls.append(list(codes))
        return {c: v for c, v in self.prev_limit_days.items() if c in codes}


class FakeSectors:
    def __init__(self, snapshots: dict[str, WatchSectorSnapshot] | None = None) -> None:
        self.snapshots = dict(snapshots or {})
        self.calls: list[list[str]] = []

    async def get_sector_snapshots(
        self, codes: Sequence[str], *, as_of: datetime
    ) -> dict[str, WatchSectorSnapshot]:
        self.calls.append(list(codes))
        return {c: v for c, v in self.snapshots.items() if c in codes}


def test_sector_target_and_events_validation() -> None:
    assert normalize_watch_target("bk0475") == (WatchTargetKind.SECTOR, "BK0475")
    assert watch_target_kind("BK0475") is WatchTargetKind.SECTOR
    assert normalize_conditions(
        [{"event": "fund_turn_positive"}], kind=WatchTargetKind.SECTOR
    ) == [{"event": "fund_turn_positive"}]
    assert normalize_conditions(
        [{"metric": "main_net", "op": ">", "value": 1000000}],
        kind=WatchTargetKind.SECTOR,
    ) == [{"metric": "main_net", "op": ">", "value": "1000000"}]
    with pytest.raises(ValueError):
        normalize_conditions([{"event": "first_seal"}], kind=WatchTargetKind.SECTOR)
    with pytest.raises(ValueError):
        normalize_conditions(
            [{"event": "fund_turn_positive"}], kind=WatchTargetKind.STOCK
        )


def test_reclaim_ma5_and_fund_turn_helpers() -> None:
    # 昨日前 5 根 10..6：昨收 6 < 昨 MA5 8；现价 8.5 > 今日 MA5 (9+8+7+6+8.5)/5=7.7
    assert reclaim_ma5(
        (Decimal("10"), Decimal("9"), Decimal("8"), Decimal("7"), Decimal("6")),
        Decimal("8.5"),
    )
    assert not reclaim_ma5(
        (Decimal("10"), Decimal("9"), Decimal("8"), Decimal("7"), Decimal("6")),
        Decimal("7.5"),
    )
    assert not reclaim_ma5(
        (Decimal("10"), Decimal("9"), Decimal("8"), Decimal("7"), Decimal("10")),
        Decimal("10.5"),
    )
    assert not reclaim_ma5((Decimal("10"), Decimal("9")), Decimal("9.5"))
    assert fund_turn_positive(Decimal("50"), Decimal("-100"))
    assert fund_turn_positive(Decimal("1"), Decimal("0"))
    assert not fund_turn_positive(Decimal("2"), Decimal("1"))
    assert not fund_turn_positive(None, Decimal("1"))


def test_ladder_break_helper() -> None:
    after = datetime(2026, 11, 20, 10, 0, tzinfo=CN_TZ)
    early = datetime(2026, 11, 20, 9, 30, tzinfo=CN_TZ)
    assert ladder_break(2, False, at=after)
    assert not ladder_break(2, True, at=after)
    assert not ladder_break(1, False, at=after)
    assert not ladder_break(3, False, at=early)
    assert not ladder_break(3, None, at=after)


async def test_reclaim_ma5_with_volume_ratio_hits() -> None:
    store = FakeEventStore()
    item = _item(
        code="600000",
        conditions=[
            {"event": "reclaim_ma5"},
            {"metric": "volume_ratio", "op": ">=", "value": "2.0"},
        ],
    )
    quote = _quote(price="8.50", limit_up=None, limit_down=None, change_pct="0.06")
    facts = FakeStockFacts(
        ma_closes={
            "600000": (
                Decimal("10"),
                Decimal("9"),
                Decimal("8"),
                Decimal("7"),
                Decimal("6"),
            )
        }
    )
    case = EvaluateWatches(
        FakeWatchRepo([item]),
        FakeQuotes({"600000": quote}),
        store,
        volume_ratios=FakeVolumeRatios({"600000": Decimal("2.5")}),
        stock_facts=facts,
    )
    result = await case.execute(now=NOW)
    assert result.published == 1
    payload = store.events[0].payload
    assert payload["trigger"] == "reclaim_ma5"
    assert payload["events"] == ["reclaim_ma5"]


async def test_ladder_break_hits_when_absent_from_pool() -> None:
    store = FakeEventStore()
    item = _item(code="600519", conditions=[{"event": "ladder_break"}])
    facts = FakeStockFacts(prev_limit_days={"600519": 3})
    case = EvaluateWatches(
        FakeWatchRepo([item]),
        FakeQuotes({"600519": _quote(code="600519")}),
        store,
        pools=FakePools(WatchPoolBatch(states={})),
        stock_facts=facts,
    )
    result = await case.execute(now=NOW)
    assert result.published == 1
    payload = store.events[0].payload
    assert payload["trigger"] == "ladder_break"
    assert payload["events"] == ["ladder_break"]


async def test_sector_fund_turn_positive_hits_and_metrics_exposed() -> None:
    store = FakeEventStore()
    item = _item(
        code="BK0475",
        conditions=[
            {"event": "fund_turn_positive"},
            {"metric": "main_pct", "op": ">", "value": "0.01"},
        ],
    )
    snap = WatchSectorSnapshot(
        code="BK0475",
        name="半导体",
        as_of=NOW,
        main_net=Decimal("100"),
        main_net_prev=Decimal("-50"),
        change_pct=Decimal("0.01"),
        main_pct=Decimal("0.02"),
        speed_pct=Decimal("0.003"),
    )
    sectors = FakeSectors({"BK0475": snap})
    case = EvaluateWatches(
        FakeWatchRepo([item]),
        FakeQuotes({}),
        store,
        sectors=sectors,
    )
    result = await case.execute(now=NOW)
    assert result.published == 1
    assert sectors.calls == [["BK0475"]]
    payload = store.events[0].payload
    assert payload["trigger"] == "fund_turn_positive"
    assert payload["events"] == ["fund_turn_positive"]
    assert payload["subject_kind"] == "sector"
    assert payload["metrics"] == {
        "main_net": "100",
        "main_pct": "0.02",
        "change_pct": "0.01",
        "speed_pct": "0.003",
    }


async def test_add_watch_accepts_sector_target() -> None:
    repo = FakeAgentRepo()
    out = await AddWatch(repo).execute(
        agent_id=agent_uuid(1),
        code="bk0475",
        conditions=[{"event": "fund_turn_positive"}],
        now=NOW,
    )
    assert out["code"] == "BK0475"
    assert out["target_kind"] == "sector"
    assert repo.watch[0].name == "BK0475"
    assert repo.watch[0].conditions == [{"event": "fund_turn_positive"}]
