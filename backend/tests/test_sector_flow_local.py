"""板块资金本地实时：聚合口径 / 盘中轮询 / 影子对拍 / 读路径合并（纯函数 + 假端口）。

不连库、不联网。判定要盯住三件事：
1. 缺数据是 gap 不是 0（成分股没资金流就不给值，只用覆盖率说明）；
2. 动态板块与无成分的 sw1/sw2 一律不算，读路径保留上游值并标 `flow_derived=false`；
3. 对拍只写 `sector_flow_recon` 留档，不改上游值、不改读路径。
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from datetime import time as dtime
from decimal import Decimal

import httpx
import pytest

from app.marketdata.application.sector_flow_local import (
    GAP_DYNAMIC,
    GAP_MEMBER_MISSING,
    GAP_MEMBER_PARTIAL,
    GAP_NO_MEMBERS,
    PollSectorFlow,
    ReconcileSectorFlow,
    SectorFlowAggregate,
    SectorFlowSnapshot,
    SectorLiveCache,
    SectorReference,
    aggregate_sector_flow,
    compare_sector_flows,
    format_reconcile,
    in_poll_window,
    is_dynamic_board,
    merge_local_flows,
    summarize_recon,
)
from app.marketdata.domain.models import FlowTick, MarketFlowTickBatch, SectorFlow
from app.marketdata.infrastructure.eastmoney import EastmoneyAdapter
from app.shared.kernel.time import CN_TZ

DAY = date(2026, 11, 24)


def _at(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime.combine(DAY, dtime(hour, minute, second), tzinfo=CN_TZ)


def _tick(main_net: str | None, amount: str | None, change_pct: str | None = None) -> FlowTick:
    return FlowTick(
        main_net=None if main_net is None else Decimal(main_net),
        amount=None if amount is None else Decimal(amount),
        change_pct=None if change_pct is None else Decimal(change_pct),
    )


# ---------------------------------------------------------------- 聚合口径


def test_aggregate_sums_members_and_leaves_ratio() -> None:
    boards = aggregate_sector_flow(
        members={"BK0475": ["600519", "000001"]},
        board_names={"BK0475": "银行"},
        board_kinds={"BK0475": "industry"},
        ticks={
            "600519": _tick("300", "1000", "0.02"),
            "000001": _tick("-100", "2000", "0.00"),
        },
    )

    row = boards["BK0475"]
    assert row.main_net == Decimal(200)
    assert row.amount == Decimal(3000)
    assert row.net_flow_ratio == Decimal("0.06666667")
    # 等权平均（与上游 sector_flow_daily.change_pct 口径一致），不是成交额加权
    assert row.change_pct == Decimal("0.01000000")
    assert row.member_count == 2
    assert row.member_flow_count == 2
    assert row.gap_fields == ()
    assert row.flow_derived is True


def test_aggregate_does_not_turn_missing_flow_into_zero() -> None:
    boards = aggregate_sector_flow(
        members={"BK0475": ["600519", "000001"]},
        board_names={"BK0475": "银行"},
        board_kinds={"BK0475": "industry"},
        ticks={},
    )

    row = boards["BK0475"]
    assert row.main_net is None
    assert row.amount is None
    assert row.net_flow_ratio is None
    assert row.gap_fields == (GAP_MEMBER_MISSING,)
    assert row.flow_derived is False


def test_aggregate_flags_partial_member_coverage() -> None:
    codes = [f"60000{i}" for i in range(10)]
    ticks = {code: _tick("100", "1000") for code in codes[:5]}

    row = aggregate_sector_flow(
        members={"BK0475": codes},
        board_names={"BK0475": "银行"},
        board_kinds={"BK0475": "industry"},
        ticks=ticks,
    )["BK0475"]

    assert row.main_net == Decimal(500)  # 只加拿到的 5 只，不补 0
    assert row.member_flow_count == 5
    assert row.gap_fields == (GAP_MEMBER_PARTIAL,)
    assert row.flow_derived is False


def test_aggregate_ignores_members_without_a_bar_that_day() -> None:
    """B 股（900xxx/200xxx）与停牌股本来就没有资金流，不该拉低覆盖率。

    实测 11-19 BK0451 房地产开发 89 只成分里 9 只是 B 股，按裸成分算覆盖率
    89.9% < 90% 会把整个板块判成「没算全」；按当日有行情的成分算就是 100%。
    """
    traded = ["600340", "600162", "000573"]
    b_shares = ["900939", "200029"]

    row = aggregate_sector_flow(
        members={"BK0451": [*traded, *b_shares]},
        board_names={"BK0451": "房地产开发"},
        board_kinds={"BK0451": "industry"},
        ticks={code: _tick("100", "1000") for code in traded},
        universe=[*traded, "600519"],
    )["BK0451"]

    assert row.member_count == 3  # 分母只算当日可交易的成分股
    assert row.member_flow_count == 3
    assert row.main_net == Decimal(300)
    assert row.gap_fields == ()
    assert row.flow_derived is True


def test_aggregate_marks_dynamic_board_and_missing_members() -> None:
    boards = aggregate_sector_flow(
        members={"BK0816": ["600519"], "BK0447": []},
        board_names={"BK0816": "昨日连板", "BK0447": "小金属"},
        board_kinds={"BK0816": "concept", "BK0447": "industry"},
        ticks={"600519": _tick("300", "1000")},
    )

    assert boards["BK0816"].gap_fields == (GAP_DYNAMIC,)
    assert boards["BK0816"].main_net is None
    assert boards["BK0447"].gap_fields == (GAP_NO_MEMBERS,)


@pytest.mark.parametrize(
    ("name", "dynamic"),
    [
        ("昨日连板", True),
        ("东方财富热股", True),
        ("微盘股", True),
        ("银行", False),
        ("半导体", False),
    ],
)
def test_is_dynamic_board(name: str, dynamic: bool) -> None:
    assert is_dynamic_board(name) is dynamic


@pytest.mark.parametrize(
    ("moment", "inside"),
    [
        (_at(9, 29), False),
        (_at(9, 30), True),
        (_at(11, 30), True),
        (_at(12, 0), False),
        (_at(13, 0), True),
        (_at(15, 0), True),
        (_at(15, 1), False),
    ],
)
def test_in_poll_window(moment: datetime, inside: bool) -> None:
    assert in_poll_window(moment) is inside


# ---------------------------------------------------------------- 内存缓存


def _snapshot(as_of: datetime, *, main_net: str = "200") -> SectorFlowSnapshot:
    return SectorFlowSnapshot(
        as_of=as_of,
        trade_date=as_of.date(),
        boards={
            "BK0475": SectorFlowAggregate(
                board_code="BK0475",
                kind="industry",
                name="银行",
                main_net=Decimal(main_net),
                amount=Decimal(3000),
                member_count=2,
                member_flow_count=2,
            )
        },
        requested_codes=2,
        received_codes=2,
    )


def test_cache_drops_expired_snapshot() -> None:
    cache = SectorLiveCache(ttl_seconds=60)
    cache.store(_snapshot(_at(10, 0)))

    assert cache.get(now=_at(10, 0, 30)) is not None
    assert cache.get(now=_at(10, 1, 1)) is None
    # 过期后连引用都清掉，长跑进程不会一直攥着上一天的对象
    assert cache.get(now=_at(10, 1, 2)) is None


# ---------------------------------------------------------------- 盘中轮询


class _PollPort:
    def __init__(
        self,
        *,
        codes: list[str] | None = None,
        batch: MarketFlowTickBatch | None = None,
        members: dict[str, list[str]] | None = None,
    ) -> None:
        self.codes = codes if codes is not None else ["600519", "000001"]
        self.batch = batch or MarketFlowTickBatch(
            ticks={
                "600519": _tick("300", "1000", "0.02"),
                "000001": _tick("-100", "2000", "0.00"),
            },
            requested=2,
        )
        self.members = members or {"BK0475": ["600519", "000001"]}
        self.reference_calls = 0
        self.fetch_calls = 0
        self.snapshots: list[SectorFlowSnapshot] = []
        self.persisted: list[dict] = []

    async def load_reference(self, trade_date: date) -> SectorReference:
        self.reference_calls += 1
        return SectorReference(
            trade_date=trade_date,
            codes=list(self.codes),
            members=dict(self.members),
            board_names={"BK0475": "银行"},
            board_kinds={"BK0475": "industry"},
        )

    async def fetch_ticks(self, codes, *, trade_date=None) -> MarketFlowTickBatch:
        self.fetch_calls += 1
        return self.batch

    def store_snapshot(self, snapshot: SectorFlowSnapshot) -> None:
        self.snapshots.append(snapshot)

    def cached_snapshot(self, *, now: datetime | None = None) -> SectorFlowSnapshot | None:
        return self.snapshots[-1] if self.snapshots else None

    async def persist_ticks(self, *, trade_date, captured_at, ticks) -> int:
        self.persisted.append(
            {"trade_date": trade_date, "captured_at": captured_at, "ticks": dict(ticks)}
        )
        return len(ticks)


@pytest.fixture(autouse=True)
def _no_holidays(monkeypatch: pytest.MonkeyPatch) -> None:
    """固定成「11-24 是交易日」，别让测试跟着节假日表漂。"""
    monkeypatch.setattr(
        "app.marketdata.application.sector_flow_local.is_trading_day",
        lambda day: day.weekday() < 5,
    )


async def test_poll_skips_non_trading_day() -> None:
    port = _PollPort()
    result = await PollSectorFlow(port).execute(now=datetime(2026, 11, 22, 10, 0, tzinfo=CN_TZ))

    assert result.ran is False
    assert "非交易日" in result.skipped
    assert port.fetch_calls == 0


async def test_poll_skips_outside_session() -> None:
    port = _PollPort()
    result = await PollSectorFlow(port).execute(now=_at(12, 10))

    assert result.ran is False
    assert "非连续竞价时段" in result.skipped
    assert port.fetch_calls == 0


async def test_poll_runs_in_session_and_stores_snapshot() -> None:
    port = _PollPort()
    result = await PollSectorFlow(port, interval_seconds=300).execute(now=_at(10, 5))

    assert result.ran is True
    assert result.gaps == ()
    assert port.fetch_calls == 1
    snapshot = port.snapshots[-1]
    assert snapshot.as_of == _at(10, 5)
    assert snapshot.boards["BK0475"].main_net == Decimal(200)
    assert result.to_payload()["derived_boards"] == 1


async def test_poll_persists_each_capture() -> None:
    """每一拍都要落 `sector_flow_tick`：盘中水位只从库里读，不落库就没有实时值。"""
    port = _PollPort()
    result = await PollSectorFlow(port, interval_seconds=300).execute(now=_at(10, 5))

    assert result.persisted_ticks == 2
    assert len(port.persisted) == 1
    assert port.persisted[0]["trade_date"] == DAY
    assert port.persisted[0]["captured_at"] == _at(10, 5)
    assert set(port.persisted[0]["ticks"]) == {"600519", "000001"}
    assert result.to_payload()["persisted_ticks"] == 2


async def test_poll_reports_gap_when_capture_not_persisted() -> None:
    """落库失败：内存快照照旧可用，但必须报 gap，不能让水位静默读到旧值。"""

    class _FailingPort(_PollPort):
        async def persist_ticks(self, *, trade_date, captured_at, ticks) -> int:
            return 0

    port = _FailingPort()
    result = await PollSectorFlow(port).execute(now=_at(10, 5))

    assert result.ran is True
    assert result.gaps == ("sector_flow.tick_not_persisted",)
    assert port.snapshots[-1].boards["BK0475"].flow_derived is True


async def test_poll_reports_batch_gaps() -> None:
    port = _PollPort(
        batch=MarketFlowTickBatch(
            ticks={"600519": _tick("300", "1000")},
            requested=2,
            failed_batches=1,
            stale_codes=1,
        )
    )
    result = await PollSectorFlow(port).execute(now=_at(14, 0))

    assert result.gaps == ("sector_flow.batch_failed:1", "sector_flow.stale_from_previous:1")


async def test_poll_skips_when_universe_empty() -> None:
    port = _PollPort(codes=[])
    result = await PollSectorFlow(port).execute(now=_at(10, 0))

    assert result.ran is False
    assert "kline_daily 没有代码清单" in result.skipped
    assert port.fetch_calls == 0


async def test_poll_runs_one_closing_round_after_close() -> None:
    port = _PollPort()
    poller = PollSectorFlow(port, interval_seconds=300)

    first = await poller.execute(now=_at(15, 3))
    second = await poller.execute(now=_at(15, 4))

    assert first.ran is True
    assert second.ran is False  # 收尾轮每天只跑一次
    assert port.fetch_calls == 1


# ---------------------------------------------------------------- 影子对拍


def _diff_inputs() -> dict:
    return {
        "board_names": {"BK1": "银行", "BK2": "昨日连板", "BK3": "小金属", "BK4": "券商"},
        "board_kinds": {"BK1": "industry", "BK2": "concept", "BK3": "industry", "BK4": "industry"},
        "members": {"BK1": ["600519"], "BK2": ["600519"], "BK4": ["600519"]},
    }


def test_compare_flags_sign_mismatch_and_large_error() -> None:
    inputs = _diff_inputs()
    diffs = compare_sector_flows(
        local={"BK1": Decimal(100000000), "BK4": Decimal(-200000000)},
        upstream={"BK1": Decimal(102000000), "BK4": Decimal(200000000)},
        board_names=inputs["board_names"],
        board_kinds=inputs["board_kinds"],
        members=inputs["members"],
    )
    by_code = {diff.board_code: diff for diff in diffs}

    assert by_code["BK1"].rel_diff == pytest.approx(2 / 102)
    assert by_code["BK1"].mismatched is False
    assert by_code["BK4"].sign_mismatch is True
    assert by_code["BK4"].mismatched is True


def test_compare_skips_dynamic_no_member_and_missing_local() -> None:
    inputs = _diff_inputs()
    diffs = compare_sector_flows(
        local={"BK1": Decimal(100)},
        upstream={
            "BK1": Decimal(100),
            "BK2": Decimal(500),  # 动态板块
            "BK3": Decimal(500),  # 没有成分（sw1/sw2 口径）
            "BK4": Decimal(500),  # 有成分但本地没算出来
        },
        board_names=inputs["board_names"],
        board_kinds=inputs["board_kinds"],
        members=inputs["members"],
    )
    by_code = {diff.board_code: diff for diff in diffs}

    assert by_code["BK2"].gap == GAP_DYNAMIC
    assert by_code["BK3"].gap == GAP_NO_MEMBERS
    assert by_code["BK4"].gap == GAP_MEMBER_MISSING
    assert by_code["BK4"].mismatched is True  # 本地算不出来 = 不能算干净
    assert by_code["BK1"].gap is None


def test_compare_ignores_tiny_denominator() -> None:
    inputs = _diff_inputs()
    diffs = compare_sector_flows(
        local={"BK1": Decimal(1000000)},
        upstream={"BK1": Decimal(1000)},  # 绝对值太小，相对误差没意义
        board_names=inputs["board_names"],
        board_kinds=inputs["board_kinds"],
        members=inputs["members"],
    )

    assert diffs[0].rel_diff > 0.05
    assert diffs[0].mismatched is False


def test_summarize_recon_counts_and_median() -> None:
    inputs = _diff_inputs()
    diffs = compare_sector_flows(
        local={"BK1": Decimal(100000000), "BK4": Decimal(-200000000)},
        upstream={
            "BK1": Decimal(102000000),
            "BK4": Decimal(200000000),
            "BK3": Decimal(500000000),
        },
        board_names=inputs["board_names"],
        board_kinds=inputs["board_kinds"],
        members=inputs["members"],
    )
    recon = summarize_recon(trade_date=DAY, kind="industry", diffs=diffs)

    assert recon.boards == 3  # BK1/BK3/BK4 都是 industry（BK2 是 concept）
    assert recon.compared == 2
    assert recon.mismatched == 1
    assert recon.skipped_no_members == 1
    assert recon.clean_ratio == pytest.approx(0.5)
    assert recon.details[0].board_code == "BK4"


class _ReconPort:
    def __init__(
        self,
        *,
        local: dict[str, Decimal] | None = None,
        upstream: dict[str, Decimal] | None = None,
        members: dict[str, list[str]] | None = None,
    ) -> None:
        self.local = local if local is not None else {"BK0475": Decimal(200)}
        self.upstream = upstream if upstream is not None else {"BK0475": Decimal(200)}
        self.members = members if members is not None else {"BK0475": ["600519"]}
        self.stored = []
        self.prune_calls = 0

    async def load_reference(
        self, trade_date: date, *, exact_day: bool = False
    ) -> SectorReference:
        return SectorReference(
            trade_date=trade_date,
            codes=["600519"],
            members=dict(self.members),
            board_names={"BK0475": "银行"},
            board_kinds={"BK0475": "industry"},
        )

    async def local_close_flows(self, trade_date: date):
        return dict(self.local)

    async def upstream_flows(self, trade_date: date):
        return dict(self.upstream)

    async def store_recon(self, recon) -> None:
        self.stored.append(recon)

    async def keep_recon_days(self, *, days: int = 5) -> int:
        self.prune_calls += 1
        return 3


async def test_reconcile_writes_both_kinds_and_prunes() -> None:
    port = _ReconPort()
    result = await ReconcileSectorFlow(port).execute(DAY, now=_at(15, 45))

    assert [recon.kind for recon in port.stored] == ["industry", "concept"]
    assert port.prune_calls == 1
    assert result.fact["compared"] == 1
    assert result.fact["mismatched"] == 0
    assert result.fact["clean_ratio"] == 1.0
    assert result.gap is None


async def test_reconcile_skips_without_upstream() -> None:
    port = _ReconPort(upstream={})
    result = await ReconcileSectorFlow(port).execute(DAY, now=_at(15, 45))

    assert port.stored == []
    assert "上游 sector_flow_daily 还没有数据" in (result.gap or "")


async def test_reconcile_reports_unclean_ratio_as_gap() -> None:
    port = _ReconPort(
        local={"BK0475": Decimal(10000000)},
        upstream={"BK0475": Decimal(100000000)},
    )
    result = await ReconcileSectorFlow(port).execute(DAY, now=_at(15, 45))

    assert result.fact["mismatched"] == 1
    assert "干净板块占比 0.00% < 99%" in (result.gap or "")


# ---------------------------------------------------------------- 读路径合并


def _flow(code: str, name: str, *, net: str, as_of: datetime) -> SectorFlow:
    return SectorFlow(
        sector_code=code,
        sector_name=name,
        net_inflow=Decimal(net),
        level={"rank": 3},
        as_of=as_of,
        ingested_at=as_of,
        source="db",
        kind="industry",
        change_pct=Decimal("0.01"),
        amount=Decimal(1000),
        flow_trade_date=DAY - timedelta(days=1),
    )


def test_merge_local_flows_overwrites_only_derived_boards() -> None:
    as_of = _at(10, 5)
    flows = [
        _flow("BK0475", "银行", net="999", as_of=_at(15, 40)),
        _flow("BK0816", "昨日连板", net="888", as_of=_at(15, 40)),
    ]
    snapshot = SectorFlowSnapshot(
        as_of=as_of,
        trade_date=DAY,
        boards={
            "BK0475": SectorFlowAggregate(
                board_code="BK0475",
                kind="industry",
                name="银行",
                main_net=Decimal(200),
                amount=Decimal(3000),
                change_pct=Decimal("0.01"),
                net_flow_ratio=Decimal("0.06666667"),
                member_count=2,
                member_flow_count=2,
            ),
            "BK0816": SectorFlowAggregate(
                board_code="BK0816",
                kind="concept",
                name="昨日连板",
                member_count=5,
                gap_fields=(GAP_DYNAMIC,),
            ),
        },
    )

    merged, stats = merge_local_flows(flows, snapshot, trade_date=DAY)

    local = merged[0]
    assert local.net_inflow == Decimal(200)
    assert local.source == "local"
    assert local.as_of == as_of
    assert local.flow_trade_date == DAY
    assert local.flow_missing is False
    assert local.level["flow_derived"] is True
    assert local.level["rank"] == 3  # 上游的其它字段不动
    assert local.level["net_flow_ratio"] == "0.06666667"
    assert local.level["member_flow_coverage"] == 1.0

    kept = merged[1]
    assert kept.net_inflow == Decimal(888)  # 动态板块保留上游值
    assert kept.level["flow_derived"] is False
    assert kept.level["local_gap"] == GAP_DYNAMIC

    assert stats.derived == 1
    assert stats.skipped == {GAP_DYNAMIC: 1}


def test_merge_local_flows_marks_boards_absent_from_reference() -> None:
    as_of = _at(10, 5)
    snapshot = SectorFlowSnapshot(as_of=as_of, trade_date=DAY, boards={})
    merged, stats = merge_local_flows(
        [_flow("BK0475", "银行", net="999", as_of=as_of)], snapshot, trade_date=DAY
    )

    assert merged[0].source == "db"
    assert merged[0].level["local_gap"] == "sector_flow.not_in_reference"
    assert stats.skipped == {"absent": 1}


def test_format_reconcile_none_without_rows() -> None:
    assert format_reconcile([]) is None


def test_format_reconcile_summarizes_latest_day_and_history() -> None:
    rows = [
        {
            "trade_date": DAY,
            "kind": "industry",
            "compared": 400,
            "mismatched": 4,
            "max_rel_diff": 0.42,
        },
        {
            "trade_date": DAY,
            "kind": "concept",
            "compared": 600,
            "mismatched": 6,
            "max_rel_diff": 0.31,
        },
        {
            "trade_date": DAY - timedelta(days=1),
            "kind": "industry",
            "compared": 400,
            "mismatched": 40,
            "max_rel_diff": 9.0,
        },
    ]
    payload = format_reconcile(rows)

    assert payload is not None
    assert payload["trade_date"] == DAY.isoformat()
    assert payload["compared"] == 1000
    assert payload["mismatched"] == 10
    assert payload["max_rel_diff"] == 0.42
    assert payload["clean_ratio"] == 0.99
    assert payload["kinds"]["concept"]["mismatched"] == 6
    assert len(payload["history"]) == 3


# ---------------------------------------------------------------- 上游取数


async def test_get_market_flow_ticks_parses_f62_f6_f3() -> None:
    payload = {
        "rc": 0,
        "data": {
            "total": 2,
            "diff": [
                {"f12": "600519", "f62": 120000, "f6": 3000000, "f3": 2.35, "f2": 1688.5},
                {"f12": "000001", "f62": -5000, "f6": 1000000, "f3": -0.42, "f2": "-"},
            ],
        },
    }
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text=json.dumps(payload))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0)
    adapter = EastmoneyAdapter(client, install_edge=False)
    try:
        batch = await adapter.get_market_flow_ticks(["600519", "000001"])
    finally:
        await client.aclose()

    assert batch.requested == 2
    assert batch.failed_batches == 0
    assert batch.ticks["600519"].main_net == Decimal(120000)
    assert batch.ticks["600519"].amount == Decimal(3000000)
    assert batch.ticks["600519"].change_pct == Decimal("0.023500")
    assert batch.ticks["000001"].change_pct == Decimal("-0.004200")
    assert batch.ticks["600519"].price == Decimal("1688.5")
    assert batch.ticks["000001"].price is None  # "-" 不是 0，缺就 None
    assert seen[0].url.params["fields"].split(",")[-3:] == ["f6", "f3", "f2"]


async def test_poll_skips_when_upstream_batch_unavailable() -> None:
    """上游整批不可用（限流/熔断）要记 skipped，不能抛穿 interval job 刷 traceback。"""
    from app.shared.kernel.errors import DataUnavailable

    class _DeadPort(_PollPort):
        async def fetch_ticks(self, codes, *, trade_date=None):
            self.fetch_calls += 1
            raise DataUnavailable("盘中资金流整批缺失")

    port = _DeadPort()
    result = await PollSectorFlow(port).execute(now=_at(10, 5))

    assert result.ran is False
    assert "上游资金流不可用" in result.skipped
    assert "盘中资金流整批缺失" in result.skipped
    assert port.fetch_calls == 1
    assert port.snapshots == []  # 没数据就不该产出空快照盖住上一拍
