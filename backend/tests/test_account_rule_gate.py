"""账户规则闸门（item 275 / S2）：板块权限 + 打法白/黑名单在下单路径生效。

钉住四件事：

1. **板块**：只拦 BUY，卖出永远放行；没开通的板块拒单时给出中文板块名与允许列表。
2. **打法**：白名单只放行名单内的打法、黑名单优先；白名单非空但拿不到打法时 fail-closed。
3. **来源**：打法取 agent 绑定的主打法（`agent.playbook_id`），不是请求体里可伪造的字段。
4. **留痕**：拒单不入队、不冻资金，落 rejected 审计与 `trading.order_rejected` 事件。

为什么用假仓储：闸门是用例层的纯判断（读 `account.rules` + 一次主打法只读查询），
假仓储能精确断言「没入队、没冻结、拒单原因码对不对」；真库的列映射由
`tests/test_account_board_gate_db.py` 覆盖（建临时账户、用真仓储读回规则再跑判据）。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from uuid import UUID

import pytest

from app.shared.kernel.errors import Forbidden
from app.shared.kernel.time import CN_TZ
from app.trading.application.orders import PlaceOrderCommand, place_order
from app.trading.domain.account_rules import (
    ALL_BOARDS,
    CODE_BOARD,
    CODE_FORBIDDEN,
    CODE_PLAYBOOK,
    AccountRules,
)
from app.trading.domain.models import Position, Security
from tests.identity_fixtures import account_uuid, agent_uuid
from tests.test_trading_order_flow import FakeMarket, FakeRepo, _bind, _quote, _settings, _setup

NOW = datetime(2026, 11, 19, 10, 0, tzinfo=CN_TZ)
AGENT_ID = agent_uuid(2)


def _gem_setup() -> tuple[FakeRepo, FakeMarket]:
    """创业板标的：账户默认规则只放行主板，所以这是「没开通板块」的对照组。"""
    repo, market = _setup()
    repo.securities["300750"] = Security("300750", "宁德时代", "SZ", "gem", False, "listed")
    market._quote = replace(_quote(), code="300750", name="宁德时代")
    return repo, market


def _buy(code: str = "600000", *, agent_id: UUID | None = None, qty: int = 100):
    return PlaceOrderCommand(
        code=code,
        side="buy",
        price=Decimal("10.00"),
        qty=qty,
        agent_id=agent_id,
        reason="test",
    )


def _sell(code: str = "600000", *, qty: int = 100):
    return PlaceOrderCommand(
        code=code, side="sell", price=Decimal("10.00"), qty=qty, reason="test"
    )


def _hold(repo: FakeRepo, code: str, qty: int = 500) -> None:
    repo.positions[(account_uuid(1), code)] = Position(
        account_id=account_uuid(1),
        code=code,
        qty_total=qty,
        qty_available=qty,
        cost_price=Decimal("10.00"),
        last_price=Decimal("10.00"),
    )


# --------------------------------------------------------------------- 板块权限


@pytest.mark.asyncio
async def test_board_gate_rejects_buy_on_unopened_board():
    repo, market = _gem_setup()
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy("300750"), now=NOW)

    assert excinfo.value.code == CODE_BOARD
    # agent 读得懂就能自己改：说清哪个板块（中文 + key）、本账户允许什么
    assert "创业板（gem）" in excinfo.value.message
    assert "主板" in excinfo.value.message
    assert excinfo.value.detail["board"] == "gem"
    assert excinfo.value.detail["allowed_boards"] == ["main"]
    assert repo.orders == {}  # 拒单不入队
    assert repo.accounts[account_uuid(1)].frozen_cash == Decimal("0.00")
    assert repo.audits[-1].result == "rejected"
    assert repo.audits[-1].detail["error"] == CODE_BOARD
    assert repo.events[-1].type == "trading.order_rejected"


@pytest.mark.asyncio
async def test_board_gate_allows_buy_when_board_opened():
    repo, market = _gem_setup()
    repo.accounts[account_uuid(1)].rules = AccountRules(allowed_boards=ALL_BOARDS)
    result = await place_order(repo, market, _settings(), _buy("300750"), now=NOW)
    assert result.fact["status"] == "submitted"
    assert repo.orders[1].code == "300750"


@pytest.mark.asyncio
async def test_board_gate_never_blocks_sell():
    """板块权限收回不影响平仓：否则规则收紧会把已有仓位锁成裸仓。"""
    repo, market = _gem_setup()
    _hold(repo, "300750")
    result = await place_order(repo, market, _settings(), _sell("300750"), now=NOW)
    assert result.fact["status"] == "submitted"
    assert repo.positions[(account_uuid(1), "300750")].frozen_qty == 100


@pytest.mark.asyncio
async def test_zero_board_account_says_so():
    """显式空数组 = 一个板块都不许买（不是「没配，回落主板」）。"""
    repo, market = _gem_setup()
    repo.accounts[account_uuid(1)].rules = AccountRules(allowed_boards=frozenset())
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy("600000"), now=NOW)
    assert excinfo.value.code == CODE_BOARD
    assert "未开通任何板块" in excinfo.value.message


# --------------------------------------------------------------------- 打法白/黑名单


@pytest.mark.asyncio
async def test_playbook_whitelist_allows_listed_playbook():
    repo, market = _setup()
    _bind(repo, AGENT_ID)
    repo.playbooks[AGENT_ID] = "daban"
    repo.accounts[account_uuid(1)].rules = AccountRules(allowed_playbooks=("daban", "shouban"))
    result = await place_order(repo, market, _settings(), _buy(agent_id=AGENT_ID), now=NOW)
    assert result.fact["status"] == "submitted"


@pytest.mark.asyncio
async def test_playbook_whitelist_rejects_outsider():
    repo, market = _setup()
    _bind(repo, AGENT_ID)
    repo.playbooks[AGENT_ID] = "jieli"
    repo.accounts[account_uuid(1)].rules = AccountRules(allowed_playbooks=("daban", "shouban"))
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy(agent_id=AGENT_ID), now=NOW)
    assert excinfo.value.code == CODE_PLAYBOOK
    assert excinfo.value.detail == {
        "playbook": "jieli",
        "allowed_playbooks": ["daban", "shouban"],
    }
    assert repo.orders == {}


@pytest.mark.asyncio
async def test_playbook_forbidden_wins_over_whitelist():
    """黑名单是显式禁令：同时出现在白名单里也要拒。"""
    repo, market = _setup()
    _bind(repo, AGENT_ID)
    repo.playbooks[AGENT_ID] = "jieli"
    repo.accounts[account_uuid(1)].rules = AccountRules(
        allowed_playbooks=("daban", "jieli"), forbidden=("jieli",)
    )
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy(agent_id=AGENT_ID), now=NOW)
    assert excinfo.value.code == CODE_FORBIDDEN
    assert excinfo.value.detail["playbook"] == "jieli"


@pytest.mark.asyncio
async def test_whitelist_fails_closed_when_agent_has_no_playbook():
    """白名单非空但拿不到打法 → 拒，否则白名单对「没绑主打法的 agent」形同虚设。"""
    repo, market = _setup()
    _bind(repo, AGENT_ID)
    repo.accounts[account_uuid(1)].rules = AccountRules(allowed_playbooks=("daban",))
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy(agent_id=AGENT_ID), now=NOW)
    assert excinfo.value.code == CODE_PLAYBOOK
    assert excinfo.value.detail["playbook"] is None
    assert "没有关联打法" in excinfo.value.message


@pytest.mark.asyncio
async def test_blacklist_only_does_not_block_orders_without_playbook():
    """只配黑名单时，脚本单（无 agent / 无打法）照常放行——没有打法就没有越权。"""
    repo, market = _setup()
    repo.accounts[account_uuid(1)].rules = AccountRules(forbidden=("jieli",))
    result = await place_order(repo, market, _settings(), _buy(), now=NOW)
    assert result.fact["status"] == "submitted"


@pytest.mark.asyncio
async def test_playbook_gate_never_blocks_sell():
    """打法被换掉不能让人卖不出去：卖出只认持仓与资金。"""
    repo, market = _setup()
    _bind(repo, AGENT_ID)
    _hold(repo, "600000")
    repo.playbooks[AGENT_ID] = "jieli"
    repo.accounts[account_uuid(1)].rules = AccountRules(allowed_playbooks=("daban",))
    result = await place_order(
        repo,
        market,
        _settings(),
        PlaceOrderCommand(
            code="600000",
            side="sell",
            price=Decimal("10.00"),
            qty=100,
            agent_id=AGENT_ID,
        ),
        now=NOW,
    )
    assert result.fact["status"] == "submitted"
