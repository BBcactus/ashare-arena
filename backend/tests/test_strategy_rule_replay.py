"""策略规则回放（item 640 S2）——纯领域单测。

覆盖：`ratio_price`、`resolve_limit_price`/`plan_buy_qty`/`plan_sell_qty` 意图计算、
`RuleReplayStrategy` 与 636 `DeclarativeStrategy` 等价场景、`recent` 有界窗口不越界、
Unknown 不触发、意图价格夹逼、`input` 增 spec_hash/feature_catalog_version/dsl_version。
"""

from __future__ import annotations

from datetime import date, time
from decimal import Decimal
from typing import Any

import pytest

from app.analysis.domain.intraday_replay import (
    RECENT_WINDOW_FRAMES,
    DecisionContext,
    DeclarativeStrategy,
    ExecutionParams,
    ReplayConfig,
    ReplayDay,
    ReplayFrame,
    ReplayInstrument,
    parse_intraday_replay_request,
    run_intraday_replay,
)
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import combine_cn
from app.shared.kernel.trading_rules import Side
from app.strategy.domain.rule_features import (
    FEATURE_CATALOG_VERSION,
    compute_features,
    feature_frame_from_replay_frame,
    feature_frame_from_ring_entry,
)
from app.strategy.domain.rule_gate import StrategySignal, build_shadow_snapshot
from app.strategy.domain.rule_intent import (
    plan_buy_qty,
    plan_sell_qty,
    ratio_price,
    resolve_limit_price,
)
from app.strategy.domain.rule_replay import RuleReplayStrategy
from app.strategy.domain.rule_spec import DSL_VERSION, spec_hash, validate_rule_spec
from app.trading.domain.models import BookLevel, BookView
from app.trading.domain.protection_pricing import ratio_price as protection_ratio_price

D1 = date(2026, 11, 2)
D2 = date(2026, 11, 3)
MAIN = "600000"


def _at(d: date, hms: str):
    return combine_cn(d, time.fromisoformat(hms))


def _frame(
    code: str,
    d: date,
    hms: str,
    price: str | None,
    *,
    volume: int | None = None,
    bid: str = "9.99",
    ask: str = "10.00",
    change_pct: str | None = None,
) -> ReplayFrame:
    ts = _at(d, hms)
    book = BookView(
        code=code,
        bids=(BookLevel(price=Decimal(bid), qty=2000),),
        asks=(BookLevel(price=Decimal(ask), qty=2000),),
        ts=ts,
        ingested_at=ts,
        trade_date=d,
        source="quote_book",
    )
    return ReplayFrame(
        code=code,
        ts=ts,
        price=Decimal(price) if price is not None else None,
        volume=volume,
        change_pct=Decimal(change_pct) if change_pct is not None else None,
        book=book,
        source="quote_tick+quote_book",
        ingested_at=ts,
        trade_date=d,
    )


def _day(d: date, frames: list[ReplayFrame], *, prev_close: str = "10.00") -> ReplayDay:
    return ReplayDay(
        trade_date=d,
        prev_closes={MAIN: Decimal(prev_close)},
        frames=tuple(frames),
        instruments={MAIN: ReplayInstrument(code=MAIN, name="浦发银行", is_st=False)},
    )


def _spec(**overrides: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "schema_version": 1,
        "dsl_version": DSL_VERSION,
        "feature_catalog_version": FEATURE_CATALOG_VERSION,
        "universe": {"codes": [MAIN]},
        "entry": {
            "window": {"start": "09:30", "end": "14:30"},
            "when": {"feature": "price", "op": "gt", "value": 0},
            "sizing_pct": 20,
        },
        "exit": {"time": "14:55"},
        "limits": {
            "max_entries_per_day": 3,
            "max_entries_per_code_per_day": 1,
            "max_orders_per_day": 6,
        },
        "binding": {"budget_id": 1, "playbook_key": "daban", "playbook_version": 1},
    }
    spec.update(overrides)
    return spec


