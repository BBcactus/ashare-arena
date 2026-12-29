"""M3 行情流订阅租约单测（不连库）：TTL/配额/校验/隔离/退订/过期与范围并入。"""
from __future__ import annotations

from datetime import datetime, timedelta
from uuid import UUID

import pytest

from app.marketdata.application.stream_subscriptions import (
    ListQuoteStreamSubscriptions,
    SubscribeQuoteStream,
    UnsubscribeQuoteStream,
)
from app.marketdata.domain.quote_stream_subscription import (
    STREAM_SUBSCRIPTION_DEFAULT_TTL_SECONDS,
    STREAM_SUBSCRIPTION_HARD_MAX_CODES,
    StreamSubscriptionLimits,
)
from app.marketdata.infrastructure.quote_stream_scope import SubscribedAgentStreamScope
from app.marketdata.infrastructure.stream_config import build_subscription_limits
from app.marketdata.infrastructure.stream_subscriptions import (
    InMemoryStreamSubscriptionRegistry,
)
from app.shared.kernel.time import CN_TZ
from tests.identity_fixtures import agent_uuid

NOW = datetime(2026, 12, 24, 10, 0, 0, tzinfo=CN_TZ)  # 周四盘中
AGENT_A: UUID = agent_uuid(1)
AGENT_B: UUID = agent_uuid(2)


def _subscribe(registry, *, agent_id=AGENT_A, in_session=True):
    return SubscribeQuoteStream(
        registry,
        clock=lambda: NOW,
        session_check=lambda _moment: in_session,
    )


def _unsubscribe(registry):
    return UnsubscribeQuoteStream(registry, clock=lambda: NOW)


def _list(registry, *, in_session=True):
    return ListQuoteStreamSubscriptions(
        registry,
        clock=lambda: NOW,
        session_check=lambda _moment: in_session,
    )


def _gaps(result) -> list[str]:
    return list(result.extra.get("gaps") or [])


def _assert_ok(result):
    assert result.ok, result.gap
    assert result.gap is None


async def test_subscribe_defaults_and_idempotent_renew() -> None:
    registry = InMemoryStreamSubscriptionRegistry()
    service = _subscribe(registry)
    first = await service.execute(agent_id=AGENT_A, codes="600000,000001", now=NOW)
    assert first.ok
    fact = first.fact
    assert fact["created"] == ["600000", "000001"]
    assert fact["updated"] == []
    assert fact["active_count"] == 2
    lease = fact["subscriptions"][0]
    assert lease["ttl_seconds"] == STREAM_SUBSCRIPTION_DEFAULT_TTL_SECONDS
    assert lease["status"] == "active"
    assert lease["active"] is True
    assert lease["expires_at"] == (NOW + timedelta(seconds=300)).isoformat()
    assert fact["limits"]["max_codes_per_agent"] == 50

    later = NOW + timedelta(seconds=120)
    second = await service.execute(
        agent_id=AGENT_A, codes="600000", ttl_seconds=600, now=later
    )
    assert second.ok
    assert second.fact["created"] == []
    assert second.fact["updated"] == ["600000"]
    renewed = second.fact["subscriptions"][0]
    assert renewed["subscription_id"] == lease["subscription_id"]
    assert renewed["created_at"] == lease["created_at"]
    assert renewed["renewals"] == 1
    assert renewed["expires_at"] == (later + timedelta(seconds=600)).isoformat()
    assert second.fact["active_count"] == 2


@pytest.mark.parametrize(
    "codes, gap_prefix",
    [
        (None, "stream_subscription.no_codes"),
        ("", "stream_subscription.no_codes"),
        ("ABC123", "stream_subscription.invalid_code"),
        ("600000,12345X", "stream_subscription.invalid_code"),
        ("6000000", "stream_subscription.invalid_code"),
    ],
)
async def test_invalid_codes_rejected_batch_without_partial_write(codes, gap_prefix) -> None:
    registry = InMemoryStreamSubscriptionRegistry()
    result = await _subscribe(registry).execute(agent_id=AGENT_A, codes=codes, now=NOW)
    assert not result.ok
    assert result.gap.startswith(gap_prefix)
    assert registry.active_codes(AGENT_A, now=NOW) == []


async def test_invalid_code_does_not_write_valid_codes_of_same_batch() -> None:
    registry = InMemoryStreamSubscriptionRegistry()
    result = await _subscribe(registry).execute(
        agent_id=AGENT_A, codes="600000,12345X", now=NOW
    )
    assert not result.ok
    assert "12345X" in result.gap
    assert "整批未写入" in result.gap
    assert registry.active_codes(AGENT_A, now=NOW) == []


@pytest.mark.parametrize("ttl", [0, 29, 1801, -5])
async def test_ttl_out_of_range_rejected(ttl: int) -> None:
    registry = InMemoryStreamSubscriptionRegistry()
    result = await _subscribe(registry).execute(
        agent_id=AGENT_A, codes="600000", ttl_seconds=ttl, now=NOW
    )
    assert not result.ok
    assert result.gap.startswith("stream_subscription.ttl_out_of_range")
    assert "30..1800" in result.gap


