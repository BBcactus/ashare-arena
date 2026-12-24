"""行情流订阅租约用例（M3）：`stream_subscribe` / `stream_unsubscribe` / 列表。

设计稿 §4.3：订阅是「租约 + 服务端评估范围」，不是唤醒——命中信号只走既有
`market.watch_hit` 事件路径（见 `agent/application/watch_evaluator.py`）。
所有拒绝都显式返回 `stream_subscription.*` gap 与下一步提示，**不静默截断/不部分写入**。
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from uuid import UUID

from app.marketdata.domain.quote_stream_signals import STREAM_SIGNAL_KINDS
from app.marketdata.domain.quote_stream_subscription import (
    STREAM_SUBSCRIPTION_VERSION,
    StreamSubscriptionLimits,
    StreamSubscriptionRegistryPort,
    normalize_fields,
    normalize_signal_kinds,
    normalize_ttl_seconds,
)
from app.marketdata.domain.quote_stream_view import normalize_codes
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import is_continuous_trading, now_cn, trade_date_of

SUBSCRIPTION_EVIDENCE = (
    "stream_subscription 进程内订阅租约（仅本 agent 可见；进程重启即失效；只做服务端评估范围，不直接唤醒）"
)


def in_trading_session(now: datetime) -> bool:
    """连续竞价时段且是交易日（租约状态/信号活跃判定共用）。"""
    return is_continuous_trading(now) and is_trading_day(trade_date_of(now))


def split_code_list(raw: Sequence[str] | str | None) -> list[str]:
    """把 `"600000,000001"` 或 `["600000", ...]` 归一成列表（保留非法值由调用方报 gap）。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = raw.replace("，", ",").split(",")
        return [part.strip() for part in parts if part.strip()]
    return [str(part).strip() for part in raw if str(part).strip()]


def _check_watch_item_id(value: object) -> tuple[int | None, str | None]:
    if value is None:
        return None, None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None, f"stream_subscription.invalid_watch_item_id:{value!r}:hint=watch_item_id 为正整数"
    return value, None