def _normalized(spec: dict[str, Any]) -> dict[str, Any]:
    normalized, errors = validate_rule_spec(spec)
    assert errors == []
    assert normalized is not None
    return normalized


def _rule_strategy(spec: dict[str, Any]) -> RuleReplayStrategy:
    normalized = _normalized(spec)
    return RuleReplayStrategy(normalized, spec_hash(normalized))


def _run(days: list[ReplayDay], strategy: Any, **config_kwargs: Any) -> dict[str, Any]:
    config_kwargs.setdefault("let_ratio", 1.0)
    config_kwargs.setdefault("max_quote_age_seconds", 100000.0)
    config_kwargs.setdefault("max_book_age_seconds", 100000.0)
    config = ReplayConfig(initial_capital=Decimal(100000), **config_kwargs)
    return run_intraday_replay(days, strategy, config)


# ---------------------------------------------------------------------------
# ratio_price / 意图计算纯函数
# ---------------------------------------------------------------------------


def test_ratio_price_positive_negative_and_from_protection_module():
    assert ratio_price(Decimal("10.00"), Decimal(8)) == Decimal("10.80")
    assert ratio_price(Decimal("10.00"), Decimal(-5)) == Decimal("9.50")
    # 四舍五入到分
    assert ratio_price(Decimal("10.55"), Decimal(5)) == Decimal("11.08")
    # 与 protection 抽出的同一函数
    assert protection_ratio_price is ratio_price


def test_resolve_limit_price_buy_sell_and_clamping():
    assert resolve_limit_price(
        Side.BUY,
        Decimal("10.00"),
        10,
        Decimal("11.00"),
        Decimal("9.00"),
    ) == Decimal("10.01")
    # 涨停夹逼
    assert resolve_limit_price(
        Side.BUY,
        Decimal("10.99"),
        50,
        Decimal("11.00"),
        Decimal("9.00"),
    ) == Decimal("11.00")
    # 卖：减 bps，跌停夹逼
    assert resolve_limit_price(
        Side.SELL,
        Decimal("10.00"),
        10,
        Decimal("11.00"),
        Decimal("9.00"),
    ) == Decimal("9.99")
    assert resolve_limit_price(
        Side.SELL,
        Decimal("9.01"),
        50,
        Decimal("11.00"),
        Decimal("9.00"),
    ) == Decimal("9.00")


def test_plan_buy_qty_lot_alignment_and_cash_walkdown():
    # 100000 × 20% = 20000；10.00 → 2000 股（主板 100 步长）
    assert plan_buy_qty(Decimal(100000), Decimal("10.00"), 20, MAIN, Decimal(100000)) == 2000
    # 可用资金不足：只够买 100 股（含佣金与过户费）
    assert plan_buy_qty(Decimal(100000), Decimal("10.00"), 20, MAIN, Decimal(1010)) == 100
    assert plan_buy_qty(Decimal(100000), Decimal("10.00"), 20, MAIN, Decimal(1005)) == 0
    # 买不起一手 → 0
    assert plan_buy_qty(Decimal(100000), Decimal("10.00"), 20, MAIN, Decimal(500)) == 0
    # 权益非法 → 0
    assert plan_buy_qty(None, Decimal("10.00"), 20, MAIN, Decimal(100000)) == 0
    assert plan_buy_qty(Decimal(100000), Decimal("10.00"), 20, MAIN, Decimal(-1)) == 0


def test_plan_sell_qty_min_of_attributed_and_sellable():
    assert plan_sell_qty(500, 300) == 300
    assert plan_sell_qty(200, 1000) == 200
    assert plan_sell_qty(0, 100) == 0
    assert plan_sell_qty(100, -5) == 0


# ---------------------------------------------------------------------------
# recent 有界帧窗口 / Unknown / 特征不越界
# ---------------------------------------------------------------------------


