"""行情流订阅租约（M3）：纯领域对象 + 匹配规则 + 端口协议，零框架依赖。

- 一条租约 = 一个 agent 对一只标的的一段时间内订阅（含 watch 关联、信号种类过滤、TTL）；
- 租约按 `(agent_id, code)` 唯一：重复订阅幂等续期，沿用原 `subscription_id` 与 `created_at`；
- 租约只表示「可以评估/拉取这只票的流信号」，**不直接唤醒模型**——命中信号后仍走既有
  `market.watch_hit` 事件路径（见 `agent/application/watch_evaluator.py`）；
- 到期自动失效（状态由 `now` 与 `expires_at` 比较得出，不依赖后台清理任务）。
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from app.marketdata.domain.quote_stream_signals import (
    METRIC_SIGNAL_KINDS,
    STREAM_SIGNAL_KINDS,
)
from app.marketdata.domain.quote_stream_view import (
    STREAM_READ_FIELDS,
    _to_cn_aware,
)

#: 订阅租约形状版本。
STREAM_SUBSCRIPTION_VERSION = "stream_subscription.v1"

#: TTL 边界（秒）：默认 300s，最短 30s，最长 1800s（收盘自动不活跃）。
STREAM_SUBSCRIPTION_DEFAULT_TTL_SECONDS = 300
STREAM_SUBSCRIPTION_MIN_TTL_SECONDS = 30
STREAM_SUBSCRIPTION_MAX_TTL_SECONDS = 1800

#: 每 agent 活跃租约（标的）上限：软配额 50，硬顶 100（配置不得越过硬顶）。
STREAM_SUBSCRIPTION_DEFAULT_MAX_CODES = 50
STREAM_SUBSCRIPTION_HARD_MAX_CODES = 100

#: 单次请求最多带的代码数（= 硬顶；真正配额按活跃租约总数算）。
STREAM_SUBSCRIPTION_MAX_CODES_PER_REQUEST = STREAM_SUBSCRIPTION_HARD_MAX_CODES

#: 租约状态。
LEASE_STATUS_ACTIVE = "active"  # 未过期 + 交易时段
LEASE_STATUS_OUTSIDE_TRADING = "inactive_outside_trading"  # 未过期但非交易时段
LEASE_STATUS_EXPIRED = "expired"

SUBSCRIPTION_FIELDS: tuple[str, ...] = STREAM_READ_FIELDS


@dataclass(frozen=True, slots=True)
class StreamSubscriptionLimits:
    """订阅配额/边界（由 Settings 装配，领域层只读）。"""

    default_ttl_seconds: int = STREAM_SUBSCRIPTION_DEFAULT_TTL_SECONDS
    min_ttl_seconds: int = STREAM_SUBSCRIPTION_MIN_TTL_SECONDS
    max_ttl_seconds: int = STREAM_SUBSCRIPTION_MAX_TTL_SECONDS
    max_codes_per_agent: int = STREAM_SUBSCRIPTION_DEFAULT_MAX_CODES

    def to_payload(self) -> dict[str, Any]:
        return {
            "default_ttl_seconds": self.default_ttl_seconds,
            "min_ttl_seconds": self.min_ttl_seconds,
            "max_ttl_seconds": self.max_ttl_seconds,
            "max_codes_per_agent": self.max_codes_per_agent,
            "hard_max_codes": STREAM_SUBSCRIPTION_HARD_MAX_CODES,
            "max_codes_per_request": STREAM_SUBSCRIPTION_MAX_CODES_PER_REQUEST,
        }


def lease_status(
    lease: StreamSubscription, *, now: datetime, in_trading_session: bool
) -> str:
    if not lease.active_at(now):
        return LEASE_STATUS_EXPIRED
    if not in_trading_session:
        return LEASE_STATUS_OUTSIDE_TRADING
    return LEASE_STATUS_ACTIVE


def normalize_signal_kinds(raw: Sequence[str] | None) -> tuple[tuple[str, ...] | None, list[str]]:
    """`None` = 不过滤（全部信号）；否则返回 `(valid_tuple, invalid)`。"""
    if raw is None:
        return None, []
    valid: list[str] = []
    invalid: list[str] = []
    for item in raw:
        text = str(item).strip()
        if not text:
            continue
        if text in STREAM_SIGNAL_KINDS:
            if text not in valid:
                valid.append(text)
        else:
            invalid.append(str(item))
    if invalid:
        return None, invalid
    if not valid:
        return None, []
    return tuple(valid), []


def normalize_fields(raw: Sequence[str] | None) -> tuple[tuple[str, ...], list[str]]:
    if raw is None:
        return STREAM_READ_FIELDS, []
    valid: list[str] = []
    invalid: list[str] = []
    for item in raw:
        text = str(item).strip()
        if not text:
            continue
        if text in STREAM_READ_FIELDS:
            if text not in valid:
                valid.append(text)
        else:
            invalid.append(str(item))
    if invalid:
        return (), invalid
    if not valid:
        return STREAM_READ_FIELDS, []
    return tuple(valid), []


def normalize_ttl_seconds(
    raw: int | str | None,
    *,
    default_seconds: int = STREAM_SUBSCRIPTION_DEFAULT_TTL_SECONDS,
    min_seconds: int = STREAM_SUBSCRIPTION_MIN_TTL_SECONDS,
    max_seconds: int = STREAM_SUBSCRIPTION_MAX_TTL_SECONDS,
) -> tuple[int | None, str | None]:
    """校验 TTL；返回 `(ttl, gap)`，越界/非法不静默改成默认值。"""
    if raw is None:
        return default_seconds, None
    if isinstance(raw, bool):
        return None, f"stream_subscription.ttl_out_of_range:not_int:{raw!r}"
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None, f"stream_subscription.ttl_out_of_range:not_int:{raw!r}"
    if value < min_seconds or value > max_seconds:
        return None, (
            f"stream_subscription.ttl_out_of_range:{value}:allowed={min_seconds}..{max_seconds}"
        )
    return value, None


@dataclass(frozen=True, slots=True)
class StreamSubscription:
    """一条订阅租约（agent 归属，只能由本人查/改/删）。"""

    subscription_id: str
    agent_id: UUID
    code: str
    created_at: datetime
    updated_at: datetime
    expires_at: datetime
    fields: tuple[str, ...] = SUBSCRIPTION_FIELDS
    ttl_seconds: int = STREAM_SUBSCRIPTION_DEFAULT_TTL_SECONDS
    watch_item_id: int | None = None
    signal_kinds: tuple[str, ...] | None = None
    renewals: int = 0

    def active_at(self, now: datetime) -> bool:
        return _to_cn_aware(now) < _to_cn_aware(self.expires_at)

    def remaining_seconds(self, now: datetime) -> int:
        delta = (_to_cn_aware(self.expires_at) - _to_cn_aware(now)).total_seconds()
        return max(0, int(delta))

    def required_kinds_for(self, metrics: Sequence[str]) -> frozenset[str]:
        """该租约针对给定 watch 指标需要覆盖的信号种类。"""
        kinds: set[str] = set()
        for metric in metrics:
            kinds.update(METRIC_SIGNAL_KINDS.get(metric, frozenset()))
        return frozenset(kinds)

    def covers(
        self,
        *,
        at: datetime,
        code: str,
        watch_item_id: int | None,
        required_kinds: frozenset[str],
    ) -> bool:
        """租约是否覆盖这次评估（未过期 + 代码一致 + watch 关联一致 + 信号种类覆盖）。"""
        if not self.active_at(at) or self.code != code:
            return False
        if self.watch_item_id is not None and self.watch_item_id != watch_item_id:
            return False
        if self.signal_kinds is None or not required_kinds:
            return True
        return bool(set(self.signal_kinds) & set(required_kinds))

    def to_payload(
        self, *, now: datetime, in_trading_session: bool
    ) -> dict[str, Any]:
        return {
            "subscription_id": self.subscription_id,
            "agent_id": str(self.agent_id),
            "code": self.code,
            "fields": list(self.fields),
            "ttl_seconds": self.ttl_seconds,
            "created_at": _to_cn_aware(self.created_at).isoformat(),
            "updated_at": _to_cn_aware(self.updated_at).isoformat(),
            "expires_at": _to_cn_aware(self.expires_at).isoformat(),
            "remaining_seconds": self.remaining_seconds(now),
            "watch_item_id": self.watch_item_id,
            "signal_kinds": None if self.signal_kinds is None else list(self.signal_kinds),
            "renewals": self.renewals,
            "active": self.active_at(now),
            "status": lease_status(self, now=now, in_trading_session=in_trading_session),
        }


class StreamSubscriptionRegistryPort(Protocol):
    """订阅租约存储端口（进程内实现见 `infrastructure/stream_subscriptions.py`）。"""

    def active_leases(self, agent_id: UUID, *, now: datetime) -> list[StreamSubscription]: ...

    def active_codes(self, agent_id: UUID, *, now: datetime) -> list[str]: ...

    def upsert(
        self,
        agent_id: UUID,
        code: str,
        *,
        now: datetime,
        ttl_seconds: int,
        fields: tuple[str, ...],
        watch_item_id: int | None,
        signal_kinds: tuple[str, ...] | None,
    ) -> tuple[StreamSubscription, bool]: ...

    def remove(self, agent_id: UUID, code: str) -> StreamSubscription | None: ...

    def remove_all(self, agent_id: UUID) -> list[StreamSubscription]: ...

    def purge_expired(self, *, now: datetime) -> int: ...


__all__ = [
    "LEASE_STATUS_ACTIVE",
    "LEASE_STATUS_EXPIRED",
    "LEASE_STATUS_OUTSIDE_TRADING",
    "STREAM_SUBSCRIPTION_DEFAULT_MAX_CODES",
    "STREAM_SUBSCRIPTION_DEFAULT_TTL_SECONDS",
    "STREAM_SUBSCRIPTION_HARD_MAX_CODES",
    "STREAM_SUBSCRIPTION_MAX_CODES_PER_REQUEST",
    "STREAM_SUBSCRIPTION_MAX_TTL_SECONDS",
    "STREAM_SUBSCRIPTION_MIN_TTL_SECONDS",
    "STREAM_SUBSCRIPTION_VERSION",
    "SUBSCRIPTION_FIELDS",
    "StreamSubscription",
    "StreamSubscriptionLimits",
    "StreamSubscriptionRegistryPort",
    "lease_status",
    "normalize_fields",
    "normalize_signal_kinds",
    "normalize_ttl_seconds",
]
