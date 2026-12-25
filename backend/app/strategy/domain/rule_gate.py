"""回放门槛、影子观测与信号记录（item 640 S2，纯领域，零框架依赖）。

设计：`docs/design/intraday-strategy-execution.md` §5.3 / §5.4 / §7.2 / §7.3 / §8.3。

- `evaluate_replay_gate`：门槛三条件（全部来自 636 回放输出）的纯函数判定；
- `gate_is_valid`：门槛 30 自然日有效期（按 `created_at`）；
- `shadow_qualified`：影子资格三项（覆盖秒 / 评估数 / 不变量错误为 0）；
- `signal_idempotency_key`：`srule:{version_id}:{code}:{trade_date:%Y%m%d}:{fire_seq}:{leg}`；
- `build_shadow_snapshot`：§7.2 固定结构快照 + 16KB 截断（丢 features，记 `snapshot_truncated`）。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.strategy.domain.rule_features import FEATURE_CATALOG_VERSION
from app.strategy.domain.rule_spec import DSL_VERSION

#: 636 回放引擎版本；门槛只接受这一版引擎的输出（设计 §5.3 条件 2）。
REQUIRED_ENGINE_VERSION = "intraday-replay/1"
#: 与 636 `MIN_CONCLUSION_TRADES` 同值（门槛不另造阈值，只做归类）。
MIN_CONCLUSION_TRADES = 30

GATE_REASON_NOT_ALLOWED = "gate.not_allowed"
GATE_REASON_INSUFFICIENT_TRADES = "gate.insufficient_trades"
GATE_REASON_ENGINE_MISMATCH = "gate.engine_mismatch"
GATE_REASON_SPEC_HASH_MISMATCH = "gate.spec_hash_mismatch"
GATE_REASON_MISSING_FINGERPRINT = "gate.missing_fingerprint"

#: 影子信号固定走入场腿（b）；影子不产生退出意图（无持仓）。
SHADOW_SIGNAL_LEG = "b"
SHADOW_SIGNAL_MODE = "shadow"
SHADOW_SIGNAL_STATUS = "shadow"
#: 单条 snapshot JSON 上限（字节）；超限截断 features。
SIGNAL_SNAPSHOT_MAX_BYTES = 16 * 1024
#: `strategy_skip_stat.sample` JSON 上限（§8.3：最近一次上下文，≤2KB）。
SKIP_STAT_SAMPLE_MAX_BYTES = 2 * 1024

#: skip 原因码（设计 §7.3 全集）；runner 与 API 共用，禁止自造同义词。
SKIP_REASONS: tuple[str, ...] = (
    "no_quote",
    "quote_stale",
    "t1_locked",
    "limit_up",
    "limit_down",
    "order_in_flight",
    "no_position",
    "feature_unknown",
    "kill_switch",
    "account_switch",
    "window_closed",
    "cooldown",
    "daily_limit",
    "daily_orders_limit",
    "shadow_cap",
    "auto_stop_cancel_failed",
    "fill_rejected",
    "orphan_position",
)


@dataclass(frozen=True, slots=True)
class GateEvaluation:
    passed: bool
    reason_code: str | None


def evaluate_replay_gate(
    *,
    conclusion_allowed: bool,
    engine_version: str | None,
    spec_hash: str | None,
    expected_spec_hash: str | None,
    data_fingerprint: str | None,
    closed_trades: int = 0,
) -> GateEvaluation:
    """门槛判定（设计 §5.3，只有这三条 + 数据指纹非空）。

    判定顺序固定：引擎版本 → spec_hash → 数据指纹 → 636 围栏。前三条是门槛自身的
    防伪检查（输出必须来自同一版引擎、同一份 spec、同一批有指纹的数据），最后一条
    原样继承 636 的 `conclusion_allowed`。
    """
    if engine_version != REQUIRED_ENGINE_VERSION:
        return GateEvaluation(False, GATE_REASON_ENGINE_MISMATCH)
    if not expected_spec_hash or spec_hash != expected_spec_hash:
        return GateEvaluation(False, GATE_REASON_SPEC_HASH_MISMATCH)
    if not data_fingerprint:
        return GateEvaluation(False, GATE_REASON_MISSING_FINGERPRINT)
    if not conclusion_allowed:
        if closed_trades < MIN_CONCLUSION_TRADES:
            return GateEvaluation(False, GATE_REASON_INSUFFICIENT_TRADES)
        return GateEvaluation(False, GATE_REASON_NOT_ALLOWED)
    return GateEvaluation(True, None)


def gate_expires_at(created_at: datetime, valid_days: int) -> datetime:
    return created_at + timedelta(days=int(valid_days))


def gate_is_valid(created_at: datetime | None, now: datetime, valid_days: int) -> bool:
    """30 自然日有效期：`created_at <= now <= created_at + valid_days`。"""
    if created_at is None:
        return False
    if created_at > now:
        return False
    return now <= gate_expires_at(created_at, valid_days)


def gate_is_active(
    created_at: datetime | None,
    conclusion_allowed: bool,
    now: datetime,
    valid_days: int,
) -> bool:
    """门槛当前可用 = 最新一条门槛记录通过且仍在有效期内。

    POST/GET 响应、影子进门槛、启用检查与 runner 统一走这一个口径：失败记录
    即使时间上未过期也不算有效门槛（`conclusion_allowed=False`）。
    """
    return bool(conclusion_allowed) and gate_is_valid(created_at, now, valid_days)


def signal_idempotency_key(
    *,
    version_id: int,
    code: str,
    trade_date: date,
    fire_seq: int,
    leg: str,
) -> str:
    """§6.3 幂等键：`srule:{version_id}:{code}:{trade_date:%Y%m%d}:{fire_seq}:{leg}`。"""
    return f"srule:{version_id}:{code}:{trade_date:%Y%m%d}:{fire_seq}:{leg}"


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


@dataclass(frozen=True, slots=True)
class StrategyReplayGate:
    """`strategy_replay_gate` 行（append-only；不可改）。"""

    id: int
    rule_id: int
    version_id: int
    account_id: UUID
    spec_hash: str
    engine_version: str
    conclusion_allowed: bool
    exit_count: int
    trading_days: int
    missing_data_ratio: Decimal | None
    reason_code: str | None
    data_fingerprint: str | None
    request: dict[str, Any]
    summary: dict[str, Any]
    warnings: list[Any]
    as_of: datetime | None
    created_by_actor: str
    created_at: datetime

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "rule_id": self.rule_id,
            "version_id": self.version_id,
            "account_id": self.account_id,
            "spec_hash": self.spec_hash,
            "engine_version": self.engine_version,
            "conclusion_allowed": self.conclusion_allowed,
            "exit_count": self.exit_count,
            "trading_days": self.trading_days,
            "missing_data_ratio": self.missing_data_ratio,
            "reason_code": self.reason_code,
            "data_fingerprint": self.data_fingerprint,
            "request": self.request,
            "summary": self.summary,
            "warnings": self.warnings,
            "as_of": _iso(self.as_of),
            "created_by_actor": self.created_by_actor,
            "created_at": _iso(self.created_at),
        }

    def summary_payload(self) -> dict[str, Any]:
        """列表/详情摘要：不含完整 summary 与 request（大字段）。"""
        return {
            "id": self.id,
            "rule_id": self.rule_id,
            "version_id": self.version_id,
            "spec_hash": self.spec_hash,
            "engine_version": self.engine_version,
            "conclusion_allowed": self.conclusion_allowed,
            "exit_count": self.exit_count,
            "trading_days": self.trading_days,
            "missing_data_ratio": self.missing_data_ratio,
            "reason_code": self.reason_code,
            "data_fingerprint": self.data_fingerprint,
            "warnings_count": len(self.warnings),
            "as_of": _iso(self.as_of),
            "created_at": _iso(self.created_at),
        }


@dataclass(frozen=True, slots=True)
class StrategyShadowObservation:
    """`strategy_shadow_observation` 行（单版本一行，跨日累计不清零）。"""

    version_id: int
    rule_id: int
    started_at: datetime
    last_eval_at: datetime | None
    last_code_tick_at: datetime | None
    covered_seconds: int
    evaluations: int
    triggers: int
    triggers_today: int
    trade_date: date | None
    gaps_count: int
    invariant_errors: int
    qualified_at: datetime | None
    updated_at: datetime

    def to_payload(
        self,
        *,
        min_covered_seconds: int,
        min_evaluations: int,
        gate_valid: bool,
        gate_expires_at: datetime | None,
        now: datetime,
    ) -> dict[str, Any]:
        qualified = self.qualified_at is not None
        unmet: list[str] = []
        if self.covered_seconds < min_covered_seconds:
            unmet.append("shadow.insufficient_coverage")
        if self.evaluations < min_evaluations:
            unmet.append("shadow.insufficient_evals")
        if self.invariant_errors != 0:
            unmet.append("shadow.invariant_errors")
        if not gate_valid:
            unmet.append("gate.expired")
        return {
            "version_id": self.version_id,
            "rule_id": self.rule_id,
            "started_at": _iso(self.started_at),
            "last_eval_at": _iso(self.last_eval_at),
            "last_code_tick_at": _iso(self.last_code_tick_at),
            "covered_seconds": self.covered_seconds,
            "evaluations": self.evaluations,
            "triggers": self.triggers,
            "triggers_today": self.triggers_today,
            "trade_date": self.trade_date.isoformat() if self.trade_date is not None else None,
            "gaps_count": self.gaps_count,
            "invariant_errors": self.invariant_errors,
            "qualified_at": _iso(self.qualified_at),
            "qualified": qualified,
            "qualification": {
                "min_covered_seconds": min_covered_seconds,
                "min_evaluations": min_evaluations,
                "invariant_errors": self.invariant_errors,
                "gate_valid": gate_valid,
                "gate_expires_at": _iso(gate_expires_at),
                "met": (
                    self.covered_seconds >= min_covered_seconds
                    and self.evaluations >= min_evaluations
                    and self.invariant_errors == 0
                    and gate_valid
                ),
                "unmet": unmet,
            },
            "updated_at": _iso(self.updated_at),
        }


@dataclass(frozen=True, slots=True)
class StrategySignal:
    """`strategy_signal` 行（S2 只写 mode='shadow', status='shadow'）。"""

    id: int
    version_id: int
    rule_id: int
    account_id: UUID
    code: str
    trade_date: date
    fire_seq: int
    leg: str
    mode: str
    status: str
    idempotency_key: str
    order_id: int | None
    reject_code: str | None
    ref_price: Decimal | None
    intent_price: Decimal | None
    intent_qty: int | None
    sizing_pct: Decimal | None
    features: dict[str, Any]
    snapshot: dict[str, Any]
    as_of: datetime
    created_at: datetime
    updated_at: datetime
    placed_at: datetime | None
    settled_at: datetime | None

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "version_id": self.version_id,
            "rule_id": self.rule_id,
            "account_id": self.account_id,
            "code": self.code,
            "trade_date": self.trade_date.isoformat(),
            "fire_seq": self.fire_seq,
            "leg": self.leg,
            "mode": self.mode,
            "status": self.status,
            "idempotency_key": self.idempotency_key,
            "order_id": self.order_id,
            "reject_code": self.reject_code,
            "ref_price": self.ref_price,
            "intent_price": self.intent_price,
            "intent_qty": self.intent_qty,
            "sizing_pct": self.sizing_pct,
            "features": self.features,
            "snapshot": self.snapshot,
            "as_of": _iso(self.as_of),
            "created_at": _iso(self.created_at),
            "updated_at": _iso(self.updated_at),
            "placed_at": _iso(self.placed_at),
            "settled_at": _iso(self.settled_at),
        }


@dataclass(frozen=True, slots=True)
class StrategyCodeState:
    """`strategy_code_state` 行（逐代码计数与冷却）。"""

    version_id: int
    code: str
    trade_date: date | None
    fire_seq: int
    entries_today: int
    last_entry_at: datetime | None
    last_exit_at: datetime | None
    last_shadow_at: datetime | None
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class StrategyDailyState:
    """`strategy_daily_state` 行（版本当日计数）。"""

    version_id: int
    trade_date: date
    entries: int
    orders: int
    rejects_autostop: int
    rejects_other: int
    evaluations: int
    evaluated_codes: int
    gap_ticks: int
    shadow_evals: int
    shadow_triggers: int
    duration_ms_total: int
    duration_ms_max: int
    last_run_at: datetime | None
    updated_at: datetime


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    return value


def _encoded_size(payload: Mapping[str, Any]) -> int:
    return len(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, default=_json_default).encode(
            "utf-8"
        )
    )


def _score_for(value: Any, code: str) -> Any:
    """温度/微观分既支持统一标量，也支持按代码映射；缺失返回 None（Unknown，不补 0）。"""
    if value is None:
        return None
    if isinstance(value, Mapping):
        value = value.get(code)
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (Decimal, float, int)):
        return str(value)
    return value


def build_market_ctx(
    *,
    temperature: Mapping[str, Any] | None,
    code: str,
    features: Mapping[str, Any] | None = None,
    temperature_gaps: Sequence[str] = (),
    frame_lookback_seconds: float = 360.0,
) -> dict[str, Any]:
    """影子/实盘共用的市场上下文（§7.2）：两侧键集与温度兜底口径必须同源。"""
    stock_value = (
        _score_for(temperature.get("stock_microstructure_score"), code)
        if temperature is not None
        else None
    )
    if stock_value is None and features is not None:
        # 无 633 provider 时个股微观分仍由回放/实时同源的可见帧纯函数算出
        fallback = features.get("stock_microstructure_score")
        if isinstance(fallback, Decimal):
            stock_value = str(fallback)
    source = (
        temperature.get("source") if isinstance(temperature, Mapping) else None
    )
    return {
        "market_temperature_score": (
            _score_for(temperature.get("market_temperature_score"), code)
            if temperature is not None
            else None
        ),
        "sector_temperature_score": (
            _score_for(temperature.get("sector_temperature_score"), code)
            if temperature is not None
            else None
        ),
        "stock_microstructure_score": stock_value,
        "feature_catalog_version": FEATURE_CATALOG_VERSION,
        "dsl_version": DSL_VERSION,
        "frame_lookback_seconds": float(frame_lookback_seconds),
        "temperature_source": source or ("unavailable" if temperature is None else "633"),
        "temperature_gaps": [str(item) for item in temperature_gaps],
    }


def feature_payload(features: Mapping[str, Any]) -> dict[str, Any]:
    """特征快照：Decimal 转字符串，None 原样保留（Unknown 不补 0）。"""
    return {
        str(name): (str(value) if isinstance(value, Decimal) else value)
        for name, value in features.items()
    }


def build_shadow_snapshot(
    *,
    quote: Mapping[str, Any],
    features: Mapping[str, Any],
    market_ctx: Mapping[str, Any],
    decision: Mapping[str, Any],
    shadow_mode: bool = True,
) -> dict[str, Any]:
    """§7.2 固定结构快照；超 16KB 截断 features（丢内容，记 `snapshot_truncated`）。"""
    snapshot: dict[str, Any] = {
        "quote": dict(quote),
        "features": feature_payload(features),
        "market_ctx": dict(market_ctx),
        "decision": dict(decision),
        "shadow_mode": bool(shadow_mode),
    }
    if _encoded_size(snapshot) > SIGNAL_SNAPSHOT_MAX_BYTES:
        snapshot["features"] = {}
        snapshot["snapshot_truncated"] = True
    return snapshot


def truncate_skip_sample(
    sample: Mapping[str, Any] | None,
    *,
    max_bytes: int = SKIP_STAT_SAMPLE_MAX_BYTES,
) -> dict[str, Any] | None:
    """§8.3：`strategy_skip_stat.sample` 存最近一次上下文且 ≤2KB。

    按原始键序保留能放进预算的字段；单个字段超长时字符串截断、嵌套结构降级为
    字符串摘要，仍放不下就丢弃该字段。绝不抛异常（skip 统计不能影响评估主流程）。
    """
    if not sample:
        return None
    encoded = json.dumps(dict(sample), ensure_ascii=False, sort_keys=True, default=_json_default)
    if len(encoded.encode("utf-8")) <= max_bytes:
        return dict(sample)
    kept: dict[str, Any] = {}
    truncated: list[str] = []
    for key, value in sample.items():
        candidate = dict(kept)
        candidate[str(key)] = value
        if _encoded_size(candidate) <= max_bytes:
            kept[str(key)] = value
            continue
        if isinstance(value, str):
            clipped = value
            while len(clipped) > 8:
                clipped = clipped[: max(8, len(clipped) // 2)]
                candidate[str(key)] = clipped
                if _encoded_size(candidate) <= max_bytes:
                    kept[str(key)] = clipped
                    truncated.append(str(key))
                    break
            else:
                truncated.append(str(key))
            continue
        text = str(_json_default(value)) if not isinstance(value, (int, float, bool)) else str(value)
        candidate[str(key)] = text
        if _encoded_size(candidate) <= max_bytes:
            kept[str(key)] = text
        truncated.append(str(key))
    if truncated:
        kept_truncated = dict(kept)
        kept_truncated["sample_truncated"] = True
        if _encoded_size(kept_truncated) <= max_bytes:
            kept = kept_truncated
    return kept or None


__all__ = [
    "GATE_REASON_ENGINE_MISMATCH",
    "GATE_REASON_INSUFFICIENT_TRADES",
    "GATE_REASON_MISSING_FINGERPRINT",
    "GATE_REASON_NOT_ALLOWED",
    "GATE_REASON_SPEC_HASH_MISMATCH",
    "MIN_CONCLUSION_TRADES",
    "REQUIRED_ENGINE_VERSION",
    "SHADOW_SIGNAL_LEG",
    "SHADOW_SIGNAL_MODE",
    "SHADOW_SIGNAL_STATUS",
    "SIGNAL_SNAPSHOT_MAX_BYTES",
    "SKIP_REASONS",
    "SKIP_STAT_SAMPLE_MAX_BYTES",
    "GateEvaluation",
    "StrategyCodeState",
    "StrategyDailyState",
    "StrategyReplayGate",
    "StrategyShadowObservation",
    "StrategySignal",
    "build_market_ctx",
    "build_shadow_snapshot",
    "evaluate_replay_gate",
    "feature_payload",
    "gate_expires_at",
    "gate_is_active",
    "gate_is_valid",
    "signal_idempotency_key",
    "truncate_skip_sample",
]