def test_compute_features_ignores_frames_after_now():
    now = _at(D1, "09:31:00")
    frames = [
        _frame(MAIN, D1, "09:30:00", "10.00", volume=1000),
        _frame(MAIN, D1, "09:30:30", "10.10", volume=1600),
        _frame(MAIN, D1, "09:31:00", "10.20", volume=2000),
        # 未来帧（不应读取）
        _frame(MAIN, D1, "09:32:00", "99.99", volume=999999),
    ]
    features = compute_features(
        MAIN,
        now,
        [feature_frame_from_replay_frame(f) for f in frames],
    )
    assert features["price"] == Decimal("10.20")
    assert features["high_day"] is None  # ReplayFrame 无 high 字段，保持 Unknown
    assert features["ret_30s"] == Decimal("0.990099")

    earlier = compute_features(
        MAIN,
        _at(D1, "09:30:30"),
        [feature_frame_from_replay_frame(f) for f in frames],
    )
    assert earlier["price"] == Decimal("10.10")
    assert earlier["ret_30s"] == Decimal("1.000000")


def test_decision_context_recent_window_is_bounded_and_visible_only():
    frames = [
        _frame(MAIN, D1, "09:30:00", "10.00"),
        *[_frame(MAIN, D1, "09:31:00", "10.01") for _ in range(5)],
        _frame(MAIN, D1, "09:40:00", "10.50"),
    ]
    day = _day(D1, frames)
    captured: dict[str, Any] = {}

    class Probe:
        kind = "probe"
        name = "probe"
        synthetic = True

        def decision_times(self, _day: ReplayDay):
            return (time(9, 32),)

        def on_time(self, ctx: DecisionContext, _day: ReplayDay) -> list[Any]:
            if ctx.now == _at(D1, "09:32:00"):
                captured["recent"] = ctx.recent
                captured["now"] = ctx.now
            return []

    run_intraday_replay([day], Probe(), ReplayConfig(initial_capital=Decimal(100000)))
    recent = captured["recent"][MAIN]
    # 09:32 时只见 09:30 + 09:31 共 6 帧，09:40 未来帧不可见
    assert len(recent) == 6
    assert all(f.ts <= captured["now"] for f in recent)
    assert recent[-1].price == Decimal("10.01")


def test_recent_window_caps_at_120_frames_in_engine():
    frames = [_frame(MAIN, D1, f"09:{30 + i // 60:02d}:{i % 60:02d}", "10.00") for i in range(150)]
    frames = [
        ReplayFrame(
            code=MAIN,
            ts=_at(D1, "09:30:00"),
            price=Decimal("10.00"),
            book=None,
            source="quote_tick",
            ingested_at=_at(D1, "09:30:00"),
            trade_date=D1,
        )
        for _ in range(RECENT_WINDOW_FRAMES + 10)
    ]
    # 用递增 ts 生成 130 帧
    base = _at(D1, "09:30:00")
    from datetime import timedelta

    frames = [
        ReplayFrame(
            code=MAIN,
            ts=base + timedelta(seconds=i),
            price=Decimal("10.00"),
            book=None,
            source="quote_tick",
            ingested_at=base + timedelta(seconds=i),
            trade_date=D1,
        )
        for i in range(RECENT_WINDOW_FRAMES + 10)
    ]
    day = _day(D1, frames)
    captured: dict[str, Any] = {}

    class Probe:
        kind = "probe"
        name = "probe"
        synthetic = True

        def decision_times(self, _day: ReplayDay):
            return (time(9, 33),)

        def on_time(self, ctx: DecisionContext, _day: ReplayDay) -> list[Any]:
            captured["len"] = len(ctx.recent[MAIN])
            captured["first"] = ctx.recent[MAIN][0].ts
            return []

    run_intraday_replay([day], Probe(), ReplayConfig(initial_capital=Decimal(100000)))
    assert captured["len"] == RECENT_WINDOW_FRAMES
    assert captured["len"] == 120
    assert captured["first"] == base + timedelta(seconds=10)


