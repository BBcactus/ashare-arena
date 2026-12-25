"""规则回放策略 `RuleReplayStrategy`（item 640 S2，设计 §10）。

纯函数式策略：只读 `DecisionContext`（含 `recent` 有界帧窗口，仅 `ts <= 决策时点`
的可见帧），按 `strategy-features.v1` 计算特征、`rule_condition` 三值求值、
`rule_intent` 生成 `OrderIntent`（价格/手数/保护价与实盘同源，不读未来）。

- 入场：`entry.window` 内、冷却已过、日/代码次数与订单上限未满、`entry.when`
  求值严格 `True`（`False`/`Unknown` 均不触发）；限价用 `resolve_limit_price` 夹在
  涨跌停内；手数用 `plan_buy_qty` 与 636 `_submit` 同公式。
- 退出：`protect` 止损/止盈用 `ratio_price` 与 OCO 同公式模拟（价 <= 止损价 /
  价 >= 止盈价）；`exit.when` 求值 `True`；`exit.time` 到点后每代码每日一次；
  同代码退出受 `exit.cooldown_seconds` 节流。
- 回放里无法同步得知撮合结果，冷却与计数按「意图发出」记账（与实盘差异记入
  `docs/design/intraday-strategy-execution.md` 口径差异；门槛只用来筛掉明显不成立的规则）。

纯领域模块：不读 IO、不读时钟、不随机。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import time
from decimal import Decimal
from typing import Any

from app.analysis.domain.intraday_replay import (
    DecisionContext,
    OrderIntent,
    ReplayDay,
    ReplayFrame,
)
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.trading_rules import Side
from app.strategy.domain.rule_condition import evaluate_condition
from app.strategy.domain.rule_features import (
    FEATURE_CATALOG_VERSION,
    FeatureFrame,
    compute_features,
    feature_frame_from_replay_frame,
)
from app.strategy.domain.rule_intent import (
    plan_buy_qty,
    plan_sell_qty,
    ratio_price,
    resolve_limit_price,
)
from app.strategy.domain.rule_spec import (
    DSL_VERSION,
    RuleSpecError,
    in_entry_window,
    validate_rule_spec,
)
from app.strategy.domain.rule_spec import spec_hash as compute_spec_hash


@dataclass(slots=True)
class _CodeState:
    last_entry_at: Any = None
    last_exit_at: Any = None


def _parse_hhmm(value: str) -> time:
    hour, _, minute = value.partition(":")
    return time(int(hour), int(minute))


class RuleReplayStrategy:
    """`strategy.kind = "rule"` 的回放策略（实现 636 `ReplayStrategy` 协议）。"""

    kind = "rule"
    synthetic = False

    def __init__(
        self,
        rule_spec: Mapping[str, Any],
        spec_hash: str,
        *,
        name: str | None = None,
    ) -> None:
        normalized, errors = validate_rule_spec(dict(rule_spec))
        if normalized is None or errors:
            error_dicts = [
                err.to_dict() if isinstance(err, RuleSpecError) else dict(err)
                for err in errors
            ]
            detail = "; ".join(
                f"{err.get('path')}: {err.get('code')}" for err in error_dicts[:3]
            )
            raise InvalidArgument(
                f"rule 回放 spec 未通过静态校验（{detail}）",
                code="strategy.rule.invalid_spec",
                detail={"errors": error_dicts},
            )
        computed_hash = compute_spec_hash(normalized)
        if spec_hash != computed_hash:
            raise InvalidArgument(
                "rule 回放 spec_hash 与 rule_spec 不一致（实际执行 spec 必须与版本校验时一致）",
                code="strategy.gate.spec_hash_mismatch",
                detail={"expected": computed_hash, "provided": str(spec_hash)},
            )
        self.name = name or "rule"
        self.spec = normalized
        self.spec_hash = computed_hash
        self.feature_catalog_version = FEATURE_CATALOG_VERSION
        self.dsl_version = DSL_VERSION
        self.playbook_key = None
        self._day_key: Any = None
        self._entries_today = 0
        self._orders_today = 0
        self._entries_by_code: dict[str, int] = {}
        self._states: dict[str, _CodeState] = {}
        self._time_exit_done: set[str] = set()
        #: 当日已见可见帧的 running high/low（回放帧本身没有日高/日低；按可见帧累计，不读未来）。
        self._day_high: dict[str, Decimal] = {}
        self._day_low: dict[str, Decimal] = {}

    # ---------------------------------------------------------------- protocol
    def replay_warnings(self) -> list[dict[str, str]]:
        """规则引用了回放不可用特征时的告警（与 S1 `replay_warnings` 同口径）。"""
        from app.strategy.domain.rule_spec import replay_warnings

        return replay_warnings(self.spec)

    def decision_times(self, day: ReplayDay) -> tuple[time, ...]:
        del day
        entry = self.spec["entry"]
        out: list[time] = [
            _parse_hhmm(entry["window"]["start"]),
            _parse_hhmm(entry["window"]["end"]),
        ]
        exit_spec = self.spec.get("exit")
        if exit_spec and exit_spec.get("time"):
            out.append(_parse_hhmm(exit_spec["time"]))
        return tuple(dict.fromkeys(out))

    def on_time(self, ctx: DecisionContext, day: ReplayDay) -> list[OrderIntent]:
        del day
        self._roll_day(ctx)
        intents: list[OrderIntent] = []
        intents.extend(self._entry_intents(ctx))
        intents.extend(self._exit_intents(ctx))
        return intents

    # ---------------------------------------------------------------- internals
    def _roll_day(self, ctx: DecisionContext) -> None:
        if self._day_key == ctx.trade_date:
            return
        self._day_key = ctx.trade_date
        self._entries_today = 0
        self._orders_today = 0
        self._entries_by_code = {}
        self._time_exit_done = set()
        self._states = {}
        self._day_high = {}
        self._day_low = {}

    def _code_state(self, code: str) -> _CodeState:
        state = self._states.get(code)
        if state is None:
            state = _CodeState()
            self._states[code] = state
        return state

    def _frames(self, ctx: DecisionContext, code: str) -> tuple[FeatureFrame, ...]:
        quote = ctx.quotes.get(code)
        limit_up = quote.limit_up if quote is not None else None
        limit_down = quote.limit_down if quote is not None else None
        raw = ctx.recent.get(code, ())
        high = self._day_high.get(code)
        low = self._day_low.get(code)
        for frame in raw:
            if not isinstance(frame, ReplayFrame) or frame.price is None:
                continue
            if frame.price <= 0 or frame.ts > ctx.now:
                continue
            if high is None or frame.price > high:
                high = frame.price
            if low is None or frame.price < low:
                low = frame.price
        if high is not None:
            self._day_high[code] = high
        if low is not None:
            self._day_low[code] = low
        return tuple(
            feature_frame_from_replay_frame(
                frame,
                limit_up=limit_up,
                limit_down=limit_down,
                high=self._day_high.get(code),
                low=self._day_low.get(code),
            )
            for frame in raw
            if isinstance(frame, ReplayFrame)
        )

    def _features(
        self, ctx: DecisionContext, code: str
    ) -> dict[str, Decimal | None]:
        # 回放无 633 市场/板块历史 as-of 温度快照（market/sector 温度恒 Unknown）；
        # 个股微观结构分由 compute_features 用同一组可见帧走 633 纯领域函数现算。
        return compute_features(code, ctx.now, self._frames(ctx, code), None)

    def _in_entry_window(self, ctx: DecisionContext) -> bool:
        window = self.spec["entry"]["window"]
        moment = ctx.now.timetz() if ctx.now.tzinfo is not None else ctx.now.time()
        return in_entry_window(window, moment.replace(tzinfo=None).strftime("%H:%M"))

    @staticmethod
    def _seconds_since(now: Any, then: Any) -> float | None:
        if then is None:
            return None
        return (now - then).total_seconds()

    def _entry_intents(self, ctx: DecisionContext) -> list[OrderIntent]:
        entry = self.spec["entry"]
        limits = self.spec["limits"]
        max_entries = int(limits["max_entries_per_day"])
        max_per_code = int(limits["max_entries_per_code_per_day"])
        max_orders = int(limits["max_orders_per_day"])
        cooldown = int(entry["cooldown_seconds"])
        sizing_pct = entry["sizing_pct"]
        offset_bps = entry["price_offset_bps"]

        if not self._in_entry_window(ctx):
            return []
        out: list[OrderIntent] = []
        for code in self.spec["universe"]["codes"]:
            if self._orders_today >= max_orders or self._entries_today >= max_entries:
                break
            if self._entries_by_code.get(code, 0) >= max_per_code:
                continue
            state = self._code_state(code)
            elapsed = self._seconds_since(ctx.now, state.last_entry_at)
            if elapsed is not None and elapsed < cooldown:
                continue
            quote = ctx.quotes.get(code)
            if quote is None or quote.price is None or quote.price <= 0:
                continue
            price = resolve_limit_price(
                Side.BUY,
                quote.price,
                offset_bps,
                quote.limit_up,
                quote.limit_down,
            )
            if price <= 0:
                continue
            # 涨停不追（设计 §6.4 入场评估口径）
            if quote.limit_up is not None and quote.price >= quote.limit_up:
                continue
            features = self._features(ctx, code)
            if evaluate_condition(entry["when"], features) is not True:
                continue
            qty = plan_buy_qty(
                ctx.equity, price, sizing_pct, code, ctx.available_cash
            )
            if qty <= 0:
                continue
            out.append(
                OrderIntent(
                    code=code,
                    side=Side.BUY,
                    qty=qty,
                    price=price,
                    price_offset_bps=offset_bps,
                    reason="rule:entry",
                )
            )
            state.last_entry_at = ctx.now
            self._entries_today += 1
            self._entries_by_code[code] = self._entries_by_code.get(code, 0) + 1
            self._orders_today += 1
        return out

    def _exit_intents(self, ctx: DecisionContext) -> list[OrderIntent]:
        exit_spec = self.spec.get("exit") or {}
        protect = self.spec.get("protect") or {}
        limits = self.spec["limits"]
        max_orders = int(limits["max_orders_per_day"])
        offset_bps = exit_spec.get("price_offset_bps", 0)
        cooldown = int(exit_spec.get("cooldown_seconds", 60))
        exit_time = (
            _parse_hhmm(exit_spec["time"]) if exit_spec.get("time") else None
        )
        now_t = ctx.now.timetz().replace(tzinfo=None) if ctx.now.tzinfo else ctx.now.time()

        out: list[OrderIntent] = []
        for code in sorted(ctx.positions):
            if self._orders_today >= max_orders:
                break
            position = ctx.positions[code]
            if position.qty_total <= 0 or position.sellable_qty <= 0:
                continue
            if code in ctx.open_sell_codes:
                continue
            quote = ctx.quotes.get(code)
            if quote is None or quote.price is None or quote.price <= 0:
                continue
            price_ref = quote.price
            if quote.limit_down is not None and price_ref <= quote.limit_down:
                continue
            state = self._code_state(code)
            elapsed = self._seconds_since(ctx.now, state.last_exit_at)
            if elapsed is not None and elapsed < cooldown:
                continue

            reason: str | None = None
            # ① protect 止损/止盈：与 OCO 同公式（ratio_price）
            stop_pct = protect.get("stop_loss_pct")
            take_pct = protect.get("take_profit_pct")
            if position.cost_price > 0:
                if stop_pct is not None:
                    stop_price = ratio_price(
                        position.cost_price, -abs(Decimal(str(stop_pct)))
                    )
                    if price_ref <= stop_price:
                        reason = "rule:protect.stop_loss"
                if reason is None and take_pct is not None:
                    take_price = ratio_price(
                        position.cost_price, abs(Decimal(str(take_pct)))
                    )
                    if price_ref >= take_price:
                        reason = "rule:protect.take_profit"
            # ② exit.when
            if reason is None and exit_spec.get("when") is not None:
                features = self._features(ctx, code)
                if evaluate_condition(exit_spec["when"], features) is True:
                    reason = "rule:exit.when"
            # ③ exit.time（每代码每日一次）
            if (
                reason is None
                and exit_time is not None
                and now_t >= exit_time
                and code not in self._time_exit_done
            ):
                reason = "rule:exit.time"
            if reason is None:
                continue

            price = resolve_limit_price(
                Side.SELL,
                price_ref,
                offset_bps,
                quote.limit_up,
                quote.limit_down,
            )
            if price <= 0:
                continue
            qty = plan_sell_qty(position.qty_total, position.sellable_qty)
            if qty <= 0:
                continue
            out.append(
                OrderIntent(
                    code=code,
                    side=Side.SELL,
                    qty=qty,
                    price=price,
                    price_offset_bps=offset_bps,
                    reason=reason,
                )
            )
            state.last_exit_at = ctx.now
            if reason == "rule:exit.time":
                self._time_exit_done.add(code)
            self._orders_today += 1
        return out


__all__ = ["RuleReplayStrategy"]