class SubscribeQuoteStream:
    """`stream_subscribe`：按 `(agent, code)` 幂等订阅/续期，受配额与 TTL 约束。"""

    def __init__(
        self,
        registry: StreamSubscriptionRegistryPort | None,
        *,
        limits: StreamSubscriptionLimits | None = None,
        clock: Callable[[], datetime] = now_cn,
        session_check: Callable[[datetime], bool] = in_trading_session,
    ) -> None:
        self._registry = registry
        self._limits = limits or StreamSubscriptionLimits()
        self._clock = clock
        self._session_check = session_check

    async def execute(
        self,
        *,
        agent_id: UUID,
        codes: Sequence[str] | str | None,
        fields: Sequence[str] | str | None = None,
        ttl_seconds: int | str | None = None,
        watch_item_id: int | None = None,
        signal_kinds: Sequence[str] | str | None = None,
        now: datetime | None = None,
    ) -> ToolResult:
        moment = now or self._clock()
        if self._registry is None:
            return missing(
                "stream_subscription.unavailable:hint=服务端未启用订阅租约",
                evidence=SUBSCRIPTION_EVIDENCE,
                as_of=moment,
            )
        raw_codes = split_code_list(codes)
        if not raw_codes:
            return missing(
                "stream_subscription.no_codes:hint=codes 传逗号分隔的 6 位股票代码",
                evidence=SUBSCRIPTION_EVIDENCE,
                as_of=moment,
            )
        valid_codes, invalid_codes = normalize_codes(raw_codes)
        if invalid_codes:
            return missing(
                f"stream_subscription.invalid_code:{','.join(invalid_codes)}:hint=需 6 位 A 股代码，整批未写入",
                evidence=SUBSCRIPTION_EVIDENCE,
                as_of=moment,
            )
        limits = self._limits
        if len(valid_codes) > limits.max_codes_per_agent:
            return missing(
                f"stream_subscription.too_many_codes:requested={len(valid_codes)},"
                f"limit={limits.max_codes_per_agent}:hint=分批发或减少代码",
                evidence=SUBSCRIPTION_EVIDENCE,
                as_of=moment,
            )
        ttl, ttl_gap = normalize_ttl_seconds(
            ttl_seconds,
            default_seconds=limits.default_ttl_seconds,
            min_seconds=limits.min_ttl_seconds,
            max_seconds=limits.max_ttl_seconds,
        )
        if ttl_gap is not None or ttl is None:
            return missing(
                f"{ttl_gap}:hint=ttl_seconds 取 {limits.min_ttl_seconds}..{limits.max_ttl_seconds}",
                evidence=SUBSCRIPTION_EVIDENCE,
                as_of=moment,
            )
        normalized_fields, invalid_fields = normalize_fields(split_code_list(fields) or None)
        if invalid_fields:
            return missing(
                f"stream_subscription.invalid_fields:{','.join(invalid_fields)}:hint=fields 仅 tick,book",
                evidence=SUBSCRIPTION_EVIDENCE,
                as_of=moment,
            )
        kind_values = split_code_list(signal_kinds)
        normalized_kinds, invalid_kinds = normalize_signal_kinds(kind_values or None)
        if invalid_kinds:
            return missing(
                f"stream_subscription.invalid_signal_kinds:{','.join(invalid_kinds)}:"
                f"hint=signal_kinds 取 {'/'.join(STREAM_SIGNAL_KINDS)} 或省略",
                evidence=SUBSCRIPTION_EVIDENCE,
                as_of=moment,
            )
        watch_id, watch_gap = _check_watch_item_id(watch_item_id)
        if watch_gap is not None:
            return missing(watch_gap, evidence=SUBSCRIPTION_EVIDENCE, as_of=moment)

        active = self._registry.active_leases(agent_id, now=moment)
        existing = {lease.code for lease in active}
        new_codes = [code for code in valid_codes if code not in existing]
        if len(active) + len(new_codes) > limits.max_codes_per_agent:
            return missing(
                f"stream_subscription.quota_exceeded:active={len(active)},new={len(new_codes)},"
                f"limit={limits.max_codes_per_agent}:hint=先 stream_unsubscribe 释放或等 TTL 到期",
                evidence=SUBSCRIPTION_EVIDENCE,
                as_of=moment,
            )

        in_session = self._session_check(moment)
        leases = []
        created: list[str] = []
        updated: list[str] = []
        for code in valid_codes:
            lease, is_new = self._registry.upsert(
                agent_id,
                code,
                now=moment,
                ttl_seconds=ttl,
                fields=normalized_fields,
                watch_item_id=watch_id,
                signal_kinds=normalized_kinds,
            )
            leases.append(lease)
            (created if is_new else updated).append(code)
        gaps: list[str] = []
        if not in_session:
            gaps.append(
                "stream_subscription.outside_trading:hint=租约已登记但非交易时段不活跃、不触发信号；开盘后自动生效"
            )
        fact = {
            "subscriptions": [
                lease.to_payload(now=moment, in_trading_session=in_session)
                for lease in leases
            ],
            "created": created,
            "updated": updated,
            "count": len(active) + len(new_codes),
            "active_count": len(active) + len(new_codes),
            "trading_session": in_session,
            "limits": limits.to_payload(),
            "gaps": gaps,
            "version": STREAM_SUBSCRIPTION_VERSION,
        }
        return ok(fact, evidence=SUBSCRIPTION_EVIDENCE, as_of=moment, gaps=gaps)