def test_unknown_feature_never_triggers_entry():
    spec = _spec(
        entry={
            "window": {"start": "09:30", "end": "14:30"},
            "when": {"feature": "market_temperature_score", "op": "gt", "value": 10},
            "sizing_pct": 20,
        }
    )
    day = _day(
        D1,
        [
            _frame(MAIN, D1, "09:30:00", "10.00"),
            _frame(MAIN, D1, "09:31:00", "10.10"),
        ],
    )
    result = _run([day], _rule_strategy(spec))
    assert result["summary"]["orders_submitted"] == 0
    assert result["summary"]["fills"] == 0


# ---------------------------------------------------------------------------
# RuleReplayStrategy：入场/退出/保护/输入元数据
# ---------------------------------------------------------------------------


def test_rule_replay_strategy_enters_and_input_carries_rule_metadata():
    spec = _spec()
    strategy = _rule_strategy(spec)
    day = _day(
        D1,
        [
            _frame(MAIN, D1, "09:30:00", "10.00", volume=1000),
            _frame(MAIN, D1, "09:31:00", "10.05", volume=1500),
        ],
    )
    result = _run([day], strategy)
    assert result["summary"]["orders_submitted"] == 1
    assert result["summary"]["fills"] == 1
    inp = result["input"]
    assert inp["spec_hash"] == strategy.spec_hash
    assert inp["feature_catalog_version"] == FEATURE_CATALOG_VERSION
    assert inp["dsl_version"] == DSL_VERSION
    assert result["strategy"]["kind"] == "rule"


def test_rule_replay_matches_declarative_equivalent_scenario():
    """同参数下 RuleReplayStrategy 与 DeclarativeStrategy 产出一致成交。"""
    frames_d1 = [
        _frame(MAIN, D1, "09:30:00", "10.00"),
        _frame(MAIN, D1, "09:45:00", "10.10"),
        _frame(MAIN, D1, "14:55:00", "10.20"),
    ]
    frames_d2 = [
        _frame(MAIN, D2, "09:30:00", "10.30"),
        _frame(MAIN, D2, "14:55:00", "10.40"),
    ]
    days = [
        _day(D1, frames_d1, prev_close="10.00"),
        _day(D2, frames_d2, prev_close="10.20"),
    ]
    spec = _spec(
        entry={
            "window": {"start": "09:30", "end": "14:30"},
            "when": {"feature": "price", "op": "gt", "value": 0},
            "sizing_pct": 20,
        },
        exit={"time": "14:55"},
        protect={"stop_loss_pct": 50, "take_profit_pct": 50},
        limits={
            "max_entries_per_day": 3,
            "max_entries_per_code_per_day": 1,
            "max_orders_per_day": 6,
        },
    )
    spec["entry"]["when"] = {"feature": "price", "op": "lt", "value": 10.15}
    rule = _rule_strategy(spec)
    declarative = DeclarativeStrategy(
        name="rule-equivalent",
        params=ExecutionParams(
            sizing_pct=20,
            entry_start=time(9, 30),
            entry_end=time(14, 30),
            exit_time=time(14, 55),
            trigger="none",
            max_positions=1,
        ),
        universe_codes=(MAIN,),
    )
    config_kwargs = {"max_book_age_seconds": 100000.0, "max_quote_age_seconds": 100000.0}
    rule_result = _run(days, rule, **config_kwargs)
    dec_result = _run(days, declarative, **config_kwargs)
    assert rule_result["summary"]["orders_submitted"] == dec_result["summary"]["orders_submitted"]
    assert rule_result["summary"]["fills"] == dec_result["summary"]["fills"]
    assert [f["price"] for f in rule_result["fills"]] == [f["price"] for f in dec_result["fills"]]
    assert [f["qty"] for f in rule_result["fills"]] == [f["qty"] for f in dec_result["fills"]]
    assert rule_result["summary"]["final_equity"] == dec_result["summary"]["final_equity"]


