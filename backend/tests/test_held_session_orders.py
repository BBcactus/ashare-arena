"""held（平台唤醒）会话自主下单（item 129 / item 480）。

owner 裁决（2026-12-10）：「agent 能赌，不做任何限制，跟人一样」。held 与 owner 指令
**完全同权**，没有每日笔数、也没有授权档位；这组测试证明剩下的闸仍在生效：

- 时段闸（`trading.application.session_window`）：凡是 `can_place=True` 的时段都能下
  （含 09:15–09:20 / 09:20–09:25 / 09:25–09:30 开盘竞价、午休收单排队、
  14:57–15:00 收盘竞价）；只有盘前/收盘后/非交易日拒（item 478 二期）；
- 账户闸：mandate 三档（这里用日亏熔断代表）对 held 照常生效。

撤单不是例外：交易所的集合竞价撤单锁定期（09:20–09:25 / 14:57–15:00）一律拒，
盘前 09:15 前、收盘 15:00 后也拒（item 88 P1-3：`order.cancel_closed`）；
午休 11:30–13:00 按「收单排队」口径可撤（排队，13:00 生效）。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal

import pytest

from app.shared.kernel.errors import Conflict, Forbidden
from app.shared.kernel.time import CN_TZ
from app.trading.application.orders import PlaceOrderCommand, cancel_order, place_order
from app.trading.application.session_window import CODE_HELD_SESSION_FORBIDDEN
from app.trading.domain.mandate import CODE_DAILY_LOSS
from tests.identity_fixtures import account_uuid
from tests.test_trading_order_flow import FakeMarket, _quote, _settings, _setup

TODAY = date(2026, 11, 19)  # 周四，非节假日


def _at(hh: int, mm: int) -> datetime:
    return datetime(2026, 11, 19, hh, mm, tzinfo=CN_TZ)


def _market(now: datetime) -> FakeMarket:
    """行情 as_of 跟下单时刻对齐——否则先撞 `quote.stale`，测不到时段闸本身。"""
    return FakeMarket(replace(_quote(), as_of=now))


def _held(qty: int = 100, *, price: str = "10.00") -> PlaceOrderCommand:
    return PlaceOrderCommand(
        code="600000",
        side="buy",
        price=Decimal(price),
        qty=qty,
        session_access="held",
        session_id="run-held-1",
    )


def _owner(cmd: PlaceOrderCommand) -> PlaceOrderCommand:
    """同一笔单，改成 owner 显式指令（full）下发。"""
    return replace(cmd, session_access="full", session_id=None)


@pytest.mark.asyncio
@pytest.mark.parametrize(("hh", "mm"), [(9, 31), (14, 30)])
async def test_held_can_place_in_continuous_session(hh: int, mm: int) -> None:
    """连续竞价（9:31 / 14:30）：held 可下单，且审计标出「平台唤醒后自己下的」。"""
    repo, _ = _setup()
    now = _at(hh, mm)
    await place_order(repo, _market(now), _settings(), _held(), now=now)

    assert len(repo.orders) == 1
    assert repo.commits == 1
    success = [a for a in repo.audits if a.action == "place_order" and a.result == "success"]
    assert success[-1].detail["access"] == "held"
    assert success[-1].detail["session_id"] == "run-held-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hh", "mm", "auction_pending"),
    [
        (9, 16, True),   # 09:15–09:20 可挂可撤
        (9, 22, True),   # 09:20–09:25 可挂不可撤（交易所规则，不是 held 的限制）
        (9, 27, True),   # 09:25–09:30 券商暂存，09:30 转连续竞价
        (11, 31, False), # 午休收单排队
        (14, 58, False), # 收盘竞价 14:57–15:00
    ],
)
async def test_held_can_place_wherever_full_can(
    hh: int, mm: int, auction_pending: bool
) -> None:
    """item 478 二期：held 与 full 同权挂单，凡是能挂单的时段都能下。

    owner 原话「不做任何限制，跟人一样」——09:20–09:25 与 14:57–15:00 能挂不能撤是
    交易所撤单锁（对人一样），不是对 held 的额外限制；`risk.held_auction_forbidden` 退役。
    """
    repo, _ = _setup()
    now = _at(hh, mm)
    await place_order(repo, _market(now), _settings(), _held(), now=now)

    order = next(iter(repo.orders.values()))
    assert order.auction_pending is auction_pending
    assert order.status.value == "submitted"
    success = [a for a in repo.audits if a.action == "place_order" and a.result == "success"]
    assert success[-1].detail["access"] == "held"

    # 同一时刻 owner 指令也能下：证明放宽的是「时段」，不是把闸门整段删掉。
    owner_repo, _ = _setup()
    await place_order(
        owner_repo, _market(now), _settings(), _owner(_held()), now=now
    )
    assert len(owner_repo.orders) == 1


@pytest.mark.asyncio
async def test_held_auction_order_can_be_cancelled_before_lock() -> None:
    """可撤的边界仍在：09:16 挂错，09:19（锁前）撤掉必须成功。"""
    repo, _ = _setup()
    placed_at = _at(9, 16)
    await place_order(repo, _market(placed_at), _settings(), _held(), now=placed_at)
    order = next(iter(repo.orders.values()))

    await cancel_order(
        repo,
        _settings(),
        order.id,
        reason="挂错撤单",
        agent_id=None,
        now=_at(9, 19),
    )
    assert repo.orders[order.id].status.value == "cancelled"


@pytest.mark.asyncio
async def test_held_blocked_after_close() -> None:
    """15:30 已收盘：held 拒（沿用 held 会话错误码）。"""
    repo, _ = _setup()
    now = _at(15, 30)
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, _market(now), _settings(), _held(), now=now)

    assert excinfo.value.code == CODE_HELD_SESSION_FORBIDDEN
    assert not repo.orders


@pytest.mark.asyncio
async def test_held_has_no_daily_quota() -> None:
    """item 480：held 不再有每日笔数上限，下满旧默认的 10 笔后仍能继续。"""
    repo, _ = _setup()
    # 账户自身 mandate 的每日笔数上限照旧（人也有）；这里放宽它，单独验 item 480 的额度退役。
    account = repo.accounts[account_uuid(1)]
    account.rules = replace(
        account.rules,
        mandate=replace(account.rules.mandate, max_trades_per_day=100),
    )
    now = _at(10, 0)
    market = _market(now)

    for _ in range(12):
        await place_order(repo, market, _settings(), _held(), now=now)
    await place_order(repo, market, _settings(), _owner(_held()), now=now)

    assert len(repo.orders) == 13
    assert all(o.status.value == "submitted" for o in repo.orders.values())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hh", "mm", "code"),
    [
        (9, 20, "order.auction_cancel_locked"),
        (9, 24, "order.auction_cancel_locked"),
        (14, 58, "order.closing_auction_cancel_locked"),
    ],
)
async def test_cancel_blocked_in_auction_locks(
    hh: int, mm: int, code: str
) -> None:
    """交易所撤单锁定期（09:20–09:25 / 14:57–15:00）一律拒，held 也不例外。"""
    repo, _ = _setup()
    placed_at = _at(10, 0)
    await place_order(repo, _market(placed_at), _settings(), _held(), now=placed_at)
    order = next(iter(repo.orders.values()))

    with pytest.raises(Conflict) as excinfo:
        await cancel_order(
            repo,
            _settings(),
            order.id,
            reason="风控告警下平仓",
            agent_id=None,
            now=_at(hh, mm),
        )
    assert excinfo.value.code == code
    assert repo.orders[order.id].status.value == "submitted"


@pytest.mark.asyncio
@pytest.mark.parametrize(("hh", "mm"), [(9, 19), (9, 25), (12, 0)])
async def test_cancel_allowed_outside_auction_locks(hh: int, mm: int) -> None:
    """锁定期外（09:25 定价后、午休排队）撤单照常——held 下的单也能撤。"""
    repo, _ = _setup()
    placed_at = _at(10, 0)
    await place_order(repo, _market(placed_at), _settings(), _held(), now=placed_at)
    order = next(iter(repo.orders.values()))

    await cancel_order(
        repo,
        _settings(),
        order.id,
        reason="风控告警下平仓",
        agent_id=None,
        now=_at(hh, mm),
    )
    assert repo.orders[order.id].status.value == "cancelled"


@pytest.mark.asyncio
async def test_cancel_rejected_after_close() -> None:
    """15:00 收盘后撤单关闭（item 88 P1-3：order.cancel_closed），委托保持原状。"""
    repo, _ = _setup()
    placed_at = _at(10, 0)
    await place_order(repo, _market(placed_at), _settings(), _held(), now=placed_at)
    order = next(iter(repo.orders.values()))

    with pytest.raises(Conflict) as excinfo:
        await cancel_order(
            repo, _settings(), order.id, reason="收盘后补撤", agent_id=None, now=_at(15, 30)
        )
    assert excinfo.value.code == "order.cancel_closed"
    assert repo.orders[order.id].status.value == "submitted"


@pytest.mark.asyncio
async def test_daily_loss_gate_applies_to_held_too() -> None:
    """时段闸之外，账户 mandate 的日亏熔断照样拦住 held 并置位熔断。"""
    repo, _ = _setup(cash="96000.00")
    account = repo.accounts[account_uuid(1)]
    account.day_start_equity = Decimal("100000.00")
    account.day_start_date = TODAY

    now = _at(10, 0)
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, _market(now), _settings(), _held(), now=now)

    assert excinfo.value.code == CODE_DAILY_LOSS
    assert len(repo.breakers) == 1  # 触及即熔断
    assert not repo.orders

