"""watch 事件条件 / 量比阈值 / 过期生命周期单测（不连库、不联网）。

覆盖：
- 条件校验：事件仅个股、键必须恰好 `{event}`、volume_ratio 阈值；
- 领域语义：事件 OR、阈值 AND、混用、trigger 取首个命中事件、池子事件派生、
  封单比骤降（两拍 / 50% 边界 / 缺值 / 未来拍过滤）；
- 评估器：事件 payload `events`、按需取数、缺端口/上游失败/缺代码记 gap、
  部分池子不可用仍保留另一张命中、同日去重 + 跨交易日重置、过期项跳过且不取数；
- 适配器：量比 / 池子（zt 优先、zb 补充、失败按张标记）/ 封单快照映射；
- 生命周期：列表默认隐藏过期 + `include_expired`、过期同码重建、配额只算活跃、
  清理 cutoff / 提交 / 负保留期拒绝。
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from app.agent.application.watch_evaluator import EvaluateWatches
from app.agent.application.watchlist import (
    AddWatch,
    ListWatch,
    ListWatchForAgents,
    PurgeExpiredWatches,
)
from app.agent.domain.models import (
    MAX_WATCH_ITEMS,
    WatchItem,
    WatchSource,
)
from app.agent.domain.watch import (
    WatchEvent,
    WatchPoolBatch,
    WatchPoolState,
    WatchSealPoint,
    WatchSubject,
    WatchTargetKind,
    WatchTrigger,
    evaluate_subject,
    evaluate_watch,
    normalize_conditions,
    pool_events,
    seal_ratio_drop,
)
from app.agent.infrastructure.watch_events import (
    MarketWatchPoolAdapter,
    MarketWatchSealAdapter,
    MarketWatchVolumeRatioAdapter,
)
from app.shared.kernel.errors import Conflict, DomainError, InvalidArgument
from app.shared.kernel.result import ToolResult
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

AGENT = agent_uuid(1)
NEXT_TRADING_DAY = datetime(2026, 11, 23, 10, 0, 0, tzinfo=CN_TZ)


class FakeVolumeRatios:
    def __init__(
        self,
        ratios: dict[str, Decimal] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.ratios = dict(ratios or {})
        self.error = error
        self.calls: list[list[str]] = []

    async def get_volume_ratios(
        self, codes: Sequence[str]
    ) -> dict[str, Decimal]:
        self.calls.append(list(codes))
        if self.error is not None:
            raise self.error
        return {code: value for code, value in self.ratios.items() if code in codes}


class FakeVolumeRatiosUseCase:
    def __init__(self, values: dict[str, Decimal] | None = None) -> None:
        self.values = dict(values or {})
        self.calls: list[list[str]] = []

    async def execute(self, codes: Sequence[str]) -> dict[str, Decimal]:
        self.calls.append(list(codes))
        return {code: value for code, value in self.values.items() if code in codes}


class FakePools:
    def __init__(
        self,
        batch: WatchPoolBatch | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.batch = batch or WatchPoolBatch()
        self.error = error
        self.calls: list[tuple[list[str], datetime]] = []

    async def get_pool_states(
        self, codes: Sequence[str], *, as_of: datetime
    ) -> WatchPoolBatch:
        self.calls.append((list(codes), as_of))
        if self.error is not None:
            raise self.error
        return self.batch


class FakeSeals:
    def __init__(
        self,
        slots: dict[str, list[WatchSealPoint]] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.slots = dict(slots or {})
        self.error = error
        self.calls: list[tuple[list[str], object]] = []

    async def get_seal_slots(
        self, codes: Sequence[str], *, trade_date: object
    ) -> dict[str, list[WatchSealPoint]]:
        self.calls.append((list(codes), trade_date))
        if self.error is not None:
            raise self.error
        return {code: points for code, points in self.slots.items() if code in codes}


class FakeSealSlots:
    def __init__(self, rows: dict[str, list[dict]] | None = None) -> None:
        self.rows = dict(rows or {})
        self.calls: list[tuple[list[str], object]] = []

    async def execute(
        self, codes: Sequence[str], *, trade_date: object
    ) -> dict[str, list[dict]]:
        self.calls.append((list(codes), trade_date))
        return {code: rows for code, rows in self.rows.items() if code in codes}


def _ec(event: str) -> dict:
    return {"event": event}


def _tc(metric: str, op: str = ">=", value: object = "0") -> dict:
    return {"metric": metric, "op": op, "value": value}


# ---------------------------------------------------------------- 条件校验


def test_normalize_accepts_event_and_volume_ratio_conditions() -> None:
    normalized = normalize_conditions(
        [
            _tc("volume_ratio", ">=", "2.0"),
            _ec("first_seal"),
            {"metric": "price", "op": "<", "value": 12},
            {"event": " seal_ratio_drop "},
        ]
    )
    assert normalized == [
        {"metric": "volume_ratio", "op": ">=", "value": "2.0"},
        {"event": "first_seal"},
        {"metric": "price", "op": "<", "value": "12"},
        {"event": "seal_ratio_drop"},
    ]


@pytest.mark.parametrize("kind", [WatchTargetKind.INDEX, WatchTargetKind.BREADTH])
def test_event_conditions_rejected_for_index_and_breadth(kind: WatchTargetKind) -> None:
    with pytest.raises(ValueError, match="事件条件只支持个股"):
        normalize_conditions([_ec("first_seal")], kind=kind)


@pytest.mark.parametrize(
    "raw",
    [
        [{"event": "unknown"}],
        [{"event": ""}],
        [{"event": "first_seal", "metric": "price"}],
        [{"event": "first_seal", "value": 1}],
        [{"event": None}],
    ],
)
def test_invalid_event_conditions_rejected(raw: list[dict]) -> None:
    with pytest.raises(ValueError):
        normalize_conditions(raw)


def test_unknown_condition_shape_rejected() -> None:
    with pytest.raises(ValueError, match="必须是"):
        normalize_conditions([{"foo": "bar"}])


def test_volume_ratio_metric_not_allowed_for_index() -> None:
    with pytest.raises(ValueError, match="metric 只能是"):
        normalize_conditions([_tc("volume_ratio")], kind=WatchTargetKind.INDEX)


# ---------------------------------------------------------------- 领域语义


def test_volume_ratio_threshold_hit_and_missing() -> None:
    item = _item(conditions=[_tc("volume_ratio", ">=", "2.0")])
    quote = _quote()
    hit = evaluate_watch(
        item, quote, at=NOW, volume_ratio=Decimal("2.50")
    )
    assert hit is not None
    assert hit.trigger is WatchTrigger.CUSTOM
    assert hit.events == frozenset()
    assert hit.metrics["volume_ratio"] == Decimal("2.50")

    assert evaluate_watch(item, quote, at=NOW, volume_ratio=Decimal("1.99")) is None
    # 缺量比（None）不当 0、不判定
    assert evaluate_watch(item, quote, at=NOW, volume_ratio=None) is None


def test_event_condition_overrides_objective_limit_up() -> None:
    item = _item(conditions=[_ec("first_seal")])
    quote = _quote(price="11.00", limit_up="11.00")
    # 没有事件事实：即使价格到涨停价也不命中（自定义条件覆盖客观判定）
    assert evaluate_watch(item, quote, at=NOW) is None

    hit = evaluate_watch(
        item, quote, at=NOW, events=frozenset({WatchEvent.FIRST_SEAL})
    )
    assert hit is not None
    assert hit.trigger is WatchTrigger.FIRST_SEAL
    assert hit.events == frozenset({WatchEvent.FIRST_SEAL})


def test_multiple_event_conditions_or_and_trigger_takes_first_in_order() -> None:
    item = _item(conditions=[_ec("broken_board"), _ec("first_seal")])
    quote = _quote()
    hit = evaluate_watch(
        item,
        quote,
        at=NOW,
        events=frozenset({WatchEvent.FIRST_SEAL, WatchEvent.BROKEN_BOARD}),
    )
    assert hit is not None
    assert hit.trigger is WatchTrigger.BROKEN_BOARD
    assert hit.events == frozenset(
        {WatchEvent.FIRST_SEAL, WatchEvent.BROKEN_BOARD}
    )

    only_second = evaluate_watch(
        item, quote, at=NOW, events=frozenset({WatchEvent.FIRST_SEAL})
    )
    assert only_second is not None and only_second.trigger is WatchTrigger.FIRST_SEAL
    assert evaluate_watch(item, quote, at=NOW, events=frozenset()) is None


def test_mixed_threshold_and_event_is_and_with_at_least_one_event() -> None:
    item = _item(conditions=[_tc("volume_ratio", ">=", "2"), _ec("re_seal")])
    quote = _quote()
    events = frozenset({WatchEvent.RE_SEAL})

    no_ratio = evaluate_watch(item, quote, at=NOW, events=events)
    assert no_ratio is None
    no_event = evaluate_watch(item, quote, at=NOW, volume_ratio=Decimal(3))
    assert no_event is None
    both = evaluate_watch(
        item, quote, at=NOW, volume_ratio=Decimal(3), events=events
    )
    assert both is not None
    assert both.trigger is WatchTrigger.RE_SEAL
    assert both.events == events


def test_pool_events_derivation() -> None:
    first = WatchPoolState(code="600000", in_limit_up_pool=True, break_count=0)
    reseal = WatchPoolState(code="600000", in_limit_up_pool=True, break_count=2)
    unknown = WatchPoolState(code="600000", in_limit_up_pool=True, break_count=None)
    broken = WatchPoolState(code="600000", in_broken_pool=True)
    both = WatchPoolState(
        code="600000", in_limit_up_pool=True, in_broken_pool=True, break_count=0
    )
    assert pool_events(first) == frozenset({WatchEvent.FIRST_SEAL})
    assert pool_events(reseal) == frozenset({WatchEvent.RE_SEAL})
    assert pool_events(unknown) == frozenset()
    assert pool_events(broken) == frozenset({WatchEvent.BROKEN_BOARD})
    # 涨停池优先：同时在两池只算封板事件
    assert pool_events(both) == frozenset({WatchEvent.FIRST_SEAL})
    assert pool_events(None) == frozenset()


def _point(slot: str, ts: datetime, ratio: str | None) -> WatchSealPoint:
    return WatchSealPoint(
        slot=slot,
        ts=ts,
        seal_ratio=Decimal(ratio) if ratio is not None else None,
    )


def test_seal_ratio_drop_uses_latest_two_points_and_50_percent_boundary() -> None:
    t1 = datetime(2026, 11, 20, 10, 0, tzinfo=CN_TZ)
    t2 = datetime(2026, 11, 20, 11, 0, tzinfo=CN_TZ)
    # 正好跌 50% → 命中（<=）
    assert seal_ratio_drop(
        [_point("10:00", t1, "0.10"), _point("11:00", t2, "0.05")]
    )
    # 跌 49% → 不命中
    assert not seal_ratio_drop(
        [_point("10:00", t1, "0.10"), _point("11:00", t2, "0.051")]
    )
    # 乱序输入按 ts 排序，取最近两拍（11:00 .06 → 13:30 .05 不算骤降；
    # 若错拿 10:00 .10 与 13:30 .05 比较会误报）
    t3 = datetime(2026, 11, 20, 13, 30, tzinfo=CN_TZ)
    points = [
        _point("13:30", t3, "0.05"),
        _point("10:00", t1, "0.10"),
        _point("11:00", t2, "0.06"),
    ]
    assert not seal_ratio_drop(points)
    points[0] = _point("13:30", t3, "0.03")
    assert seal_ratio_drop(points)


def test_seal_ratio_drop_ignores_future_points_and_bad_data() -> None:
    t1 = datetime(2026, 11, 20, 10, 0, tzinfo=CN_TZ)
    t2 = datetime(2026, 11, 20, 11, 0, tzinfo=CN_TZ)
    at = datetime(2026, 11, 20, 10, 30, tzinfo=CN_TZ)
    # at 之前只有一拍；11:00 该拍即使很低也不偷看
    assert not seal_ratio_drop(
        [_point("10:00", t1, "0.10"), _point("11:00", t2, "0.01")], at=at
    )
    # 不足两拍 / 缺 ts / 缺值 / 前拍为 0 都不报假信号
    assert not seal_ratio_drop([_point("10:00", t1, "0.10")])
    assert not seal_ratio_drop(
        [
            _point("10:00", t1, "0.10"),
            WatchSealPoint(slot="11:00", ts=None, seal_ratio=Decimal("0.01")),
        ]
    )
    assert not seal_ratio_drop(
        [_point("10:00", t1, "0.10"), _point("11:00", t2, None)]
    )
    assert not seal_ratio_drop(
        [_point("10:00", t1, "0"), _point("11:00", t2, "0")]
    )


def test_event_items_do_not_fall_back_to_objective_limits_for_index_subject() -> None:
    item = _item(conditions=[_tc("volume_ratio", ">=", "2")])
    subject = WatchSubject(
        code="sh",
        name="上证指数",
        kind=WatchTargetKind.INDEX,
        as_of=NOW,
        price=Decimal(3500),
        change_pct=Decimal("0.01"),
    )
    assert evaluate_subject(item, subject, at=NOW) is None


# ---------------------------------------------------------------- 评估器


async def test_first_seal_event_payload_dedupe_same_day_and_reset_next_day() -> None:
    store = FakeEventStore()
    store.subscribe(AGENT)
    item = _item(conditions=[_ec("first_seal")])
    quotes = FakeQuotes({"600000": _quote(as_of=NOW)})
    pools = FakePools(
        WatchPoolBatch(
            states={
                "600000": WatchPoolState(
                    code="600000", in_limit_up_pool=True, break_count=0
                )
            }
        )
    )
    case = EvaluateWatches(
        FakeWatchRepo([item]), quotes, store, pools=pools
    )

    first = await case.execute(now=NOW)
    assert (first.evaluated, first.hits, first.published) == (1, 1, 1)
    event = store.events[0]
    assert event.payload["trigger"] == "first_seal"
    assert event.payload["events"] == ["first_seal"]
    assert event.payload["conditions"] == [{"event": "first_seal"}]
    assert event.payload["subject_kind"] == "stock"
    assert len(store.wakes) == 1

    # 同日再次评估：仍命中但去重，不再投递/唤醒
    again = await case.execute(now=NOW + timedelta(seconds=30))
    assert (again.hits, again.published) == (1, 0)
    assert len(store.events) == 1
    assert len(store.wakes) == 1

    # 跨交易日：当日去重键变化，重新投递
    quotes.quotes["600000"] = _quote(as_of=NEXT_TRADING_DAY)
    next_day = await case.execute(now=NEXT_TRADING_DAY)
    assert (next_day.hits, next_day.published) == (1, 1)
    assert len(store.events) == 2
    assert len(store.wakes) == 2


async def test_event_payload_lists_all_matched_events_with_first_as_trigger() -> None:
    store = FakeEventStore()
    item = _item(
        conditions=[
            _ec("seal_ratio_drop"),
            _ec("re_seal"),
            _ec("first_seal"),
        ]
    )
    pools = FakePools(
        WatchPoolBatch(
            states={
                "600000": WatchPoolState(
                    code="600000", in_limit_up_pool=True, break_count=2
                )
            }
        )
    )
    t1 = datetime(2026, 11, 20, 10, 0, tzinfo=CN_TZ)
    t2 = datetime(2026, 11, 20, 11, 0, tzinfo=CN_TZ)
    seals = FakeSeals(
        {
            "600000": [
                _point("10:00", t1, "0.20"),
                _point("11:00", t2, "0.05"),
            ]
        }
    )
    moment = datetime(2026, 11, 20, 11, 0, tzinfo=CN_TZ)
    case = EvaluateWatches(
        FakeWatchRepo([item]),
        FakeQuotes({"600000": _quote(as_of=moment)}),
        store,
        pools=pools,
        seals=seals,
    )

    result = await case.execute(now=moment)
    assert result.published == 1
    payload = store.events[0].payload
    assert payload["trigger"] == "seal_ratio_drop"
    assert payload["events"] == ["re_seal", "seal_ratio_drop"]


async def test_data_ports_fetched_only_for_relevant_codes_and_conditions() -> None:
    store = FakeEventStore()
    ratio_item = _item(
        item_id=1, code="600000", conditions=[_tc("volume_ratio", ">=", "2")]
    )
    plain_item = _item(
        item_id=2, code="000001", conditions=[_tc("price", ">=", "100")]
    )
    broken_item = _item(item_id=3, code="300750", conditions=[_ec("broken_board")])
    seal_item = _item(item_id=4, code="601318", conditions=[_ec("seal_ratio_drop")])
    quotes = FakeQuotes(
        {
            "600000": _quote(code="600000"),
            "000001": _quote(code="000001"),
            "300750": _quote(code="300750"),
            # 601318 没行情：封单也不该为它取数
        }
    )
    ratios = FakeVolumeRatios({"600000": Decimal("2.5")})
    pools = FakePools(
        WatchPoolBatch(
            states={"300750": WatchPoolState(code="300750", in_broken_pool=True)}
        )
    )
    seals = FakeSeals({})
    case = EvaluateWatches(
        FakeWatchRepo([ratio_item, plain_item, broken_item, seal_item]),
        quotes,
        store,
        volume_ratios=ratios,
        pools=pools,
        seals=seals,
    )

    # force=True 避开时段门闸，只看按需取数
    result = await case.execute(now=NOW, force=True)
    assert ratios.calls == [["600000"]]
    assert pools.calls == [(["300750"], NOW)]
    assert seals.calls == []
    assert (result.gaps, result.hits) == (["watch.quote:601318:missing"], 2)

    hit_by_code = {event.payload["code"]: event.payload for event in store.events}
    assert set(hit_by_code) == {"600000", "300750"}
    assert hit_by_code["600000"]["metrics"]["volume_ratio"] == "2.5"
    assert hit_by_code["600000"]["trigger"] == "custom"
    assert hit_by_code["600000"]["events"] == []
    assert hit_by_code["300750"]["trigger"] == "broken_board"
    assert hit_by_code["300750"]["events"] == ["broken_board"]


async def test_volume_ratio_missing_unavailable_and_error_gaps() -> None:
    item = _item(conditions=[_tc("volume_ratio", ">=", "2")])
    quote = FakeQuotes({"600000": _quote()})

    no_port = await EvaluateWatches(
        FakeWatchRepo([item]), quote, FakeEventStore()
    ).execute(now=NOW, force=True)
    assert (no_port.hits, no_port.gaps) == (0, ["watch.volume_ratio:unavailable"])

    missing = await EvaluateWatches(
        FakeWatchRepo([item]),
        quote,
        FakeEventStore(),
        volume_ratios=FakeVolumeRatios({}),
    ).execute(now=NOW, force=True)
    assert (missing.hits, missing.gaps) == (0, ["watch.volume_ratio:600000:missing"])

    failed = await EvaluateWatches(
        FakeWatchRepo([item]),
        quote,
        FakeEventStore(),
        volume_ratios=FakeVolumeRatios(error=DomainError("boom", code="upstream")),
    ).execute(now=NOW, force=True)
    assert (failed.hits, failed.gaps) == (0, ["watch.volume_ratio:upstream"])


async def test_pool_gaps_and_partial_pool_failure_keeps_other_pool_hit() -> None:
    first_item = _item(item_id=1, code="600000", conditions=[_ec("first_seal")])
    broken_item = _item(item_id=2, code="300750", conditions=[_ec("broken_board")])
    quotes = FakeQuotes(
        {
            "600000": _quote(code="600000"),
            "300750": _quote(code="300750"),
        }
    )

    no_port = await EvaluateWatches(
        FakeWatchRepo([first_item, broken_item]), quotes, FakeEventStore()
    ).execute(now=NOW, force=True)
    assert (no_port.hits, no_port.gaps) == (0, ["watch.pool:unavailable"])

    failed = await EvaluateWatches(
        FakeWatchRepo([first_item]),
        quotes,
        FakeEventStore(),
        pools=FakePools(error=DomainError("down", code="pool_down")),
    ).execute(now=NOW, force=True)
    assert (failed.hits, failed.gaps) == (0, ["watch.pool:pool_down"])

    # 涨停池不可用、炸板池可用：炸板仍命中，同时记 zt gap
    store = FakeEventStore()
    zb_only = await EvaluateWatches(
        FakeWatchRepo([first_item, broken_item]),
        quotes,
        store,
        pools=FakePools(
            WatchPoolBatch(
                states={"300750": WatchPoolState(code="300750", in_broken_pool=True)},
                zt_unavailable=True,
            )
        ),
    ).execute(now=NOW, force=True)
    assert zb_only.hits == 1
    assert zb_only.gaps == ["watch.pool:zt:unavailable"]
    assert [e.payload["trigger"] for e in store.events] == ["broken_board"]

    # 炸板池不可用、涨停池可用：首封仍命中，同时记 zb gap
    store2 = FakeEventStore()
    zt_only = await EvaluateWatches(
        FakeWatchRepo([first_item, broken_item]),
        quotes,
        store2,
        pools=FakePools(
            WatchPoolBatch(
                states={
                    "600000": WatchPoolState(
                        code="600000", in_limit_up_pool=True, break_count=0
                    )
                },
                zb_unavailable=True,
            )
        ),
    ).execute(now=NOW, force=True)
    assert zt_only.hits == 1
    assert zt_only.gaps == ["watch.pool:zb:unavailable"]
    assert [e.payload["trigger"] for e in store2.events] == ["first_seal"]


async def test_seal_drop_evaluator_gap_and_no_drop_no_hit() -> None:
    item = _item(conditions=[_ec("seal_ratio_drop")])
    moment = datetime(2026, 11, 20, 11, 0, tzinfo=CN_TZ)
    quotes = FakeQuotes({"600000": _quote(as_of=moment)})

    no_port = await EvaluateWatches(
        FakeWatchRepo([item]), quotes, FakeEventStore()
    ).execute(now=moment, force=True)
    assert (no_port.hits, no_port.gaps) == (0, ["watch.seal:unavailable"])

    failed = await EvaluateWatches(
        FakeWatchRepo([item]),
        quotes,
        FakeEventStore(),
        seals=FakeSeals(error=DomainError("bad", code="db")),
    ).execute(now=moment, force=True)
    assert (failed.hits, failed.gaps) == (0, ["watch.seal:db"])

    t1 = datetime(2026, 11, 20, 10, 0, tzinfo=CN_TZ)
    t2 = datetime(2026, 11, 20, 11, 0, tzinfo=CN_TZ)
    stable = FakeSeals(
        {
            "600000": [
                _point("10:00", t1, "0.10"),
                _point("11:00", t2, "0.09"),
            ]
        }
    )
    result = await EvaluateWatches(
        FakeWatchRepo([item]), quotes, FakeEventStore(), seals=stable
    ).execute(now=moment, force=True)
    assert (result.hits, result.published, result.gaps) == (0, 0, [])


async def test_expired_watch_not_evaluated_and_no_event_data_fetched() -> None:
    expired = _item(
        conditions=[_tc("volume_ratio", ">=", "2"), _ec("first_seal")],
        expires_at=NOW,
    )
    ratios = FakeVolumeRatios({})
    pools = FakePools(WatchPoolBatch())
    seals = FakeSeals({})
    case = EvaluateWatches(
        FakeWatchRepo([expired]),
        FakeQuotes({"600000": _quote()}),
        FakeEventStore(),
        volume_ratios=ratios,
        pools=pools,
        seals=seals,
    )
    result = await case.execute(now=NOW)
    assert (result.expired, result.evaluated, result.hits) == (1, 0, 0)
    assert ratios.calls == [] and pools.calls == [] and seals.calls == []


# ---------------------------------------------------------------- 适配器


class _FakePool:
    def __init__(self, result: ToolResult | None = None, error: Exception | None = None):
        self.result = result
        self.error = error
        self.calls: list[tuple] = []

    async def execute(self, trade_date=None, *, now=None) -> ToolResult:
        self.calls.append((trade_date, now))
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result


def _pool_ok(stocks: list[dict]) -> ToolResult:
    return ToolResult.ok_result({"stocks": stocks})


async def test_pool_adapter_zt_takes_precedence_and_zb_adds_broken_flag() -> None:
    zt = _FakePool(
        _pool_ok(
            [
                {"code": "600000", "name": "浦发银行", "break_count": 2},
                {"code": "000001", "name": "不在请求里", "break_count": 0},
            ]
        )
    )
    zb = _FakePool(
        _pool_ok(
            [
                {"code": "600000", "name": "炸板池名", "break_count": 9},
                {"code": "300750", "name": "宁德时代", "break_count": 1},
            ]
        )
    )
    adapter = MarketWatchPoolAdapter(zt, zb)  # type: ignore[arg-type]

    batch = await adapter.get_pool_states(["600000", "300750"], as_of=NOW)

    assert batch.zt_unavailable is False and batch.zb_unavailable is False
    assert set(batch.states) == {"600000", "300750"}
    limit_up = batch.states["600000"]
    assert limit_up.in_limit_up_pool and limit_up.in_broken_pool
    assert limit_up.name == "浦发银行"
    # zt 行上的 break_count 优先，不被 zb 行覆盖
    assert limit_up.break_count == 2
    broken_only = batch.states["300750"]
    assert not broken_only.in_limit_up_pool and broken_only.in_broken_pool
    assert broken_only.break_count is None and broken_only.name == "宁德时代"
    assert zt.calls == [(datetime(2026, 11, 20).date(), NOW)]
    assert zb.calls == [(datetime(2026, 11, 20).date(), NOW)]


async def test_pool_adapter_marks_each_unavailable_pool_independently() -> None:
    ok_zt = _FakePool(_pool_ok([{"code": "600000", "break_count": 0, "name": "甲"}]))
    missing_zb = _FakePool(ToolResult.missing("炸板池为空"))
    batch = await MarketWatchPoolAdapter(ok_zt, missing_zb).get_pool_states(  # type: ignore[arg-type]
        ["600000"], as_of=NOW
    )
    assert set(batch.states) == {"600000"}
    assert batch.states["600000"].in_limit_up_pool
    assert batch.zt_unavailable is False and batch.zb_unavailable is True

    missing_zt = _FakePool(ToolResult.missing("涨停池不可用"))
    ok_zb = _FakePool(_pool_ok([{"code": "600000", "break_count": 1}]))
    batch2 = await MarketWatchPoolAdapter(missing_zt, ok_zb).get_pool_states(  # type: ignore[arg-type]
        ["600000"], as_of=NOW
    )
    assert batch2.zt_unavailable is True and batch2.zb_unavailable is False
    assert batch2.states["600000"].in_broken_pool

    error_zt = _FakePool(error=DomainError("down"))
    error_zb = _FakePool(error=DomainError("down"))
    batch3 = await MarketWatchPoolAdapter(error_zt, error_zb).get_pool_states(  # type: ignore[arg-type]
        ["600000"], as_of=NOW
    )
    assert batch3.states == {}
    assert batch3.zt_unavailable is True and batch3.zb_unavailable is True


async def test_pool_adapter_non_dict_fact_is_unavailable_and_empty_codes_noop() -> None:
    bad = _FakePool(ToolResult.ok_result(["not", "a", "dict"]))
    batch = await MarketWatchPoolAdapter(bad, bad).get_pool_states(  # type: ignore[arg-type]
        ["600000"], as_of=NOW
    )
    assert batch.zt_unavailable and batch.zb_unavailable
    assert bad.calls and all(call[0] is not None for call in bad.calls)

    idle = _FakePool(_pool_ok([]))
    empty = await MarketWatchPoolAdapter(idle, idle).get_pool_states([], as_of=NOW)  # type: ignore[arg-type]
    assert empty == WatchPoolBatch()
    assert idle.calls == []


async def test_volume_ratio_adapter_maps_use_case() -> None:
    use_case = FakeVolumeRatiosUseCase({"600000": Decimal("3.2")})
    adapter = MarketWatchVolumeRatioAdapter(use_case)  # type: ignore[arg-type]
    assert await adapter.get_volume_ratios(["600000"]) == {"600000": Decimal("3.2")}
    assert use_case.calls == [["600000"]]
    assert await adapter.get_volume_ratios([]) == {}
    assert use_case.calls == [["600000"]]


async def test_seal_adapter_maps_rows_and_drops_invalid_ts_and_ratio() -> None:
    t1 = datetime(2026, 11, 20, 10, 0, tzinfo=CN_TZ)
    slots = FakeSealSlots(
        {
            "600000": [
                {"slot": "10:00", "ts": t1, "seal_ratio": Decimal("0.12")},
                {"slot": "11:00", "ts": "bad-ts", "seal_ratio": "0.05"},
                {"slot": "13:30", "ts": t1, "seal_ratio": "NaN"},
            ]
        }
    )
    adapter = MarketWatchSealAdapter(slots)  # type: ignore[arg-type]
    got = await adapter.get_seal_slots(["600000"], trade_date=t1.date())
    assert slots.calls == [(["600000"], t1.date())]
    assert got == {
        "600000": [
            WatchSealPoint(slot="10:00", ts=t1, seal_ratio=Decimal("0.12")),
            WatchSealPoint(slot="11:00", ts=None, seal_ratio=Decimal("0.05")),
            WatchSealPoint(slot="13:30", ts=t1, seal_ratio=None),
        ]
    }
    assert await adapter.get_seal_slots([], trade_date=t1.date()) == {}
    assert slots.calls == [(["600000"], t1.date())]


# ---------------------------------------------------------------- 生命周期


class LifecycleRepo(FakeAgentRepo):
    def __init__(self) -> None:
        super().__init__()
        self.deleted_cutoffs: list[datetime] = []
        self.commits = 0

    async def delete_expired_watch_items(self, *, cutoff: datetime) -> int:
        self.deleted_cutoffs.append(cutoff)
        kept: list[WatchItem] = []
        for item in self.watch:
            if item.expires_at is not None and item.expires_at <= cutoff:
                continue
            kept.append(item)
        deleted = len(self.watch) - len(kept)
        self.watch = kept
        return deleted

    async def commit(self) -> None:
        self.commits += 1


async def _seed(
    repo: LifecycleRepo,
    *,
    code: str,
    expires_at: datetime | None = NOW + timedelta(days=1),
    agent_id: UUID = AGENT,
    source: WatchSource = WatchSource.USER,
) -> WatchItem:
    return await repo.create_watch_item(
        agent_id=agent_id,  # type: ignore[arg-type]
        code=code,
        name="",
        source=source,
        expires_at=expires_at,
    )


async def test_list_watch_hides_expired_by_default_and_can_include() -> None:
    repo = LifecycleRepo()
    await _seed(repo, code="600000")
    await _seed(repo, code="000001", expires_at=NOW - timedelta(seconds=1))
    await _seed(repo, code="300750", expires_at=NOW)  # 恰在评估时刻 → 过期
    await _seed(repo, code="601318", expires_at=None)

    default = await ListWatch(repo).execute(agent_id=AGENT, now=NOW)
    assert [row["code"] for row in default] == ["600000", "601318"]

    history = await ListWatch(repo).execute(
        agent_id=AGENT, include_expired=True, now=NOW
    )
    assert [row["code"] for row in history] == ["600000", "000001", "300750", "601318"]

    scoped = await ListWatchForAgents(repo).execute(
        agents=[(AGENT, "交易员")], now=NOW
    )
    assert [row["code"] for row in scoped] == ["600000", "601318"]
    assert all(row["agent_name"] == "交易员" for row in scoped)

    scoped_history = await ListWatchForAgents(repo).execute(
        agents=[(AGENT, "交易员")], include_expired=True, now=NOW
    )
    assert len(scoped_history) == 4


async def test_add_watch_replaces_expired_same_code_and_rejects_active_duplicate() -> None:
    repo = LifecycleRepo()
    old = await _seed(repo, code="600000", expires_at=NOW - timedelta(hours=1))

    added = await AddWatch(repo).execute(
        agent_id=AGENT, code="600000", name="浦发银行", now=NOW
    )
    assert len(repo.watch) == 1
    assert repo.watch[0].id != old.id
    assert repo.watch[0].expires_at is not None and repo.watch[0].expires_at > NOW
    assert added["code"] == "600000"

    with pytest.raises(Conflict):
        await AddWatch(repo).execute(agent_id=AGENT, code="600000", now=NOW)


async def test_add_watch_quota_counts_only_active_items() -> None:
    repo = LifecycleRepo()
    for i in range(MAX_WATCH_ITEMS - 1):
        await _seed(repo, code=f"{600000 + i:06d}")
    for i in range(3):
        await _seed(
            repo,
            code=f"{1 + i:06d}",
            expires_at=NOW - timedelta(days=1),
        )

    # 总数已超过上限，但活跃项 MAX-1：过期项不占配额
    added = await AddWatch(repo).execute(agent_id=AGENT, code="300750", now=NOW)
    assert added["code"] == "300750"
    active = [
        item
        for item in repo.watch
        if item.expires_at is None or item.expires_at > NOW
    ]
    assert len(active) == MAX_WATCH_ITEMS

    with pytest.raises(Conflict):
        await AddWatch(repo).execute(agent_id=AGENT, code="688001", now=NOW)


async def test_purge_expired_watches_cutoff_commit_and_negative_retention() -> None:
    repo = LifecycleRepo()
    await _seed(repo, code="600001", expires_at=NOW - timedelta(days=8))
    await _seed(repo, code="600002", expires_at=NOW - timedelta(days=6))
    await _seed(repo, code="600003", expires_at=NOW + timedelta(days=1))
    await _seed(repo, code="600004", expires_at=None)
    # 个人自选行（agent_id=None）也在清理范围，不因无归属漏删
    personal = WatchItem(
        id=9001,
        agent_id=None,  # type: ignore[arg-type]
        code="600005",
        name="个人过期",
        source=WatchSource.USER,
        note="",
        created_at=NOW,
        expires_at=NOW - timedelta(days=9),
    )
    repo.watch.append(personal)

    deleted = await PurgeExpiredWatches(repo).execute(now=NOW, retention_days=7)

    assert deleted == 2
    assert repo.deleted_cutoffs == [NOW - timedelta(days=7)]
    assert repo.commits == 1
    assert [item.code for item in repo.watch] == ["600002", "600003", "600004"]

    with pytest.raises(InvalidArgument):
        await PurgeExpiredWatches(repo).execute(now=NOW, retention_days=-1)
    assert repo.commits == 1