def test_rule_replay_protect_stop_loss_and_take_profit_reasons():
    spec = _spec(
        entry={
            "window": {"start": "09:30", "end": "14:30"},
            "when": {"feature": "ret_30s", "op": "gt", "value": 1},
            "sizing_pct": 20,
        },
        exit=None,
        protect={"stop_loss_pct": 5},
        limits={
            "max_entries_per_day": 3,
            "max_entries_per_code_per_day": 1,
            "max_orders_per_day": 6,
        },
    )
    day1 = _day(
        D1,
        [
            _frame(MAIN, D1, "09:30:00", "10.00"),
            _frame(MAIN, D1, "09:31:00", "10.20"),
        ],
    )
    day2 = _day(
        D2,
        [
            _frame(MAIN, D2, "09:30:00", "9.80"),
            _frame(MAIN, D2, "09:31:00", "9.40"),
        ],
        prev_close="10.20",
    )
    result = _run([day1, day2], _rule_strategy(spec))
    assert result["summary"]["fills"] == 2
    sell_orders = [o for o in result["orders"] if o["side"] == "sell"]
    assert sell_orders and sell_orders[0]["reason"].startswith("rule:protect.stop_loss")


def test_rule_replay_intent_price_is_clamped_to_limit_down_on_sell():
    spec = _spec(
        entry={
            "window": {"start": "09:30", "end": "09:35"},
            "when": {"feature": "price", "op": "lt", "value": 10.15},
            "sizing_pct": 20,
        },
        exit={
            "when": {"feature": "price", "op": "lt", "value": 9.5},
            "price_offset_bps": 500,
        },
        protect=None,
        limits={
            "max_entries_per_day": 3,
            "max_entries_per_code_per_day": 1,
            "max_orders_per_day": 6,
        },
    )
    day1 = _day(D1, [_frame(MAIN, D1, "09:30:00", "10.00")])
    day2 = _day(
        D2,
        [
            _frame(MAIN, D2, "09:30:00", "9.01"),
            _frame(MAIN, D2, "09:31:00", "9.05"),
        ],
        prev_close="10.00",
    )
    result = _run([day1, day2], _rule_strategy(spec))
    sell_orders = [o for o in result["orders"] if o["side"] == "sell"]
    assert sell_orders, result["orders"]
    # 跌停价 9.00；9.01 × (1 - 5%) = 8.56 被夹到 9.00
    assert Decimal(str(sell_orders[0]["price"])) == Decimal("9.00")


def test_rule_replay_strategy_rejects_invalid_spec_and_exposes_warnings():
    with pytest.raises(InvalidArgument) as excinfo:
        RuleReplayStrategy({"schema_version": 999}, "deadbeef")
    assert excinfo.value.code == "strategy.rule.invalid_spec"

    spec = _spec(
        entry={
            "window": {"start": "09:30", "end": "14:30"},
            "when": {"feature": "market_temperature_score", "op": "gt", "value": 1},
            "sizing_pct": 20,
        }
    )
    strategy = _rule_strategy(spec)
    warnings = strategy.replay_warnings()
    assert warnings and warnings[0]["code"] == "feature.replay_unavailable"


# ---------------------------------------------------------------------------
# parse_intraday_replay_request：kind="rule" 与 input 元数据
# ---------------------------------------------------------------------------


def test_parse_request_accepts_rule_kind():
    spec = _spec()
    normalized = _normalized(spec)
    request = parse_intraday_replay_request(
        {
            "start_date": "2026-11-02",
            "end_date": "2026-11-03",
            "codes": [MAIN],
            "strategy": {
                "kind": "rule",
                "rule_spec": normalized,
                "spec_hash": spec_hash(normalized),
            },
            "config": {"initial_capital": 100000},
        }
    )
    assert request.strategy.kind == "rule"
    assert request.strategy.rule_spec == normalized
    assert request.strategy.spec_hash == spec_hash(normalized)