async def test_invalid_fields_and_signal_kinds_and_watch_item_id() -> None:
    registry = InMemoryStreamSubscriptionRegistry()
    service = _subscribe(registry)
    bad_fields = await service.execute(
        agent_id=AGENT_A, codes="600000", fields="tick,l2", now=NOW
    )
    assert not bad_fields.ok
    assert bad_fields.gap.startswith("stream_subscription.invalid_fields")
    bad_kinds = await service.execute(
        agent_id=AGENT_A, codes="600000", signal_kinds="ret_30s_up,nope", now=NOW
    )
    assert not bad_kinds.ok
    assert bad_kinds.gap.startswith("stream_subscription.invalid_signal_kinds")
    bad_watch = await service.execute(
        agent_id=AGENT_A, codes="600000", watch_item_id=0, now=NOW
    )
    assert not bad_watch.ok
    assert bad_watch.gap.startswith("stream_subscription.invalid_watch_item_id")
    assert registry.active_codes(AGENT_A, now=NOW) == []


async def test_quota_exceeded_is_explicit_and_renewal_still_allowed() -> None:
    registry = InMemoryStreamSubscriptionRegistry()
    limits = StreamSubscriptionLimits(max_codes_per_agent=2)
    service = SubscribeQuoteStream(
        registry, limits=limits, clock=lambda: NOW, session_check=lambda _m: True
    )
    ok = await service.execute(agent_id=AGENT_A, codes="600000,000001", now=NOW)
    assert ok.ok
    over = await service.execute(agent_id=AGENT_A, codes="300750", now=NOW)
    assert not over.ok
    assert over.gap.startswith("stream_subscription.quota_exceeded")
    assert "active=2" in over.gap and "limit=2" in over.gap
    assert "stream_unsubscribe" in over.gap
    # 已订阅的续期不占新配额
    renew = await service.execute(agent_id=AGENT_A, codes="600000", now=NOW)
    assert renew.ok
    # 同批里超过剩余配额也整批拒绝，不静默截断
    batch = await service.execute(agent_id=AGENT_A, codes="600000,300750", now=NOW)
    assert not batch.ok
    assert batch.gap.startswith("stream_subscription.quota_exceeded")
    assert registry.active_codes(AGENT_A, now=NOW) == ["000001", "600000"]


async def test_request_over_max_codes_rejected() -> None:
    registry = InMemoryStreamSubscriptionRegistry()
    limits = StreamSubscriptionLimits(max_codes_per_agent=2)
    service = SubscribeQuoteStream(
        registry, limits=limits, clock=lambda: NOW, session_check=lambda _m: True
    )
    result = await service.execute(
        agent_id=AGENT_A, codes="600000,000001,300750", now=NOW
    )
    assert not result.ok
    assert result.gap.startswith("stream_subscription.too_many_codes")
    assert registry.active_codes(AGENT_A, now=NOW) == []


def test_limits_hard_cap_from_settings() -> None:
    class _Settings:
        quote_stream_subscribe_default_ttl_seconds = 300
        quote_stream_subscribe_min_ttl_seconds = 30
        quote_stream_subscribe_max_ttl_seconds = 1800
        quote_stream_subscribe_max_codes = 500

    limits = build_subscription_limits(_Settings())
    assert limits.max_codes_per_agent == STREAM_SUBSCRIPTION_HARD_MAX_CODES == 100


async def test_outside_trading_session_marks_inactive_with_explicit_gap() -> None:
    registry = InMemoryStreamSubscriptionRegistry()
    service = _subscribe(registry, in_session=False)
    result = await service.execute(agent_id=AGENT_A, codes="600000", now=NOW)
    assert result.ok
    lease = result.fact["subscriptions"][0]
    assert lease["active"] is True
    assert lease["status"] == "inactive_outside_trading"
    assert result.fact["trading_session"] is False
    assert any(g.startswith("stream_subscription.outside_trading") for g in _gaps(result))
    assert result.fact["gaps"] == _gaps(result)
    listed = await _list(registry, in_session=False).execute(agent_id=AGENT_A, now=NOW)
    assert listed.fact["count"] == 1
    assert any(g.startswith("stream_subscription.outside_trading") for g in _gaps(listed))


async def test_expiry_deactivates_and_list_prunes_with_gap() -> None:
    registry = InMemoryStreamSubscriptionRegistry()
    service = _subscribe(registry)
    await service.execute(agent_id=AGENT_A, codes="600000", ttl_seconds=30, now=NOW)
    assert registry.active_codes(AGENT_A, now=NOW) == ["600000"]
    after = NOW + timedelta(seconds=31)
    # 列表查询时清理过期租约并显式提示
    listed = await _list(registry).execute(agent_id=AGENT_A, now=after)
    assert listed.fact["count"] == 0
    assert any(g.startswith("stream_subscription.expired_pruned:") for g in _gaps(listed))
    # 过期后再订阅是新租约（不复用旧 subscription_id），且 active_codes 不再包含过期租约
    await service.execute(agent_id=AGENT_A, codes="600000", ttl_seconds=30, now=after)
    much_later = after + timedelta(seconds=31)
    assert registry.active_codes(AGENT_A, now=much_later) == []


