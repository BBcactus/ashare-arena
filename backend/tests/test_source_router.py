"""P2.3 能力级路由：换源 / 不算失败 / 回切滞回 / 空结果口径。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.marketdata.application.source_router import RouteSelector, SourceRouter
from app.marketdata.domain.source_health import InMemorySourceHealthStore
from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.errors import (
    AllSourcesUnavailable,
    DataUnavailable,
    SourceNotApplicable,
)

QUOTE = DataCapability.QUOTE


class _Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


class _Catalog:
    def __init__(self, order: list[str]) -> None:
        self._order = order

    async def source_order(self, capability: DataCapability) -> list[str]:
        return list(self._order)

    async def sources(self):  # pragma: no cover - 路由器只调 source_order
        raise NotImplementedError


class _Port:
    def __init__(self, name: str, *, fail: bool = False, error: Exception | None = None):
        self.name = name
        self.fail = fail
        self.error = error
        self.calls = 0

    async def get_quote(self, code: str):
        self.calls += 1
        if self.error is not None:
            raise self.error
        if self.fail:
            raise DataUnavailable(f"{self.name} 不可用")
        return {"code": code, "source": self.name}

    async def get_quotes(self, codes: list[str]):
        self.calls += 1
        if self.error is not None:
            raise self.error
        if self.fail:
            raise DataUnavailable(f"{self.name} 不可用")
        return {code: {"code": code, "source": self.name} for code in codes}

    async def fetch_index_quotes(self, secids: list[str]):
        self.calls += 1
        if self.error is not None:
            raise self.error
        if self.fail:
            raise DataUnavailable(f"{self.name} 不可用")
        return {secid: {"secid": secid, "source": self.name} for secid in secids}


class _EmptyPort(_Port):
    async def get_quotes(self, codes: list[str]):
        return []


def _build(order, ports, *, min_dwell=300.0, failure_threshold=3):
    clock = _Clock(datetime(2026, 12, 2, 9, 30, tzinfo=UTC))
    health = InMemorySourceHealthStore(
        failure_threshold=failure_threshold, cooldown_seconds=60.0, clock=clock
    )
    selector = RouteSelector(
        _Catalog(order),
        health,
        lambda name, capability: ports.get(name),
        ttl_seconds=0.0,
        min_dwell_seconds=min_dwell,
        clock=clock,
    )
    router = SourceRouter(selector, health, clock=clock)
    return selector, router, health, clock


async def test_primary_served_when_healthy() -> None:
    east, tencent = _Port("eastmoney"), _Port("tencent")
    _, router, health, _ = _build(["eastmoney", "tencent"], {"eastmoney": east, "tencent": tencent})
    result = await router.call(QUOTE, "get_quote", "600519")
    assert result["source"] == "eastmoney"
    assert tencent.calls == 0
    assert health.get("eastmoney", QUOTE).status == "ok"
    assert health.get("tencent", QUOTE) is None


async def test_failover_to_secondary_on_data_unavailable() -> None:
    east = _Port("eastmoney", fail=True)
    tencent = _Port("tencent")
    _, router, health, _ = _build(
        ["eastmoney", "tencent"], {"eastmoney": east, "tencent": tencent}
    )
    result = await router.call(QUOTE, "get_quote", "600519")
    assert result["source"] == "tencent"
    assert health.get("eastmoney", QUOTE).status == "degraded"
    assert health.get("tencent", QUOTE).status == "ok"


async def test_index_quote_fails_over_to_tencent_batch_method() -> None:
    """P5.3：东财挂时 INDEX_QUOTE 整组切腾讯，走 `fetch_index_quotes` 批量方法。"""
    east = _Port("eastmoney", fail=True)
    tencent = _Port("tencent")
    _, router, health, _ = _build(
        ["eastmoney", "tencent"], {"eastmoney": east, "tencent": tencent}
    )

    result = await router.call(
        DataCapability.INDEX_QUOTE, "fetch_index_quotes", ["1.000001", "1.000016"]
    )

    assert set(result) == {"1.000001", "1.000016"}
    assert result["1.000016"]["source"] == "tencent"
    assert health.get("eastmoney", DataCapability.INDEX_QUOTE).status == "degraded"


async def test_source_not_applicable_is_skipped_without_failure() -> None:
    sina = _Port("sina", error=SourceNotApplicable("新浪不支持的指数 sh"))
    east = _Port("eastmoney")
    _, router, health, _ = _build(
        ["sina", "eastmoney"], {"sina": sina, "eastmoney": east}
    )
    result = await router.call(QUOTE, "get_quote", "600519")
    assert result["source"] == "eastmoney"
    # 目录里没有 sina 的 QUOTE 声明也不影响；关键是它没被记失败
    assert health.get("sina", QUOTE) is None


async def test_all_failed_raises_with_attempts() -> None:
    east = _Port("eastmoney", fail=True)
    tencent = _Port("tencent", fail=True)
    _, router, _, _ = _build(
        ["eastmoney", "tencent"], {"eastmoney": east, "tencent": tencent}
    )
    with pytest.raises(AllSourcesUnavailable) as exc:
        await router.call(QUOTE, "get_quote", "600519")
    assert exc.value.capability == QUOTE
    assert [a["source"] for a in exc.value.attempts] == ["eastmoney", "tencent"]


async def test_cooling_source_is_excluded_from_candidates() -> None:
    east = _Port("eastmoney", fail=True)
    tencent = _Port("tencent")
    _, router, health, _ = _build(
        ["eastmoney", "tencent"], {"eastmoney": east, "tencent": tencent}
    )
    health.record_failure("eastmoney", QUOTE, "timeout")
    health.record_failure("eastmoney", QUOTE, "timeout")
    health.record_failure("eastmoney", QUOTE, "timeout")
    assert health.is_cooling("eastmoney", QUOTE)
    result = await router.call(QUOTE, "get_quote", "600519")
    assert result["source"] == "tencent"
    assert east.calls == 0  # 冷却期直接跳过，不再发请求


async def test_switch_back_after_dwell() -> None:
    east = _Port("eastmoney", fail=True)
    tencent = _Port("tencent")
    _, router, health, clock = _build(
        ["eastmoney", "tencent"], {"eastmoney": east, "tencent": tencent}
    )
    # 主源连续失败进冷却，漂移到腾讯
    for _ in range(3):
        health.record_failure("eastmoney", QUOTE, "timeout")
    first = await router.call(QUOTE, "get_quote", "600519")
    assert first["source"] == "tencent"
    # 主源被探活恢复为 ok，但滞回期内不切回
    health.record_success("eastmoney", QUOTE, 1)
    health.record_success("eastmoney", QUOTE, 1)
    assert health.get("eastmoney", QUOTE).status == "ok"
    still = await router.call(QUOTE, "get_quote", "600519")
    assert still["source"] == "tencent"
    # 滞回期过后自动切回主源
    east.fail = False
    clock.advance(301)
    back = await router.call(QUOTE, "get_quote", "600519")
    assert back["source"] == "eastmoney"


async def test_empty_result_fails_when_capability_does_not_allow_empty() -> None:
    east = _EmptyPort("eastmoney")
    tencent = _Port("tencent")
    _, router, health, _ = _build(
        ["eastmoney", "tencent"], {"eastmoney": east, "tencent": tencent}
    )
    result = await router.call(QUOTE, "get_quotes", ["600519"])
    assert "600519" in result
    assert health.get("eastmoney", QUOTE).status == "degraded"


async def test_selector_orders_ok_before_degraded() -> None:
    east = _Port("eastmoney")
    tencent = _Port("tencent")
    selector, _, health, _ = _build(
        ["eastmoney", "tencent"], {"eastmoney": east, "tencent": tencent}
    )
    health.record_failure("eastmoney", QUOTE, "timeout")  # degraded（阈值 1 时冷却）
    health.record_success("eastmoney", QUOTE, 5)
    health.record_success("eastmoney", QUOTE, 5)
    health.record_failure("tencent", QUOTE, "timeout")
    handles = await selector.order(QUOTE, "get_quote")
    assert [h.name for h in handles] == ["eastmoney", "tencent"]
    assert handles[0].status == "ok"
