"""agent 自设交易规则（片 B）：参数校验、五类规则的判定边界、下单前拦截与 CRUD 归属。

钉住四件事：

1. 规则是**确定性纯函数**：同样的规则 + 同样的下单事实，结果只由参数决定；
2. 五类规则各有「刚好通过 / 刚好命中」的边界用例，命中即拒；
3. 规则只拦 BUY：卖出、停用规则、非本人规则都不影响下单；
4. `rule_*` 用例只动自己的规则，别人的规则一律 404。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from decimal import Decimal

import pytest

from app.shared.kernel.errors import Conflict, Forbidden, InvalidArgument, NotFound
from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Side
from app.trading.application import rules as rules_uc
from app.trading.application.orders import PlaceOrderCommand, place_order
from app.trading.domain.account_rules import AccountRules
from app.trading.domain.models import Position, Security
from app.trading.domain.trade_rule import (
    RuleContext,
    RuleType,
    TradeRule,
    evaluate_rule,
    evaluate_rules,
    parse_rule_params,
)
from tests.identity_fixtures import agent_uuid
from tests.test_trading_order_flow import FakeMarket, FakeRepo, _bind, _settings, _setup

NOW = datetime(2026, 11, 19, 10, 0, tzinfo=CN_TZ)
AGENT_ID = agent_uuid(2)
OTHER_AGENT_ID = agent_uuid(3)


def _rule(rule_type: RuleType, params: dict, *, rule_id: int = 1, enabled: bool = True) -> TradeRule:
    return TradeRule(
        id=rule_id,
        agent_id=AGENT_ID,
        rule_type=rule_type,
        params=params,
        enabled=enabled,
    )


def _ctx(**overrides) -> RuleContext:
    """默认：买 600000、100 股、限价 10、权益 10 万、无持仓。"""
    base = {
        "side": Side.BUY,
        "code": "600000",
        "price": Decimal("10.00"),
        "qty": 100,
        "market_price": Decimal("10.00"),
        "limit_up": Decimal("11.00"),
        "position_qty": 0,
        "position_cost": Decimal(0),
        "position_value": Decimal(0),
        "equity": Decimal(100000),
        "orders_today": 0,
    }
    base.update(overrides)
    return RuleContext(**base)


# ---------------------------------------------------------------- 参数校验


@pytest.mark.parametrize(
    ("rule_type", "params"),
    [
        (RuleType.MAX_POSITION_PCT, {"max_position": 20}),  # 传错键不能静默忽略
        (RuleType.MAX_POSITION_PCT, {"max_pct": 0}),
        (RuleType.MAX_POSITION_PCT, {"max_pct": 100.01}),
        (RuleType.MAX_POSITION_PCT, {"max_pct": "20"}),
        (RuleType.FORBID_BOARD_BUY, {"boards": []}),
        (RuleType.STOP_LOSS, {"pct": -1}),
        (RuleType.MAX_ORDERS_PER_DAY, {"max_orders": 0}),
        (RuleType.MAX_ORDERS_PER_DAY, {"max_orders": 1.5}),
        (RuleType.NO_BUY_AFTER_LIMIT_UP, {"x": 1}),
    ],
)
def test_invalid_params_rejected(rule_type: RuleType, params: dict) -> None:
    with pytest.raises(InvalidArgument) as excinfo:
        parse_rule_params(rule_type, params)
    assert excinfo.value.code == "rule.invalid_params"


def test_unknown_rule_type_rejected() -> None:
    with pytest.raises(InvalidArgument) as excinfo:
        parse_rule_params("buy_on_friday", {})
    assert excinfo.value.code == "rule.unknown_type"


def test_board_params_accept_chinese_labels_in_canonical_order() -> None:
    assert parse_rule_params(
        RuleType.FORBID_BOARD_BUY, {"boards": ["创业板", "main"]}
    ) == {"boards": ["main", "gem"]}


def test_params_canonicalized_to_json_scalars() -> None:
    assert parse_rule_params(RuleType.MAX_POSITION_PCT, {"max_pct": 20}) == {"max_pct": 20.0}
    assert parse_rule_params(RuleType.MAX_ORDERS_PER_DAY, {"max_orders": 3}) == {"max_orders": 3}


# ---------------------------------------------------------------- 五类规则边界


def test_max_position_pct_boundary() -> None:
    rule = _rule(RuleType.MAX_POSITION_PCT, {"max_pct": 20})
    # 1000 / 100000 = 1% → 过
    assert evaluate_rule(rule, _ctx()) is None
    # 20000 / 100000 = 20% → 刚好等于上限，过
    assert evaluate_rule(rule, _ctx(qty=2000)) is None
    # 20010 / 100000 > 20% → 拒
    violation = evaluate_rule(rule, _ctx(qty=2001))
    assert violation is not None
    assert violation.code == "rule.max_position_pct"


def test_max_position_pct_counts_existing_position() -> None:
    rule = _rule(RuleType.MAX_POSITION_PCT, {"max_pct": 30})
    # 持仓 25000 + 新买 1000 = 26000；权益 100000 → 26% 过
    assert (
        evaluate_rule(rule, _ctx(position_qty=2500, position_value=Decimal(25000))) is None
    )
    # 持仓 35000 + 1000 = 36000 → 36% 拒
    violation = evaluate_rule(
        rule, _ctx(position_qty=3500, position_value=Decimal(35000))
    )
    assert violation is not None
    assert violation.detail["new_pct"] == 36.0


def test_no_buy_after_limit_up_boundary() -> None:
    rule = _rule(RuleType.NO_BUY_AFTER_LIMIT_UP, {})
    assert evaluate_rule(rule, _ctx(market_price=Decimal("10.99"))) is None
    assert (
        evaluate_rule(rule, _ctx(market_price=Decimal("11.00"))) is not None
    )
    # 拿不到涨停价不判（不能假装它没涨停，也不能误拦）
    assert evaluate_rule(rule, _ctx(market_price=Decimal("11.00"), limit_up=None)) is None


def test_forbid_board_buy_boundary() -> None:
    rule = _rule(RuleType.FORBID_BOARD_BUY, {"boards": ["gem", "star"]})
    assert evaluate_rule(rule, _ctx()) is None  # 600000 主板，放行
    for code in ("300001", "301001", "688001", "689009"):
        violation = evaluate_rule(rule, _ctx(code=code))
        assert violation is not None, code
        assert violation.code == "rule.forbid_board_buy"


def test_stop_loss_boundary() -> None:
    rule = _rule(RuleType.STOP_LOSS, {"pct": 8})
    held = {
        "position_qty": 1000,
        "position_cost": Decimal("10.00"),
        "position_value": Decimal(10000),
    }
    # 止损线 = 10 * 0.92 = 9.20；9.21 在线上 → 可加仓
    assert evaluate_rule(rule, _ctx(market_price=Decimal("9.21"), **held)) is None
    # 9.20 正好触线 → 拒加仓
    assert evaluate_rule(rule, _ctx(market_price=Decimal("9.20"), **held)) is not None
    assert evaluate_rule(rule, _ctx(market_price=Decimal("8.00"), **held)) is not None
    # 没有持仓（或成本异常）不适用
    assert evaluate_rule(rule, _ctx(market_price=Decimal("1.00"))) is None


def test_max_orders_per_day_boundary() -> None:
    rule = _rule(RuleType.MAX_ORDERS_PER_DAY, {"max_orders": 5})
    assert evaluate_rule(rule, _ctx(orders_today=4)) is None
    violation = evaluate_rule(rule, _ctx(orders_today=5))
    assert violation is not None
    assert violation.code == "rule.max_orders_per_day"


def test_sell_and_disabled_rules_are_never_blocked() -> None:
    rule = _rule(RuleType.FORBID_BOARD_BUY, {"boards": ["gem"]})
    sell = _ctx(side=Side.SELL, code="300001")
    assert evaluate_rules([rule], sell) is None
    disabled = _rule(RuleType.FORBID_BOARD_BUY, {"boards": ["gem"]}, enabled=False)
    assert evaluate_rules([disabled], _ctx(code="300001")) is None


def test_evaluate_rules_reports_lowest_rule_id_first() -> None:
    rules = [
        _rule(RuleType.FORBID_BOARD_BUY, {"boards": ["gem"]}, rule_id=9),
        _rule(RuleType.MAX_ORDERS_PER_DAY, {"max_orders": 1}, rule_id=2),
    ]
    violation = evaluate_rules(rules, _ctx(code="300001", orders_today=1))
    assert violation is not None
    assert violation.detail["rule_id"] == 2


# ---------------------------------------------------------------- CRUD 与归属


@pytest.mark.asyncio
async def test_add_list_remove_roundtrip() -> None:
    repo = FakeRepo()
    rule = await rules_uc.add_rule(
        repo, agent_id=AGENT_ID, rule_type="max_position_pct", params={"max_pct": 20}, note="别押太重"
    )
    assert rule.id == 1
    assert rule.params == {"max_pct": 20.0}
    assert rule.source == "agent"
    assert len(await rules_uc.list_rules(repo, agent_id=AGENT_ID)) == 1
    # 别的 agent 看不到
    assert await rules_uc.list_rules(repo, agent_id=OTHER_AGENT_ID) == []

    removed = await rules_uc.remove_rule(repo, agent_id=AGENT_ID, rule_id=rule.id)
    assert removed.id == rule.id
    assert await rules_uc.list_rules(repo, agent_id=AGENT_ID) == []


@pytest.mark.asyncio
async def test_duplicate_rule_type_per_agent_conflicts() -> None:
    repo = FakeRepo()
    await rules_uc.add_rule(repo, agent_id=AGENT_ID, rule_type="stop_loss", params={"pct": 8})
    with pytest.raises(Conflict) as excinfo:
        await rules_uc.add_rule(repo, agent_id=AGENT_ID, rule_type="stop_loss", params={"pct": 5})
    assert excinfo.value.code == "rule.duplicate"
    # 另一个 agent 可以有同类型规则
    assert (
        await rules_uc.add_rule(repo, agent_id=OTHER_AGENT_ID, rule_type="stop_loss", params={"pct": 5})
    ).params == {"pct": 5.0}


@pytest.mark.asyncio
async def test_remove_other_agents_rule_is_not_found() -> None:
    repo = FakeRepo()
    rule = await rules_uc.add_rule(
        repo, agent_id=OTHER_AGENT_ID, rule_type="max_orders_per_day", params={"max_orders": 3}
    )
    with pytest.raises(NotFound):
        await rules_uc.remove_rule(repo, agent_id=AGENT_ID, rule_id=rule.id)


@pytest.mark.asyncio
async def test_rule_limit_per_agent() -> None:
    repo = FakeRepo()
    # 塞 20 条（类型与待加的不同，避免先撞 duplicate 分支）
    for index in range(20):
        repo.rules[index + 1] = _rule(
            RuleType.FORBID_BOARD_BUY, {"boards": ["gem"]}, rule_id=index + 1
        )
    with pytest.raises(InvalidArgument) as excinfo:
        await rules_uc.add_rule(
            repo, agent_id=AGENT_ID, rule_type="stop_loss", params={"pct": 8}
        )
    assert excinfo.value.code == "rule.limit"


# ---------------------------------------------------------------- 下单入口拦截


def _buy(agent_id=AGENT_ID, qty: int = 100, code: str = "600000") -> PlaceOrderCommand:
    return PlaceOrderCommand(
        code=code,
        side="buy",
        price=Decimal("10.00"),
        qty=qty,
        agent_id=agent_id,
        reason="rule test",
    )


def _setup_agent() -> tuple[FakeRepo, FakeMarket]:
    repo, market = _setup()
    _bind(repo, AGENT_ID)
    return repo, market


@pytest.mark.asyncio
async def test_place_order_blocked_by_position_cap() -> None:
    repo, market = _setup_agent()
    await rules_uc.add_rule(
        repo, agent_id=AGENT_ID, rule_type="max_position_pct", params={"max_pct": 20}
    )
    # 无持仓时买 100 股只占 1%，先放行一单证明规则不是一刀切
    assert (await place_order(repo, market, _settings(), _buy(), now=NOW)).fact["status"] == "submitted"

    # 再买 3000 股：本单 30000 / 权益 ≈ 30% → 拒
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy(qty=3000), now=NOW)
    assert excinfo.value.code == "rule.max_position_pct"
    assert excinfo.value.detail["rule_type"] == "max_position_pct"
    assert len(repo.orders) == 1  # 拒单不入队


@pytest.mark.asyncio
async def test_place_order_blocked_by_limit_up_rule() -> None:
    repo, market = _setup_agent()
    market._quote = replace(market._quote, price=Decimal("11.00"))
    await rules_uc.add_rule(repo, agent_id=AGENT_ID, rule_type="no_buy_after_limit_up", params={})
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy(), now=NOW)
    assert excinfo.value.code == "rule.no_buy_after_limit_up"
    assert repo.orders == {}


@pytest.mark.asyncio
async def test_place_order_blocked_by_board_rule_but_sell_passes() -> None:
    repo, market = _setup_agent()
    repo.securities["300001"] = Security("300001", "特锐德", "SZ", "gem", False, "listed")
    # 平台账户边界（默认只允许主板）先放行创业板，才能证明拦截来自 agent 自己的规则
    repo.accounts[next(iter(repo.accounts))].rules = AccountRules(
        allowed_boards=("main", "gem")
    )
    await rules_uc.add_rule(
        repo, agent_id=AGENT_ID, rule_type="forbid_board_buy", params={"boards": ["gem"]}
    )
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy(code="300001"), now=NOW)
    assert excinfo.value.code == "rule.forbid_board_buy"

    # 卖出同一个票永远放行（规则只拦买）
    repo.positions[(repo.accounts[next(iter(repo.accounts))].id, "300001")] = Position(
        account_id=repo.accounts[next(iter(repo.accounts))].id,
        code="300001",
        qty_total=100,
        qty_available=100,
        cost_price=Decimal("10.00"),
        last_price=Decimal("10.00"),
    )
    sell = PlaceOrderCommand(
        code="300001", side="sell", price=Decimal("10.00"), qty=100, agent_id=AGENT_ID
    )
    assert (await place_order(repo, market, _settings(), sell, now=NOW)).fact["status"] == "submitted"


@pytest.mark.asyncio
async def test_place_order_blocked_by_daily_order_cap_counts_across_orders() -> None:
    repo, market = _setup_agent()
    await rules_uc.add_rule(
        repo, agent_id=AGENT_ID, rule_type="max_orders_per_day", params={"max_orders": 1}
    )
    assert (await place_order(repo, market, _settings(), _buy(qty=100), now=NOW)).fact["status"] == "submitted"
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy(qty=200), now=NOW)
    assert excinfo.value.code == "rule.max_orders_per_day"
    assert excinfo.value.detail["orders_today"] == 1


@pytest.mark.asyncio
async def test_other_agents_rules_do_not_apply() -> None:
    repo, market = _setup_agent()
    await rules_uc.add_rule(
        repo, agent_id=OTHER_AGENT_ID, rule_type="max_orders_per_day", params={"max_orders": 1}
    )
    # AGENT_ID 自己没有规则：连下两单都放行
    await place_order(repo, market, _settings(), _buy(qty=100), now=NOW)
    result = await place_order(repo, market, _settings(), _buy(qty=200), now=NOW)
    assert result.fact["status"] == "submitted"


@pytest.mark.asyncio
async def test_disabled_rule_does_not_block() -> None:
    repo, market = _setup_agent()
    repo.rules[1] = TradeRule(
        id=1,
        agent_id=AGENT_ID,
        rule_type=RuleType.MAX_ORDERS_PER_DAY,
        params={"max_orders": 1},
        enabled=False,
    )
    result = await place_order(repo, market, _settings(), _buy(), now=NOW)
    assert result.fact["status"] == "submitted"