async def test_unsubscribe_codes_all_and_not_found() -> None:
    registry = InMemoryStreamSubscriptionRegistry()
    service = _subscribe(registry)
    await service.execute(agent_id=AGENT_A, codes="600000,000001", now=NOW)
    partial = await _unsubscribe(registry).execute(
        agent_id=AGENT_A, codes="600000,300750", now=NOW
    )
    assert partial.ok
    assert partial.fact["removed"] == ["600000"]
    assert partial.fact["not_found"] == ["300750"]
    assert partial.fact["remaining"] == 1
    assert any(g.startswith("stream_subscription.not_found:300750") for g in _gaps(partial))

    clear = await _unsubscribe(registry).execute(agent_id=AGENT_A, codes=None, now=NOW)
    assert clear.ok
    assert clear.fact["removed"] == ["000001"]
    assert clear.fact["remaining"] == 0
    assert registry.active_codes(AGENT_A, now=NOW) == []


async def test_agent_isolation_strict() -> None:
    registry = InMemoryStreamSubscriptionRegistry()
    service = _subscribe(registry)
    await service.execute(agent_id=AGENT_A, codes="600000", now=NOW)
    await service.execute(agent_id=AGENT_B, codes="000001", now=NOW)
    assert registry.active_codes(AGENT_A, now=NOW) == ["600000"]
    assert registry.active_codes(AGENT_B, now=NOW) == ["000001"]

    # B 退订 600000 不会影响 A，只报 not_found
    result = await _unsubscribe(registry).execute(
        agent_id=AGENT_B, codes="600000", now=NOW
    )
    assert result.fact["removed"] == []
    assert result.fact["not_found"] == ["600000"]
    assert registry.active_codes(AGENT_A, now=NOW) == ["600000"]
    # B 清空全部不影响 A
    await _unsubscribe(registry).execute(agent_id=AGENT_B, codes=None, now=NOW)
    assert registry.active_codes(AGENT_A, now=NOW) == ["600000"]
    listed = await _list(registry).execute(agent_id=AGENT_A, now=NOW)
    assert [lease["code"] for lease in listed.fact["subscriptions"]] == ["600000"]
    assert listed.fact["subscriptions"][0]["agent_id"] == str(AGENT_A)


async def test_watch_item_and_signal_kinds_scope_coverage() -> None:
    registry = InMemoryStreamSubscriptionRegistry()
    service = _subscribe(registry)
    await service.execute(
        agent_id=AGENT_A,
        codes="600000",
        watch_item_id=7,
        signal_kinds="ret_30s_up,book_imbalance_bid",
        now=NOW,
    )
    lease = registry.active_leases(AGENT_A, now=NOW)[0]
    assert lease.watch_item_id == 7
    assert lease.signal_kinds == ("ret_30s_up", "book_imbalance_bid")
    assert lease.covers(
        at=NOW,
        code="600000",
        watch_item_id=7,
        required_kinds=frozenset({"ret_30s_up", "ret_30s_down"}),
    )
    # 关联了 watch_item_id 的租约不服务其它条目
    assert not lease.covers(
        at=NOW, code="600000", watch_item_id=8, required_kinds=frozenset({"ret_30s_up"})
    )
    assert not lease.covers(
        at=NOW, code="000001", watch_item_id=7, required_kinds=frozenset({"ret_30s_up"})
    )
    # 信号种类不重叠不覆盖
    assert not lease.covers(
        at=NOW,
        code="600000",
        watch_item_id=7,
        required_kinds=frozenset({"volume_surge"}),
    )
    # 过期后不覆盖
    assert not lease.covers(
        at=NOW + timedelta(seconds=301),
        code="600000",
        watch_item_id=7,
        required_kinds=frozenset({"ret_30s_up"}),
    )


async def test_subscribed_agent_scope_unions_inner_scope() -> None:
    class _Inner:
        def __init__(self) -> None:
            self.calls: list[tuple[UUID, datetime]] = []

        async def focus_codes(self, agent_id: UUID, now: datetime) -> list[str]:
            self.calls.append((agent_id, now))
            return ["000001"]

    registry = InMemoryStreamSubscriptionRegistry()
    await _subscribe(registry).execute(agent_id=AGENT_A, codes="600000,000001", now=NOW)
    inner = _Inner()
    scope = SubscribedAgentStreamScope(inner, registry)
    codes = await scope.focus_codes(AGENT_A, NOW)
    assert codes == ["000001", "600000"]
    assert inner.calls == [(AGENT_A, NOW)]
    # 另一个 agent 只看到自己的订阅
    other = await SubscribedAgentStreamScope(inner, registry).focus_codes(AGENT_B, NOW)
    assert other == ["000001"]


async def test_unavailable_registry_returns_explicit_gap() -> None:
    service = SubscribeQuoteStream(None, clock=lambda: NOW, session_check=lambda _m: True)
    result = await service.execute(agent_id=AGENT_A, codes="600000", now=NOW)
    assert not result.ok
    assert result.gap.startswith("stream_subscription.unavailable")