class UnsubscribeQuoteStream:
    """`stream_unsubscribe`：按代码退订（幂等）；不给 codes 则清空本 agent 全部租约。"""

    def __init__(
        self,
        registry: StreamSubscriptionRegistryPort | None,
        *,
        clock: Callable[[], datetime] = now_cn,
    ) -> None:
        self._registry = registry
        self._clock = clock

    async def execute(
        self,
        *,
        agent_id: UUID,
        codes: Sequence[str] | str | None = None,
        now: datetime | None = None,
    ) -> ToolResult:
        moment = now or self._clock()
        if self._registry is None:
            return missing(
                "stream_subscription.unavailable:hint=服务端未启用订阅租约",
                evidence=SUBSCRIPTION_EVIDENCE,
                as_of=moment,
            )
        raw_codes = split_code_list(codes)
        if not raw_codes:
            removed = self._registry.remove_all(agent_id)
            removed.sort(key=lambda lease: lease.code)
            fact = {
                "removed": [lease.code for lease in removed],
                "not_found": [],
                "remaining": 0,
                "count": 0,
                "gaps": [],
                "version": STREAM_SUBSCRIPTION_VERSION,
            }
            return ok(fact, evidence=SUBSCRIPTION_EVIDENCE, as_of=moment, gaps=[])
        valid_codes, invalid_codes = normalize_codes(raw_codes)
        if invalid_codes:
            return missing(
                f"stream_subscription.invalid_code:{','.join(invalid_codes)}:hint=需 6 位 A 股代码，整批未删除",
                evidence=SUBSCRIPTION_EVIDENCE,
                as_of=moment,
            )
        removed_codes: list[str] = []
        not_found: list[str] = []
        gaps: list[str] = []
        for code in valid_codes:
            lease = self._registry.remove(agent_id, code)
            if lease is None:
                not_found.append(code)
                gaps.append(f"stream_subscription.not_found:{code}:hint=本 agent 无该代码活跃租约")
            else:
                removed_codes.append(code)
        remaining = len(self._registry.active_leases(agent_id, now=moment))
        fact = {
            "removed": removed_codes,
            "not_found": not_found,
            "remaining": remaining,
            "count": remaining,
            "gaps": gaps,
            "version": STREAM_SUBSCRIPTION_VERSION,
        }
        return ok(fact, evidence=SUBSCRIPTION_EVIDENCE, as_of=moment, gaps=gaps)


class ListQuoteStreamSubscriptions:
    """本 agent 当前活跃租约（过期自动清理并返回显式提示）。"""

    def __init__(
        self,
        registry: StreamSubscriptionRegistryPort | None,
        *,
        limits: StreamSubscriptionLimits | None = None,
        clock: Callable[[], datetime] = now_cn,
        session_check: Callable[[datetime], bool] = in_trading_session,
    ) -> None:
        self._registry = registry
        self._limits = limits or StreamSubscriptionLimits()
        self._clock = clock
        self._session_check = session_check

    async def execute(
        self, *, agent_id: UUID, now: datetime | None = None
    ) -> ToolResult:
        moment = now or self._clock()
        if self._registry is None:
            return missing(
                "stream_subscription.unavailable:hint=服务端未启用订阅租约",
                evidence=SUBSCRIPTION_EVIDENCE,
                as_of=moment,
            )
        purged = self._registry.purge_expired(now=moment)
        leases = self._registry.active_leases(agent_id, now=moment)
        in_session = self._session_check(moment)
        gaps: list[str] = []
        if purged:
            gaps.append(f"stream_subscription.expired_pruned:{purged}:hint=过期租约已自动失效")
        if not in_session:
            gaps.append("stream_subscription.outside_trading:hint=非交易时段不活跃、不触发信号")
        fact = {
            "subscriptions": [
                lease.to_payload(now=moment, in_trading_session=in_session)
                for lease in leases
            ],
            "count": len(leases),
            "trading_session": in_session,
            "limits": self._limits.to_payload(),
            "gaps": gaps,
            "version": STREAM_SUBSCRIPTION_VERSION,
        }
        return ok(fact, evidence=SUBSCRIPTION_EVIDENCE, as_of=moment, gaps=gaps)


__all__ = [
    "SUBSCRIPTION_EVIDENCE",
    "ListQuoteStreamSubscriptions",
    "SubscribeQuoteStream",
    "UnsubscribeQuoteStream",
    "in_trading_session",
    "split_code_list",
]
