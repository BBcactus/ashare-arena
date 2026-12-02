"""熔断单测：置位 / 幂等 / 当日有效 / 人工解除 / 巡检（`docs/risk-control.md` §三、§五）。"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal

import pytest

from app.shared.kernel.time import CN_TZ
from app.trading.application.breaker import (
    EVENT_DAILY_LOSS,
    active_breaker,
    clear_breaker,
    scan_daily_loss,
    trip_daily_loss,
)
from app.trading.domain.breaker import BreakerStatus, loss_ratio
from app.trading.domain.mandate import AgentProfile, MandateLimits, equity_snapshot
from app.trading.domain.models import Account, Position

NOW = datetime(2026, 11, 20, 10, 0, tzinfo=CN_TZ)
TODAY = date(2026, 11, 20)
NEXT = date(2026, 11, 21)


class FakeRepo:
    def __init__(self) -> None:
        self.accounts: list[Account] = []
        self.positions: dict[int, list[Position]] = {}
        self.breakers: dict[int, object] = {}
        self.events: list = []
        self.bindings: dict[int, list] = {}

    async def list_accounts(self) -> list[Account]:
        return list(self.accounts)

    async def list_bindings_by_account(self, account_id: int, *, active_only: bool = True):
        return list(self.bindings.get(account_id, []))

    async def list_positions(self, account_id: int) -> list[Position]:
        return list(self.positions.get(account_id, []))

    async def add_breaker(self, breaker):
        existing = await self.get_breaker(breaker.account_id, breaker.day)
        if existing is not None:
            return existing
        breaker = replace(breaker, id=len(self.breakers) + 1)
        self.breakers[breaker.id] = breaker
        return breaker

    async def get_breaker(self, account_id: int, day: date, kind=None):
        for breaker in self.breakers.values():
            if breaker.account_id == account_id and breaker.day == day:
                return breaker
        return None

    async def list_breakers(self, *, status=None, limit: int = 100):
        rows = list(self.breakers.values())
        if status is not None:
            rows = [b for b in rows if b.status == status]
        return rows[:limit]

    async def clear_breaker(self, breaker_id: int, *, by: str, now, note: str = ""):
        breaker = replace(
            self.breakers[breaker_id],
            status=BreakerStatus.CLEARED,
            cleared_at=now,
            cleared_by=by,
        )
        self.breakers[breaker_id] = breaker
        return breaker

    async def emit(self, event) -> bool:
        self.events.append(event)
        return True


class FakeProfiles:
    def __init__(self, profiles: dict[int, AgentProfile]) -> None:
        self.profiles = profiles

    async def profile_of_agent(self, agent_id: int) -> AgentProfile | None:
        return next((p for p in self.profiles.values() if p.agent_id == agent_id), None)

    async def profile_of_principal(self, principal_id: int) -> AgentProfile | None:
        return self.profiles.get(principal_id)


def _account(
    *,
    cash: str = "96000.00",
    start: str | None = "100000.00",
    account_id: int = 1,
    baseline_day: date | None = None,
    archived: bool = False,
) -> Account:
    return Account(
        id=account_id,
        principal_id=1,
        name=f"账户{account_id}",
        initial_capital=Decimal("100000.00"),
        cash=Decimal(cash),
        day_start_equity=Decimal(start) if start else None,
        day_start_date=(baseline_day or TODAY) if start else None,
        archived_at=datetime(2026, 11, 19, 9, 0, tzinfo=CN_TZ) if archived else None,
    )


def _position(last_price: str = "10.00", qty: int = 100, code: str = "600000") -> Position:
    return Position(
        account_id=1,
        code=code,
        qty_total=qty,
        qty_available=qty,
        cost_price=Decimal("10.00"),
        last_price=Decimal(last_price),
    )


@pytest.mark.asyncio
async def test_trip_sets_breaker_and_emits_p0_event():
    repo = FakeRepo()
    account = _account()
    breaker = await trip_daily_loss(
        repo,
        account=account,
        snapshot=equity_snapshot(account.cash, []),
        limits=MandateLimits(),
        today=TODAY,
        now=NOW,
        agent_id=7,
    )
    assert breaker is not None
    assert breaker.status is BreakerStatus.ACTIVE
    assert breaker.loss_pct == Decimal("0.040000")
    assert breaker.agent_key == "7"
    assert len(repo.events) == 1
    event = repo.events[0]
    assert event.type == EVENT_DAILY_LOSS
    # item 385：按账户去重，一个 agent 的第二个账户不会被吞掉事件
    assert event.dedupe_key == f"dailyloss:1:{TODAY.isoformat()}"
    assert event.origin == "rule"
    assert event.payload["loss_pct"] == "0.040000"
    assert event.payload["agent_id"] == 7
    assert event.payload["account_id"] == 1
    assert event.payload["account_name"] == "账户1"


@pytest.mark.asyncio
async def test_trip_is_idempotent_within_a_day():
    repo = FakeRepo()
    account = _account()
    snapshot = equity_snapshot(account.cash, [])
    first = await trip_daily_loss(
        repo, account=account, snapshot=snapshot, limits=MandateLimits(), today=TODAY, now=NOW
    )
    second = await trip_daily_loss(
        repo, account=account, snapshot=snapshot, limits=MandateLimits(), today=TODAY, now=NOW
    )
    assert first is not None and second is not None
    assert first.id == second.id
    assert len(repo.breakers) == 1
    assert len(repo.events) == 1  # 一天只吵一次


@pytest.mark.asyncio
async def test_trip_skips_when_below_limit_or_no_baseline_or_unpriced():
    repo = FakeRepo()
    # 亏 2%，没到 3%
    ok_account = _account(cash="98000.00")
    assert (
        await trip_daily_loss(
            repo,
            account=ok_account,
            snapshot=equity_snapshot(ok_account.cash, []),
            limits=MandateLimits(),
            today=TODAY,
            now=NOW,
        )
        is None
    )
    # 没有当日基准
    no_base = _account(start=None)
    assert (
        await trip_daily_loss(
            repo,
            account=no_base,
            snapshot=equity_snapshot(no_base.cash, []),
            limits=MandateLimits(),
            today=TODAY,
            now=NOW,
        )
        is None
    )
    # 持仓拿不到价：估值不可信，不置位（也不当 0 算成巨亏）
    unpriced = _account()
    snapshot = equity_snapshot(unpriced.cash, [_position(last_price="0")])
    assert not snapshot.priced
    assert (
        await trip_daily_loss(
            repo,
            account=unpriced,
            snapshot=snapshot,
            limits=MandateLimits(),
            today=TODAY,
            now=NOW,
        )
        is None
    )
    # 日初不是今天：昨天/更早的基准不能拿来算今天的亏损（item 385）
    stale = _account(baseline_day=date(2026, 11, 19))
    assert (
        await trip_daily_loss(
            repo,
            account=stale,
            snapshot=equity_snapshot(stale.cash, []),
            limits=MandateLimits(),
            today=TODAY,
            now=NOW,
        )
        is None
    )
    # 权益 <= 0：账户被清零/刚建户，不是「亏 100%」，不置位
    zero = _account(cash="0.00")
    assert (
        await trip_daily_loss(
            repo,
            account=zero,
            snapshot=equity_snapshot(zero.cash, []),
            limits=MandateLimits(),
            today=TODAY,
            now=NOW,
        )
        is None
    )
    assert repo.breakers == {} and repo.events == []


@pytest.mark.asyncio
async def test_breaker_expires_next_day_and_clear_requires_human():
    repo = FakeRepo()
    account = _account()
    breaker = await trip_daily_loss(
        repo,
        account=account,
        snapshot=equity_snapshot(account.cash, []),
        limits=MandateLimits(),
        today=TODAY,
        now=NOW,
    )
    assert breaker is not None
    assert await active_breaker(repo, 1, TODAY) is not None
    assert await active_breaker(repo, 1, NEXT) is None  # 跨日自动失效

    cleared = await clear_breaker(repo, breaker.id or 0, by="owner:dev", note="人工复核")
    assert cleared.status is BreakerStatus.CLEARED
    assert cleared.cleared_by == "owner:dev"
    assert await active_breaker(repo, 1, TODAY) is None
    assert len(repo.breakers) == 1  # 不删行，留痕


def test_loss_ratio_rounds_up():
    assert loss_ratio(Decimal(100000), Decimal(97000)) == Decimal("0.030000")
    assert loss_ratio(Decimal(100000), Decimal("96999.99")) == Decimal("0.030001")


@pytest.mark.asyncio
async def test_scan_trips_breaching_account_with_agent_mandate():
    repo = FakeRepo()
    repo.accounts = [_account(cash="96000.00")]  # 亏 4%
    # 该 agent 的 mandate 允许 5% → 不该熔断
    loose = FakeProfiles({1: AgentProfile(agent_id=7, limits=MandateLimits(max_daily_loss_pct=Decimal("0.05")))})
    report = await scan_daily_loss(repo, loose, default_limits=MandateLimits(), now=NOW)
    assert report["tripped"] == 0
    assert repo.breakers == {}

    # 默认阈值 3% → 熔断，事件带 agent_id
    report = await scan_daily_loss(repo, None, default_limits=MandateLimits(), now=NOW)
    assert report["tripped"] == 1
    assert report["already"] == 0
    assert repo.events[0].payload["agent_id"] is None
    # 再扫一遍：已置位，不再投事件
    report = await scan_daily_loss(repo, None, default_limits=MandateLimits(), now=NOW)
    assert report["tripped"] == 0
    assert report["already"] == 1
    assert len(repo.events) == 1


@pytest.mark.asyncio
async def test_scan_reports_gaps_instead_of_guessing():
    repo = FakeRepo()
    repo.accounts = [
        _account(cash="90000.00", start=None, account_id=2),  # 无基准
        _account(cash="90000.00", account_id=3),  # 有基准但持仓没价
    ]
    repo.positions[3] = [_position(last_price="0")]
    report = await scan_daily_loss(repo, FakeProfiles({}), default_limits=MandateLimits(), now=NOW)
    assert report["tripped"] == 0
    gaps = report["gaps"]
    assert "account:3.quote.missing" in gaps
    assert any("无基准权益" in g for g in gaps)
    # 无基准 / 无价的账户在取档案之前就退出了，不该再报 agent 缺失（少一条噪音）
    assert not any("agent.missing" in g for g in gaps)


@pytest.mark.asyncio
async def test_scan_skips_archived_account_even_with_stale_baseline():
    """item 385 复现：12-01 归档清零的账户还挂着 11-30 的日初 99000。

    归属 agent 的 active binding 已随归档解除，巡检会按 principal 回退算出
    「0 权益 vs 99000 = 亏 100%」并每天 09:31 置位一次。归档账户不该再被评估。
    """
    repo = FakeRepo()
    repo.accounts = [
        _account(
            cash="0.00",
            start="99000.00",
            account_id=17,
            baseline_day=date(2026, 11, 19),
            archived=True,
        )
    ]
    report = await scan_daily_loss(repo, None, default_limits=MandateLimits(), now=NOW)

    assert report["tripped"] == 0
    assert report["archived"] == 1
    assert repo.breakers == {} and repo.events == []
    assert any("已归档账户" in g for g in report["gaps"])


@pytest.mark.asyncio
async def test_scan_skips_stale_baseline_and_zero_equity():
    """未归档账户的两条边界：日初过期 → 无基准；日初是今天但权益 0 → 无法计算。"""
    repo = FakeRepo()
    repo.accounts = [
        _account(cash="0.00", start="99000.00", account_id=2, baseline_day=date(2026, 11, 19)),
        _account(cash="0.00", start="99000.00", account_id=3),
    ]
    report = await scan_daily_loss(repo, None, default_limits=MandateLimits(), now=NOW)

    assert report["tripped"] == 0
    assert repo.breakers == {}
    assert "account:2.baseline.stale" in report["gaps"]
    assert "account:3.equity.not_positive" in report["gaps"]