def test_parse_request_rule_requires_spec_and_hash_and_rejects_other_fields():
    base = {
        "start_date": "2026-11-02",
        "end_date": "2026-11-03",
        "codes": [MAIN],
        "config": {"initial_capital": 100000},
    }
    with pytest.raises(InvalidArgument):
        parse_intraday_replay_request(
            {**base, "strategy": {"kind": "rule", "rule_spec": _normalized(_spec()), "spec_hash": ""}}
        )
    with pytest.raises(InvalidArgument):
        parse_intraday_replay_request(
            {
                **base,
                "strategy": {
                    "kind": "rule",
                    "rule_spec": _normalized(_spec()),
                    "spec_hash": "x",
                    "params": {"sizing_pct": 10},
                },
            }
        )
    with pytest.raises(InvalidArgument):
        parse_intraday_replay_request(
            {**base, "strategy": {"kind": "declarative", "rule_spec": _normalized(_spec())}}
        )


# ---------------------------------------------------------------------------
# 影子记录结构（domain 纯函数）
# ---------------------------------------------------------------------------


def test_build_shadow_snapshot_and_signal_payload_shapes():
    features = {"price": Decimal("10.05"), "ret_30s": Decimal("0.5"), "bid1": None}
    snapshot = build_shadow_snapshot(
        quote={"price": "10.05", "as_of": "2026-11-02T09:30:00+08:00"},
        features=features,
        market_ctx={
            "market_temperature_score": None,
            "sector_temperature_score": None,
            "feature_catalog_version": FEATURE_CATALOG_VERSION,
            "dsl_version": DSL_VERSION,
            "frame_lookback_seconds": 360,
        },
        decision={
            "leg": "b",
            "rule_key": "rule_abcd1234",
            "version": 1,
            "spec_hash": "0123456789ab",
            "entry_window": {"start": "09:30", "end": "14:30"},
        },
    )
    assert snapshot["shadow_mode"] is True
    assert snapshot["features"]["price"] == "10.05"
    assert snapshot["features"]["bid1"] is None
    assert snapshot["decision"]["leg"] == "b"
    assert snapshot.get("snapshot_truncated") is None

    from uuid import uuid4

    signal = StrategySignal(
        id=1,
        version_id=10,
        rule_id=2,
        account_id=uuid4(),
        code=MAIN,
        trade_date=D1,
        fire_seq=1,
        leg="b",
        mode="shadow",
        status="shadow",
        idempotency_key="srule:10:600000:20261102:1:b",
        order_id=None,
        reject_code=None,
        ref_price=Decimal("10.05"),
        intent_price=None,
        intent_qty=None,
        sizing_pct=None,
        features=features,
        snapshot=snapshot,
        as_of=_at(D1, "09:30:00"),
        created_at=_at(D1, "09:30:00"),
        updated_at=_at(D1, "09:30:00"),
        placed_at=None,
        settled_at=None,
    )
    payload = signal.to_payload()
    assert payload["mode"] == "shadow"
    assert payload["leg"] == "b"
    assert payload["fire_seq"] == 1


def test_build_shadow_snapshot_truncates_oversized_features():
    big_features = {f"f{i}": "x" * 200 for i in range(200)}
    snapshot = build_shadow_snapshot(
        quote={"price": "10.00"},
        features=big_features,
        market_ctx={"feature_catalog_version": FEATURE_CATALOG_VERSION, "dsl_version": DSL_VERSION},
        decision={"leg": "b", "rule_key": "rule_abcd1234", "version": 1, "spec_hash": "0123456789ab"},
    )
    assert snapshot["snapshot_truncated"] is True
    assert snapshot["features"] == {}
    assert snapshot["quote"]["price"] == "10.00"


# ---------------------------------------------------------------------------
# 审查修复回归（#2 特征目录/实时回放一致性、#17 spec_hash 回算校验）
# ---------------------------------------------------------------------------


def test_rule_replay_rejects_mismatched_spec_hash():
    normalized = _normalized(_spec())
    with pytest.raises(InvalidArgument) as excinfo:
        RuleReplayStrategy(normalized, "0" * 64)
    assert excinfo.value.code == "strategy.gate.spec_hash_mismatch"
    # 传入版本 spec 算出的 canonical hash 才放行
    strategy = RuleReplayStrategy(normalized, spec_hash(normalized))
    assert strategy.spec_hash == spec_hash(normalized)


