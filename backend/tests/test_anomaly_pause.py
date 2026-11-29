"""异常熔断（`anomaly_pause`）单测：规则边界 / 置位与事件 / 下单链路拦截 / 后台权限。

语义来自 `docs/risk-control.md` §五：只防自激（单次金额 / 每小时笔数 / 当日笔数），
只拦买入，账户 × 交易日置位，人工解除。这里逐条对着文档断，不测实现细节。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from starlette.requests import Request

from app.identity.api.admin_deps import require_admin
from app.identity.domain.admin import has_permission
from app.shared.events.domain.catalog import severity_of
from app.shared.kernel.errors import Forbidden, Unauthorized
from app.shared.kernel.time import CN_TZ
from app.trading.api import admin_risk_routes
from app.trading.application.anomaly import (
    EVENT_ANOMALY_PAUSE,
    active_anomaly,
    detect_order_anomaly,
    trip_anomaly,
)
from app.trading.application.orders import place_order
from app.trading.domain.anomaly import (
    CODE_ANOMALY_PAUSE,
    AnomalyRule,
    AnomalyThresholds,
    detect_anomaly,
)
from app.trading.domain.breaker import BreakerKind, BreakerStatus
from app.trading.domain.models import Account, Position
from tests.identity_fixtures import account_uuid, principal_uuid
from tests.test_trading_order_flow import (
    TODAY,
    FakeRepo,
    _buy,
    _sell,
    _settings,
    _setup,
)

T0 = datetime(2026, 11, 19, 10, 0, tzinfo=CN_TZ)


# ---------------- 规则边界（纯 domain） ----------------


def test_notional_rule_triggers_only_above_threshold():
    """金额是「> 阈值」：恰好 20 万不算异常，超一分就算。"""
    base = {"orders_last_hour": 0, "orders_today": 0}
    assert detect_anomaly(notional=Decimal(200000), **base) is None
    trip = detect_anomaly(notional=Decimal("200000.01"), **base)
    assert trip is not None
    assert trip.rule is AnomalyRule.ORDER_NOTIONAL
    assert trip.count == Decimal("200000.01")
    assert trip.threshold == Decimal(200000)


def test_count_rules_use_pre_order_count():
    """笔数用「本单之前」的存量：第 20 笔放行，第 21 笔才停（1 小时）；日线同理第 101 笔。"""
    thresholds = AnomalyThresholds()
    assert (
        detect_anomaly(
            notional=Decimal(1000), orders_last_hour=19, orders_today=50
        )
        is None
    )
    rate = detect_anomaly(
        notional=Decimal(1000), orders_last_hour=20, orders_today=50
    )
    assert rate is not None and rate.rule is AnomalyRule.ORDER_RATE
    assert rate.count == 21  # 报出的是「本单是第几笔」，对 agent 更可读

    daily = detect_anomaly(
        notional=Decimal(1000), orders_last_hour=0, orders_today=100
    )
    assert daily is not None and daily.rule is AnomalyRule.DAILY_ORDERS
    assert daily.threshold == thresholds.orders_per_day


def test_notional_takes_priority_over_counts():
    trip = detect_anomaly(notional=Decimal(300000), orders_last_hour=99, orders_today=999)
    assert trip is not None and trip.rule is AnomalyRule.ORDER_NOTIONAL


# ---------------- 置位 / 事件 / 解除 ----------------


@pytest.mark.asyncio
async def test_trip_anomaly_marks_breaker_and_emits_p0_once():
    repo, _ = _setup()
    account = repo.accounts[account_uuid(1)]

    trip = detect_anomaly(notional=Decimal(300000), orders_last_hour=0, orders_today=0)
    assert trip is not None
    saved = await trip_anomaly(repo, account=account, trip=trip, today=TODAY, now=T0)
    assert saved.kind is BreakerKind.ANOMALY_PAUSE
    assert saved.status is BreakerStatus.ACTIVE
    assert "rule=order_notional" in saved.note  # 无独立列，规则细节靠 note 留痕

    event = repo.events[-1]
    assert event.type == EVENT_ANOMALY_PAUSE
    assert severity_of(event.type) == 0  # P0：异常必须叫醒人
    assert event.dedupe_key == f"anomaly:p{principal_uuid(1)}:{AnomalyRule.ORDER_NOTIONAL}:2026-11-19"
    assert event.payload["rule"] == "order_notional"
    assert event.payload["account_id"] == account_uuid(1)

    # 再置位一次：不新增行、不重复投事件
    again = await trip_anomaly(
        repo, account=account, trip=trip, today=TODAY, now=T0 + timedelta(minutes=1)
    )
    assert again.id == saved.id
    assert len(repo.breakers) == 1
    assert len(repo.events) == 1


@pytest.mark.asyncio
async def test_active_anomaly_expires_next_day_and_after_clear():
    repo, _ = _setup()
    account = repo.accounts[account_uuid(1)]
    trip = detect_anomaly(notional=Decimal(300000), orders_last_hour=0, orders_today=0)
    assert trip is not None
    await trip_anomaly(repo, account=account, trip=trip, today=TODAY, now=T0)

    assert await active_anomaly(repo, account_uuid(1), TODAY) is not None
    # 跨日自然失效：不需要任何人操作
    assert await active_anomaly(repo, account_uuid(1), datetime(2026, 11, 20, tzinfo=CN_TZ).date()) is None

    cleared = await repo.clear_breaker(
        1, by="admin:ops", now=T0 + timedelta(minutes=5), note="已核查"
    )
    assert cleared.status is BreakerStatus.CLEARED
    assert await active_anomaly(repo, account_uuid(1), TODAY) is None


class _BusyRepo(FakeRepo):
    """模拟「一小时内已经下了 20 笔」，只影响笔数统计。"""

    async def count_orders_since(self, account_id: UUID, since, *, until=None) -> int:
        return 20


@pytest.mark.asyncio
async def test_detect_order_anomaly_reads_order_counts_from_repo():
    repo = _BusyRepo()
    account = Account(
        id=1,
        principal_id=principal_uuid(1),
        initial_capital=Decimal(100000),
        cash=Decimal(100000),
        withdrawable_cash=Decimal(100000),
    )
    trip = await detect_order_anomaly(
        repo,
        account=account,
        notional=Decimal(1000),
        today=TODAY,
        now=T0,
    )
    assert trip is not None and trip.rule is AnomalyRule.ORDER_RATE


# ---------------- 下单链路 ----------------


@pytest.mark.asyncio
async def test_oversized_order_is_rejected_and_pauses_account_for_the_day():
    """单次金额超限：本单被拒 + 置位，之后连小单买不进，卖出照常。"""
    repo, market = _setup(cash="1000000.00")
    with pytest.raises(Forbidden) as first:
        await place_order(repo, market, _settings(), _buy(30000), now=T0 + timedelta(seconds=0))
    assert first.value.code == CODE_ANOMALY_PAUSE
    assert first.value.detail["rule"] == "order_notional"
    assert first.value.detail["breaker_id"] == 1
    # 拒单也进审计，分层是平台（不是行情/券商）
    assert repo.audits[-1].result == "rejected"
    assert repo.audits[-1].detail["scope"] == "platform"
    assert repo.orders == {}  # 本单没落地

    repo.positions[(account_uuid(1), "600000")] = Position(
        account_id=account_uuid(1), code="600000", qty_total=500, qty_available=500
    )
    with pytest.raises(Forbidden) as second:
        await place_order(repo, market, _settings(), _buy(100), now=T0 + timedelta(seconds=10))
    assert second.value.code == CODE_ANOMALY_PAUSE
    assert "异常暂停" in second.value.message
    assert len(repo.breakers) == 1  # 第二单不再重复置位

    # 平仓放行：止损通道不能被异常暂停堵住
    result = await place_order(
        repo, market, _settings(), _sell(100), now=T0 + timedelta(seconds=20)
    )
    assert result.fact["status"] == "submitted"


@pytest.mark.asyncio
async def test_cleared_pause_allows_buying_again():
    repo, market = _setup(cash="1000000.00")
    with pytest.raises(Forbidden):
        await place_order(repo, market, _settings(), _buy(30000), now=T0 + timedelta(seconds=0))
    await repo.clear_breaker(
        1, by="admin:ops", now=T0 + timedelta(seconds=5), note="人工核查通过"
    )
    result = await place_order(
        repo, market, _settings(), _buy(100), now=T0 + timedelta(seconds=15)
    )
    assert result.fact["status"] == "submitted"


# ---------------- 后台端点权限 ----------------


def _request(method: str = "POST", *, header_csrf: bool = False, cookie: str | None = None) -> Request:
    headers = []
    if header_csrf:
        headers.append((b"x-admin-request", b"1"))
    if cookie is not None:
        headers.append((b"cookie", f"zt_admin={cookie}".encode()))
    return Request(
        {
            "type": "http",
            "method": method,
            "path": "/api/v1/admin/risk/status",
            "headers": headers,
            "query_string": b"",
            "scheme": "http",
            "server": ("test", 80),
            "client": ("127.0.0.1", 1),
        }
    )


@pytest.mark.asyncio
async def test_admin_risk_write_requires_csrf_header_and_session():
    """后台写风控 = 高危：缺 `X-Admin-Request` 直接 403，没会话 401（两道都在登录之后）。"""
    dependency = require_admin("risk:killswitch:write")
    with pytest.raises(Forbidden):
        await dependency(_request())
    with pytest.raises(Unauthorized):
        await dependency(_request(header_csrf=True))


def test_admin_risk_routes_are_guarded_by_risk_permissions():
    """每个后台风控路由都挂权限依赖：读 = risk:param:write，写 = risk:killswitch:write。"""
    seen: dict[str, set[str | None]] = {}
    for route in admin_risk_routes.router.routes:
        # 只看带权限点的依赖：router 级还挂着参数守门等无权限依赖（item 152）
        permissions = {
            getattr(dep.call, "permission", None)
            for dep in route.dependant.dependencies
            if getattr(dep.call, "permission", None)
        }
        seen[route.path] = permissions
    assert seen == {
        "/api/v1/admin/risk/status": {"risk:param:write"},
        "/api/v1/admin/risk/checks": {"risk:param:write"},
        "/api/v1/admin/risk/kill-switch": {"risk:killswitch:write"},
        "/api/v1/admin/risk/breakers/{breaker_id}/clear": {"risk:killswitch:write"},
    }


def test_risk_permissions_do_not_leak_between_roles():
    """analyst 没有任何 risk 写权限；operator 有 killswitch；不存在 risk 读权限点。"""
    analyst = ("market:data:read", "identity:user:read")
    operator = ("risk:killswitch:write", "risk:param:write", "account:account:read")
    assert not has_permission(analyst, "risk:killswitch:write")
    assert not has_permission(analyst, "risk:param:write")
    assert has_permission(operator, "risk:killswitch:write")
    assert has_permission(operator, "risk:param:write")
    assert not has_permission(operator, "account:account:delete")
