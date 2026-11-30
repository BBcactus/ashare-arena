"""item 361：比赛账户交易闸门——报名后锁定、赛期内放行、赛后仍拒。

判据只有 `trading.application.contest_gate.ensure_contest_trading_open` 一处，
这里既测它在下单链上的效果（真走 place_order），也测它对非比赛账户/卖单的放行。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.shared.kernel.errors import DomainError
from app.shared.kernel.trading_rules import Side
from app.trading.application.contest_gate import ensure_contest_trading_open
from app.trading.application.orders import PlaceOrderCommand, place_order
from app.trading.domain.ports import ContestTradeGate
from tests.test_trading_order_flow import (
    CONTEST_ACCOUNT_ID,
    NOW,
    OWNER_PRINCIPAL_ID,
    PERSONAL_ACCOUNT_ID,
    TRADING_AGENT_ID,
    FakeMarket,
    FakeRepo,
    _add_contest_account,
    _bind,
    _settings,
    _setup,
)


def _set_contest(
    repo: FakeRepo,
    *,
    status: str = "applying",
    start: date = date(2026, 12, 1),
    end: date = date(2026, 12, 31),
    settled_at=None,
    name: str = "冬季赛",
) -> None:
    repo.contest_gates[1] = ContestTradeGate(
        contest_id=1,
        name=name,
        status=status,
        start_date=start,
        end_date=end,
        settled_at=settled_at,
    )


async def _buy_contest(repo: FakeRepo, market: FakeMarket):
    return await place_order(
        repo,
        market,
        _settings(),
        PlaceOrderCommand(
            code="600000",
            side="buy",
            price=Decimal("10.00"),
            qty=100,
            agent_id=TRADING_AGENT_ID,
            account_id=CONTEST_ACCOUNT_ID,
        ),
        principal_id=OWNER_PRINCIPAL_ID,
        now=NOW,
    )


def _contest_ready() -> tuple[FakeRepo, FakeMarket]:
    repo, market = _setup()
    _add_contest_account(repo)
    _bind(repo, TRADING_AGENT_ID, CONTEST_ACCOUNT_ID)
    return repo, market


@pytest.mark.asyncio
async def test_applying_contest_rejects_buy_with_not_started():
    """报名期（applying）：账户已建但比赛没开 → 拒单，不入队、不冻结。"""
    repo, market = _contest_ready()
    _set_contest(repo, status="applying")

    with pytest.raises(DomainError) as exc:
        await _buy_contest(repo, market)

    assert exc.value.code == "contest.not_started"
    assert "冬季赛" in exc.value.message and "未开赛" in exc.value.message
    assert exc.value.detail["phase"] == "applying"
    assert exc.value.detail["contest_id"] == 1
    assert exc.value.detail["start_date"] == "2026-12-01"
    assert repo.orders == {}
    assert repo.accounts[CONTEST_ACCOUNT_ID].frozen_cash == 0
    # 拒单照样留审计（append-only）
    assert repo.audits and repo.audits[-1].result == "rejected"


@pytest.mark.asyncio
async def test_running_contest_allows_buy():
    """赛期内：放行，正常入队（边界另一侧，防止闸门写成一律拒）。"""
    repo, market = _contest_ready()
    _set_contest(repo, status="running", start=date(2026, 11, 1))

    result = await _buy_contest(repo, market)

    assert result.fact["account_id"] == CONTEST_ACCOUNT_ID
    assert len(repo.orders) == 1


@pytest.mark.asyncio
async def test_phase_derived_from_dates_not_manual_status():
    """status 还是 applying，但 today 已落在赛期内 → phase=running，放行（自动解锁）。"""
    repo, market = _contest_ready()
    _set_contest(repo, status="applying", start=date(2026, 11, 1))

    result = await _buy_contest(repo, market)

    assert result.fact["account_id"] == CONTEST_ACCOUNT_ID


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "settled_at", "code"),
    [
        ("settling", None, "contest.finished"),
        ("finished", None, "contest.finished"),
        ("archived", None, "contest.finished"),
        ("cancelled", None, "contest.cancelled"),
    ],
)
async def test_ended_contest_still_rejects_buy(status, settled_at, code):
    """赛期已过 / 已结算 / 归档 / 取消：开仓仍拒。"""
    repo, market = _contest_ready()
    _set_contest(repo, status=status, start=date(2026, 1, 1), end=date(2026, 2, 1))

    with pytest.raises(DomainError) as exc:
        await _buy_contest(repo, market)

    assert exc.value.code == code
    assert exc.value.detail["status"] == status
    assert repo.orders == {}


@pytest.mark.asyncio
async def test_personal_account_unaffected_by_contest_gate():
    """个人账户不查比赛行：同一场比赛锁着也照常下单。"""
    repo, market = _setup()
    _set_contest(repo, status="applying")

    result = await place_order(
        repo,
        market,
        _settings(),
        PlaceOrderCommand(code="600000", side="buy", price=Decimal("10.00"), qty=100),
        now=NOW,
    )

    assert result.fact["account_id"] == PERSONAL_ACCOUNT_ID
    assert len(repo.orders) == 1


@pytest.mark.asyncio
async def test_missing_contest_row_fails_closed():
    """账户挂着 contest_id 但比赛行不存在（数据不一致）→ fail-closed。"""
    repo, market = _contest_ready()
    repo.contest_gates.clear()

    with pytest.raises(DomainError) as exc:
        await _buy_contest(repo, market)

    assert exc.value.code == "contest.not_found"
    assert exc.value.detail["contest_id"] == 1


@pytest.mark.asyncio
async def test_sell_on_locked_contest_account_is_allowed():
    """闸门只拦开仓：未开赛账户的卖单不经过比赛判定（平仓/撤单永远放行）。"""
    repo, _ = _contest_ready()
    _set_contest(repo, status="applying")

    await ensure_contest_trading_open(
        repo, repo.accounts[CONTEST_ACCOUNT_ID], side=Side.SELL, today=NOW.date()
    )
    await ensure_contest_trading_open(
        repo, repo.accounts[PERSONAL_ACCOUNT_ID], side=Side.BUY, today=NOW.date()
    )