def _feature_frames_replay(now_hms: str = "09:33:00") -> tuple[list[ReplayFrame], Any]:
    """7 帧覆盖 180s：价格 10.00→10.20，量能递增，盘口 9.99/10.00 恒定。"""
    times = ["09:30:00", "09:30:30", "09:31:00", "09:31:30", "09:32:00", "09:32:30", "09:33:00"]
    prices = ["10.00", "10.02", "10.05", "10.08", "10.12", "10.16", "10.20"]
    volumes = [10000, 10200, 10500, 10800, 11500, 12100, 13000]
    frames = [
        _frame(MAIN, D1, hms, price, volume=volume, change_pct="2.0")
        for hms, price, volume in zip(times, prices, volumes, strict=True)
    ]
    return frames, _at(D1, now_hms)


def _replay_context(now: Any, frames: list[ReplayFrame]) -> DecisionContext:
    from app.trading.domain.models import QuoteView

    quote = QuoteView(
        code=MAIN,
        name="浦发银行",
        price=frames[-1].price or Decimal("10.00"),
        prev_close=Decimal("10.00"),
        limit_up=Decimal("11.00"),
        limit_down=Decimal("9.00"),
        as_of=now,
        ingested_at=now,
        trade_date=D1,
    )
    return DecisionContext(
        now=now,
        trade_date=D1,
        day_index=0,
        day_regime=None,
        latest={},
        quotes={MAIN: quote},
        positions={},
        open_buy_codes=frozenset(),
        open_sell_codes=frozenset(),
        cash=Decimal(100000),
        available_cash=Decimal(100000),
        equity=Decimal(100000),
        orders_today=0,
        first_prices={},
        recent={MAIN: tuple(frames)},
    )


def _realtime_feature_frames(frames: list[ReplayFrame]) -> list[Any]:
    """把等价回放帧转成实时 ring 帧（同价同量同盘口；tick.high/low 用日内累计口径）。"""
    from app.marketdata.domain.models import DepthLevel
    from app.marketdata.domain.quote_stream import RingEntry, StreamBook, StreamTick

    entries = []
    for seq, frame in enumerate(frames, start=1):
        assert frame.book is not None
        tick = StreamTick(
            code=MAIN,
            price=frame.price or Decimal(0),
            change_pct=Decimal("2.0"),
            volume=frame.volume or 0,
            amount=Decimal(0),
            open=Decimal("10.00"),
            high=Decimal("10.50"),
            low=Decimal("9.95"),
            prev_close=Decimal("10.00"),
            limit_up=Decimal("11.00"),
            limit_down=Decimal("9.00"),
            as_of=frame.ts,
        )
        book = StreamBook(
            code=MAIN,
            bids=tuple(DepthLevel(price=level.price, qty=level.qty) for level in frame.book.bids),
            asks=tuple(DepthLevel(price=level.price, qty=level.qty) for level in frame.book.asks),
            as_of=frame.ts,
        )
        entries.append(
            RingEntry(
                seq=seq,
                trade_date=D1,
                ts=frame.ts,
                as_of=frame.ts,
                tick=tick,
                book=book,
            )
        )
    return [feature_frame_from_ring_entry(entry) for entry in entries]


def test_rule_replay_features_match_catalog_and_realtime_formula():
    from app.strategy.domain.rule_features import (
        FEATURE_CATALOG,
        REPLAY_UNAVAILABLE_FEATURES,
    )

    frames, now = _feature_frames_replay()
    strategy = _rule_strategy(_spec())
    replay_features = strategy._features(_replay_context(now, frames), MAIN)

    # 目录里回放可用的特征必须都有值（不得静默 Unknown）；回放不可用的恒 None
    for name, spec_item in FEATURE_CATALOG.items():
        if spec_item.replay:
            assert replay_features[name] is not None, f"{name} 回放可用但为 None"
        else:
            assert replay_features[name] is None, f"{name} 回放不可用却算出了值"
    assert REPLAY_UNAVAILABLE_FEATURES == {
        "market_temperature_score",
        "sector_temperature_score",
    }

    # 实时路径：同一组帧经 ring 转换 + 633 温度快照，全部 18 项有值
    re_entries = _realtime_feature_frames(frames)
    assert isinstance(re_entries[0], object)
    realtime_features = compute_features(
        MAIN,
        now,
        re_entries,
        {
            "market_temperature_score": "60",
            "sector_temperature_score": "55",
            "stock_microstructure_score": "70",
        },
    )
    for name in FEATURE_CATALOG:
        assert realtime_features[name] is not None, f"{name} 实时可用但为 None"

    # 同公式：回放与实时共用 compute_features；high_day/low_day 口径不同
    # （实时取上游 tick 日内高/低 10.50/9.95；回放取可见帧累计高/低 10.20/10.00）
    for name in FEATURE_CATALOG:
        if name in {
            "high_day",
            "low_day",
            "market_temperature_score",
            "sector_temperature_score",
            "stock_microstructure_score",
        }:
            continue
        assert replay_features[name] == realtime_features[name], name
    assert replay_features["high_day"] == Decimal("10.20")
    assert replay_features["low_day"] == Decimal("10.00")
    # 回放 stock_microstructure_score 由可见帧走 633 纯领域函数现算（与实时同函数）
    from app.marketdata.domain.market_temperature import (
        TempBook,
        TempTick,
        stock_microstructure_score_from_micro,
    )
    from app.marketdata.domain.models import DepthLevel

    ticks = [
        TempTick(
            ts=frame.ts,
            price=frame.price or Decimal(0),
            change_pct=Decimal("2.0"),
            volume=frame.volume or 0,
            amount=Decimal(0),
            limit_up=Decimal("11.00"),
        )
        for frame in frames
    ]
    books = [
        TempBook(
            ts=frame.ts,
            bids=tuple(DepthLevel(price=level.price, qty=level.qty) for level in frame.book.bids),
            asks=tuple(DepthLevel(price=level.price, qty=level.qty) for level in frame.book.asks),
        )
        for frame in frames
        if frame.book is not None
    ]
    expected_stock = stock_microstructure_score_from_micro(
        __import__(
            "app.marketdata.domain.market_temperature", fromlist=["compute_microstructure"]
        ).compute_microstructure(ticks=ticks, books=books, window_seconds=180, now=now)
    )
    assert expected_stock is not None
    assert replay_features["stock_microstructure_score"] == expected_stock
    # 实时传了 633 温度快照时以快照为准
    assert realtime_features["market_temperature_score"] == Decimal(60)
    assert realtime_features["sector_temperature_score"] == Decimal(55)
    assert realtime_features["stock_microstructure_score"] == Decimal(70)


def test_rule_replay_high_low_only_uses_visible_frames():
    frames, now = _feature_frames_replay()
    future = _frame(MAIN, D1, "09:34:00", "11.11", volume=99999, change_pct="11.1")
    strategy = _rule_strategy(_spec())
    # recent 里混入未来帧（09:34 > now 09:33）：不得进入特征或运行高低
    ctx = _replay_context(now, [*frames, future])
    features = strategy._features(ctx, MAIN)
    assert features["price"] == Decimal("10.20")
    assert features["high_day"] == Decimal("10.20")
    assert features["low_day"] == Decimal("10.00")
    assert strategy._day_high[MAIN] == Decimal("10.20")
    assert strategy._day_low[MAIN] == Decimal("10.00")
    # 下一决策时点（09:34）才看到新帧
    later = _replay_context(_at(D1, "09:34:00"), [*frames, future])
    features_later = strategy._features(later, MAIN)
    assert features_later["high_day"] == Decimal("11.11")
    assert features_later["price"] == Decimal("11.11")
