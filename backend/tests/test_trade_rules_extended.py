"""agent 自设规则扩展（item 582）：金额下限、买入时间窗、卖出金额约束。

钉住四件事：

1. 三类新规则的参数校验严格（金额到分、HH:MM 北京时间、start<end、未知键拒收）；
2. 方向隔离是硬的：`min_sell_amount` 是唯一作用于 SELL 的规则，其余 8 类只拦 BUY；
3. 金额阈值按限价×数量到分比较，等于放行、差一分钱拒；窗口按分钟闭区间；
4. 下单/改单入口统一经过闸门，拒单不入队，原有六类规则不回归。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.shared.kernel.errors import Conflict, Forbidden, InvalidArgument
from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Side
from app.trading.application import rules as rules_uc
from app.trading.application.orders import PlaceOrderCommand, place_order, replace_order
from app.trading.domain.models import OrderStatus, Position
from app.trading.domain.trade_rule import (
    RuleContext,
    RuleType,
    TradeRule,
    evaluate_rule,
    evaluate_rules,
    parse_rule_params,
    rule_catalog,
    rule_side,
)
from tests.identity_fixtures import agent_uuid
from tests.test_trading_order_flow import _bind, _settings, _setup

NOW = datetime(2026, 11, 19, 10, 0, tzinfo=CN_TZ)
AGENT_ID = agent_uuid(2)
OTHER_AGENT_ID = agent_uuid(3)
ACCOUNT_ID = agent_uuid(11)


def _rule(
    rule_type: RuleType,
    params: dict,
    *,
    rule_id: int = 1,
    enabled: bool = True,
) -> TradeRule:
    return TradeRule(
        id=rule_id,
        agent_id=AGENT_ID,
        rule_type=rule_type,
        params=parse_rule_params(rule_type, params),
        enabled=enabled,
    )


def _ctx(**overrides) -> RuleContext:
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
        "account_id": ACCOUNT_ID,
        "now": NOW,
    }
    base.update(overrides)
    return RuleContext(**base)


def _buy(
    qty: int = 100, code: str = "600000", price: Decimal = Decimal("10.00")
) -> PlaceOrderCommand:
    return PlaceOrderCommand(
        code=code,
        side="buy",
        price=price,
        qty=qty,
        agent_id=AGENT_ID,
        reason="extended rule test",
    )


def _sell(
    qty: int = 100, code: str = "600000", price: Decimal = Decimal("10.00")
) -> PlaceOrderCommand:
    return PlaceOrderCommand(
        code=code,
        side="sell",
        price=price,
        qty=qty,
        agent_id=AGENT_ID,
        reason="extended rule test",
    )


def _setup_agent() -> tuple:
    repo, market = _setup()
    _bind(repo, AGENT_ID)
    return repo, market


def _hold(repo, qty: int = 200) -> None:
    account_id = next(iter(repo.accounts))
    repo.positions[(account_id, "600000")] = Position(
        account_id=account_id,
        code="600000",
        qty_total=qty,
        qty_available=qty,
        cost_price=Decimal("10.00"),
        last_price=Decimal("10.00"),
    )


def _order_id(result) -> int:
    return result.fact["order_id"] if "order_id" in result.fact else result.fact["id"]


# ---------------------------------------------------------------- 参数校验


def test_money_threshold_accepts_cents_and_canonicalizes() -> None:
    assert parse_rule_params(RuleType.MIN_ORDER_AMOUNT, {"min_amount": 2000}) == {
        "min_amount": 2000.0
    }
    assert parse_rule_params(RuleType.MIN_ORDER_AMOUNT, {"min_amount": 0.01}) == {
        "min_amount": 0.01
    }
    assert parse_rule_params(RuleType.MIN_ORDER_AMOUNT, {"min_amount": Decimal("1234.56")}) == {
        "min_amount": 1234.56
    }
    assert parse_rule_params(RuleType.MIN_ORDER_AMOUNT, {"min_amount": 100000000}) == {
        "min_amount": 100000000.0
    }
    assert parse_rule_params(RuleType.MIN_SELL_AMOUNT, {"min_amount": 1000.5}) == {
        "min_amount": 1000.5
    }


@pytest.mark.parametrize("rule_type", [RuleType.MIN_ORDER_AMOUNT, RuleType.MIN_SELL_AMOUNT])
@pytest.mark.parametrize(
    "params",
    [
        {},
        {"min_amount": None},
        {"min_amount": 0},
        {"min_amount": -1},
        {"min_amount": 100000000.01},
        {"min_amount": 1.001},  # 比分更细
        {"min_amount": "1000"},
        {"min_amount": True},
        {"min_amount": float("nan")},
        {"min_amount": float("inf")},
        {"amount": 1000},  # 传错键不能静默忽略
        {"min_amount": 1000, "x": 1},
    ],
)
def test_money_threshold_invalid_params_rejected(rule_type: RuleType, params: dict) -> None:
    with pytest.raises(InvalidArgument) as excinfo:
        parse_rule_params(rule_type, params)
    assert excinfo.value.code == "rule.invalid_params"


def test_buy_time_window_params_bounds_and_canonicalization() -> None:
    assert parse_rule_params(RuleType.BUY_TIME_WINDOW, {"start": "09:30", "end": "11:30"}) == {
        "start": "09:30",
        "end": "11:30",
    }
    assert parse_rule_params(RuleType.BUY_TIME_WINDOW, {"start": " 00:00 ", "end": "23:59"}) == {
        "start": "00:00",
        "end": "23:59",
    }
    for bad in (
        {},
        {"start": "09:30"},
        {"end": "11:30"},
        {"start": "09:30", "end": "11:30", "tz": "Asia/Shanghai"},
        {"start": "09:30", "end": "11:30", "x": 1},
        {"start": "9:30", "end": "11:30"},
        {"start": "09:3", "end": "11:30"},
        {"start": "09:30:00", "end": "11:30"},
        {"start": "24:00", "end": "24:30"},
        {"start": "09:60", "end": "11:30"},
        {"start": "０９:３０", "end": "11:30"},
        {"start": "09:3０", "end": "11:30"},
        {"start": 930, "end": 1130},
        {"start": "09:30", "end": "09:30"},
        {"start": "11:30", "end": "09:30"},  # 不支持跨午夜
        {"start": "15:00", "end": "09:30"},
    ):
        with pytest.raises(InvalidArgument) as excinfo:
            parse_rule_params(RuleType.BUY_TIME_WINDOW, bad)
        assert excinfo.value.code == "rule.invalid_params"


def test_catalog_exposes_all_nine_rules_with_direction_and_semantics() -> None:
    catalog = {item["rule_type"]: item for item in rule_catalog()}
    assert set(catalog) == {kind.value for kind in RuleType}
    assert len(catalog) == 9
    for rule_type in RuleType:
        item = catalog[rule_type.value]
        assert item["label"]
        if rule_type is not RuleType.NO_BUY_AFTER_LIMIT_UP:
            assert item["params"]
        assert item["example"] is not None
        assert item["semantics"]
        assert rule_side(rule_type) in (Side.BUY, Side.SELL)
    assert rule_side(RuleType.MIN_SELL_AMOUNT) is Side.SELL
    assert all(
        rule_side(kind) is Side.BUY for kind in RuleType if kind is not RuleType.MIN_SELL_AMOUNT
    )
    assert "含两端" in catalog["buy_time_window"]["semantics"]
    assert "只拦 BUY" in catalog["min_order_amount"]["semantics"]
    assert "唯一作用于 SELL" in catalog["min_sell_amount"]["semantics"]


# ---------------------------------------------------------------- 领域边界：金额下限


def test_min_order_amount_boundary_uses_limit_price_times_qty() -> None:
    rule = _rule(RuleType.MIN_ORDER_AMOUNT, {"min_amount": 1000})
    # 10.00 × 100 = 1000.00 刚好等于下限：放行
    assert evaluate_rule(rule, _ctx()) is None
    # 10.00 × 99 = 990.00 < 1000：拒买
    violation = evaluate_rule(rule, _ctx(qty=99))
    assert violation is not None
    assert violation.code == "rule.min_order_amount"
    assert violation.detail["order_amount"] == "990.00"
    assert violation.detail["min_amount"] == 1000.0
    assert violation.detail["side"] == "buy"
    assert violation.to_detail()["rule"] == "rule.min_order_amount"

    # 阈值多一分钱：1000.01 > 1000.00 → 拒
    just_above = _rule(RuleType.MIN_ORDER_AMOUNT, {"min_amount": 1000.01})
    assert evaluate_rule(just_above, _ctx()) is not None


def test_min_order_amount_ignores_market_price_and_limit_up_state() -> None:
    rule = _rule(RuleType.MIN_ORDER_AMOUNT, {"min_amount": 1000})
    # 现价跌到 5 元、拿不到涨停价：判定仍按申报限价 × 数量，1000 元不拒
    assert (
        evaluate_rule(
            rule, _ctx(market_price=Decimal("5.00"), limit_up=None, price=Decimal("10.00"))
        )
        is None
    )
    # 现价涨到 20 元但限价 5 元 × 100 股 = 500 元：低于下限，拒买
    violation = evaluate_rule(rule, _ctx(market_price=Decimal("20.00"), price=Decimal("5.00")))
    assert violation is not None
    assert violation.code == "rule.min_order_amount"
    # 盘口无卖单/不可成交不影响规则判定（只看申报价量）；停用规则不拦
    assert (
        evaluate_rule(_rule(RuleType.MIN_ORDER_AMOUNT, {"min_amount": 5000}, enabled=False), _ctx())
        is None
    )


def test_min_order_amount_does_not_block_sell() -> None:
    rule = _rule(RuleType.MIN_ORDER_AMOUNT, {"min_amount": 5000})
    assert evaluate_rule(rule, _ctx(side=Side.SELL)) is None


# ---------------------------------------------------------------- 领域边界：买入时间窗


def _window_rule(start: str = "09:30", end: str = "11:30") -> TradeRule:
    return _rule(RuleType.BUY_TIME_WINDOW, {"start": start, "end": end})


@pytest.mark.parametrize(
    ("hour", "minute", "second", "blocked"),
    [
        (9, 29, 59, True),  # 窗口前一分钟
        (9, 30, 0, False),  # start 端包含
        (10, 0, 0, False),
        (11, 30, 0, False),
        (11, 30, 59, False),  # 秒截断：11:30:59 仍算 11:30
        (11, 31, 0, True),  # 窗口后一分钟
        (12, 0, 0, True),  # 午休
        (14, 59, 0, True),  # 收盘竞价
        (15, 0, 0, True),  # 收盘后
        (8, 0, 0, True),  # 盘前
        (0, 0, 0, True),  # 跨日边界前
        (23, 59, 59, True),
    ],
)
def test_buy_time_window_minute_closed_interval(
    hour: int, minute: int, second: int, blocked: bool
) -> None:
    now = datetime(2026, 11, 19, hour, minute, second, tzinfo=CN_TZ)
    violation = evaluate_rule(_window_rule(), _ctx(now=now))
    if blocked:
        assert violation is not None
        assert violation.code == "rule.buy_time_window"
        assert violation.detail["inclusive"] is True
        assert violation.detail["start"] == "09:30"
        assert violation.detail["end"] == "11:30"
    else:
        assert violation is None


def test_buy_time_window_uses_beijing_time_not_machine_or_utc_clock() -> None:
    rule = _window_rule()
    # UTC 02:00 == 北京 10:00 → 窗口内
    assert evaluate_rule(rule, _ctx(now=datetime(2026, 11, 19, 2, 0, tzinfo=UTC))) is None
    # UTC 06:00 == 北京 14:00 → 窗口外
    violation = evaluate_rule(rule, _ctx(now=datetime(2026, 11, 19, 6, 0, tzinfo=UTC)))
    assert violation is not None
    assert violation.code == "rule.buy_time_window"
    assert violation.detail["current_hhmm"] == "14:00"
    # 无 tz 的 datetime 按北京时间解释（与全项目 to_cn 口径一致）
    assert evaluate_rule(rule, _ctx(now=datetime(2026, 11, 19, 10, 0))) is None
    assert evaluate_rule(rule, _ctx(now=datetime(2026, 11, 19, 14, 0))) is not None


def test_buy_time_window_does_not_cross_midnight_and_handles_day_rollover() -> None:
    late = _window_rule("23:00", "23:59")
    assert evaluate_rule(late, _ctx(now=datetime(2026, 11, 19, 23, 30, tzinfo=CN_TZ))) is None
    assert evaluate_rule(late, _ctx(now=datetime(2026, 11, 20, 0, 1, tzinfo=CN_TZ))) is not None
    # 规则只按日内墙钟判，不自己查交易日历（下一交易日 10:00 仍在窗口内，非交易日由平台时段闸门拒）
    early = _window_rule("00:00", "09:30")
    assert evaluate_rule(early, _ctx(now=datetime(2026, 11, 20, 0, 5, tzinfo=CN_TZ))) is None


def test_buy_time_window_without_clock_fails_closed() -> None:
    violation = evaluate_rule(_window_rule(), _ctx(now=None))
    assert violation is not None
    assert violation.code == "rule.buy_time_window"
    assert violation.detail["reason"] == "rule.check_time_unavailable"


def test_buy_time_window_does_not_block_sell() -> None:
    rule = _window_rule()
    assert (
        evaluate_rule(rule, _ctx(side=Side.SELL, now=datetime(2026, 11, 19, 14, 0, tzinfo=CN_TZ)))
        is None
    )


# ---------------------------------------------------------------- 领域边界：卖出金额下限


def test_min_sell_amount_boundary_and_direction() -> None:
    rule = _rule(RuleType.MIN_SELL_AMOUNT, {"min_amount": 1000})
    # 10.00 × 100 = 1000.00 刚好等于下限：放行
    assert evaluate_rule(rule, _ctx(side=Side.SELL)) is None
    # 10.00 × 99 = 990.00 < 1000：拒卖
    violation = evaluate_rule(rule, _ctx(side=Side.SELL, qty=99))
    assert violation is not None
    assert violation.code == "rule.min_sell_amount"
    assert violation.detail["order_amount"] == "990.00"
    assert violation.detail["min_amount"] == 1000.0
    assert violation.detail["side"] == "sell"
    assert violation.to_detail()["rule"] == "rule.min_sell_amount"
    # 阈值多一分钱：拒
    assert (
        evaluate_rule(
            _rule(RuleType.MIN_SELL_AMOUNT, {"min_amount": 1000.01}),
            _ctx(side=Side.SELL),
        )
        is not None
    )
    # 只拦 SELL：同样小额 BUY 绝不受这条规则限制
    assert evaluate_rule(rule, _ctx(side=Side.BUY, qty=1)) is None
    # 停用不拦
    disabled = _rule(RuleType.MIN_SELL_AMOUNT, {"min_amount": 999999}, enabled=False)
    assert evaluate_rule(disabled, _ctx(side=Side.SELL)) is None


def test_existing_six_buy_rules_and_min_order_window_never_block_sell() -> None:
    cases = [
        (_rule(RuleType.MAX_POSITION_PCT, {"max_pct": 1}), {"qty": 100000}),
        (_rule(RuleType.NO_BUY_AFTER_LIMIT_UP, {}), {"market_price": Decimal("11.00")}),
        (_rule(RuleType.FORBID_BOARD_BUY, {"boards": ["gem"]}), {"code": "300001"}),
        (
            _rule(RuleType.STOP_LOSS, {"pct": 8}),
            {
                "market_price": Decimal("9.00"),
                "position_qty": 1000,
                "position_cost": Decimal("10.00"),
                "position_value": Decimal(10000),
            },
        ),
        (_rule(RuleType.MAX_ORDERS_PER_DAY, {"max_orders": 1}), {"orders_today": 5}),
        (
            _rule(
                RuleType.REQUIRE_LIMIT_UP_WITHIN,
                {"days": 60, "min_times": 1, "account_ids": [str(ACCOUNT_ID)]},
            ),
            {"limit_up_within": {"status": "complete_no_hit"}},
        ),
        (_rule(RuleType.MIN_ORDER_AMOUNT, {"min_amount": 5000}), {}),
        (
            _window_rule(),
            {"now": datetime(2026, 11, 19, 14, 0, tzinfo=CN_TZ)},
        ),
    ]
    for rule, overrides in cases:
        buy_ctx = _ctx(**overrides)
        assert evaluate_rule(rule, buy_ctx) is not None, rule.rule_type
        sell_ctx = _ctx(side=Side.SELL, **overrides)
        assert evaluate_rules([rule], sell_ctx) is None, rule.rule_type


# ---------------------------------------------------------------- 下单 / 改单入口


@pytest.mark.asyncio
async def test_place_order_min_order_amount_blocks_buy_but_not_sell() -> None:
    repo, market = _setup_agent()
    await rules_uc.add_rule(
        repo, agent_id=AGENT_ID, rule_type="min_order_amount", params={"min_amount": 1000}
    )
    first = await place_order(repo, market, _settings(), _buy(qty=100), now=NOW)
    assert first.fact["status"] == "submitted"

    # 主板最小申报单位 100 股：用 9.90 元 × 100 股 = 990 元落在下限下方
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy(price=Decimal("9.90")), now=NOW)
    assert excinfo.value.code == "rule.min_order_amount"
    assert excinfo.value.detail["rule_type"] == "min_order_amount"
    assert len(repo.orders) == 1  # 拒单不入队

    # 卖出同一金额不归这条规则管，照常放行
    _hold(repo, 200)
    sell = await place_order(repo, market, _settings(), _sell(price=Decimal("9.90")), now=NOW)
    assert sell.fact["status"] == "submitted"


@pytest.mark.asyncio
async def test_place_order_buy_time_window_blocks_outside_but_not_sell() -> None:
    repo, market = _setup_agent()
    await rules_uc.add_rule(
        repo,
        agent_id=AGENT_ID,
        rule_type="buy_time_window",
        params={"start": "09:30", "end": "11:30"},
    )
    assert (await place_order(repo, market, _settings(), _buy(qty=100), now=NOW)).fact[
        "status"
    ] == "submitted"

    afternoon = datetime(2026, 11, 19, 14, 0, tzinfo=CN_TZ)
    # 行情时钟跟着下单时刻走（否则先被 60s 新鲜度闸拒成 quote.stale）
    market._quote = replace(market._quote, as_of=afternoon)
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy(qty=100), now=afternoon)
    assert excinfo.value.code == "rule.buy_time_window"
    assert len(repo.orders) == 1

    # 午休平台允许申报（order_window.can_place=True），但买入时间窗外仍拒
    noon = datetime(2026, 11, 19, 12, 0, tzinfo=CN_TZ)
    market._quote = replace(market._quote, as_of=noon)
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _buy(qty=100), now=noon)
    assert excinfo.value.code == "rule.buy_time_window"

    # 盘前平台时段闸门先拒，不会走到规则（order.session_closed）
    with pytest.raises(Conflict) as excinfo:
        await place_order(
            repo,
            market,
            _settings(),
            _buy(qty=100),
            now=datetime(2026, 11, 19, 9, 0, tzinfo=CN_TZ),
        )
    assert excinfo.value.code == "order.session_closed"

    # 卖出在窗口外（14:00）不受影响
    _hold(repo, 200)
    market._quote = replace(market._quote, as_of=afternoon)
    sell = await place_order(repo, market, _settings(), _sell(qty=100), now=afternoon)
    assert sell.fact["status"] == "submitted"


@pytest.mark.asyncio
async def test_place_order_min_sell_amount_blocks_sell_only_and_cancel_not_affected() -> None:
    repo, market = _setup_agent()
    await rules_uc.add_rule(
        repo, agent_id=AGENT_ID, rule_type="min_sell_amount", params={"min_amount": 5000}
    )
    # 买入不受卖出下限规则影响：本单 1000 元（低于 5000）也放行
    assert (await place_order(repo, market, _settings(), _buy(qty=100), now=NOW)).fact[
        "status"
    ] == "submitted"

    _hold(repo, 800)
    with pytest.raises(Forbidden) as excinfo:
        await place_order(repo, market, _settings(), _sell(qty=400), now=NOW)
    assert excinfo.value.code == "rule.min_sell_amount"
    assert excinfo.value.detail["rule_type"] == "min_sell_amount"
    assert len(repo.orders) == 1  # 拒卖不入队

    sell = await place_order(repo, market, _settings(), _sell(qty=500), now=NOW)
    assert sell.fact["status"] == "submitted"
    assert len(repo.orders) == 2


@pytest.mark.asyncio
async def test_replace_sell_evaluates_new_remaining_amount_and_leaves_old_order_on_reject() -> None:
    repo, market = _setup_agent()
    _hold(repo, 500)
    await rules_uc.add_rule(
        repo, agent_id=AGENT_ID, rule_type="min_sell_amount", params={"min_amount": 1000}
    )
    first = await place_order(repo, market, _settings(), _sell(qty=200), now=NOW)
    order_id = _order_id(first)

    # 改小到 100 股 × 9.90 = 990 元 < 1000：拒改，旧单不动
    with pytest.raises(Forbidden) as excinfo:
        await replace_order(
            repo,
            market,
            _settings(),
            order_id,
            Decimal("9.90"),
            100,
            agent_id=AGENT_ID,
            now=NOW,
        )
    assert excinfo.value.code == "rule.min_sell_amount"
    assert repo.orders[order_id].qty == 200
    assert len(repo.orders) == 1

    # 改到 100 股 × 10.00 = 1000 元 ≥ 1000：放行（旧单撤、新单入队）
    result = await replace_order(
        repo, market, _settings(), order_id, Decimal("10.00"), 100, agent_id=AGENT_ID, now=NOW
    )
    assert result.fact["status"] == "submitted"
    assert repo.orders[order_id].qty == 200
    assert len(repo.orders) == 2
    assert any(order.qty == 100 for order in repo.orders.values())


@pytest.mark.asyncio
async def test_replace_buy_is_checked_by_min_order_amount() -> None:
    repo, market = _setup_agent()
    first = await place_order(repo, market, _settings(), _buy(qty=100), now=NOW)
    order_id = _order_id(first)
    await rules_uc.add_rule(
        repo, agent_id=AGENT_ID, rule_type="min_order_amount", params={"min_amount": 1000}
    )
    with pytest.raises(Forbidden) as excinfo:
        await replace_order(
            repo,
            market,
            _settings(),
            order_id,
            Decimal("9.90"),
            100,
            agent_id=AGENT_ID,
            now=NOW,
        )
    assert excinfo.value.code == "rule.min_order_amount"
    assert repo.orders[order_id].qty == 100


@pytest.mark.asyncio
async def test_replace_buy_down_to_filled_qty_closes_as_filled_without_new_exposure_rules() -> None:
    """A1 评审 F4：部分成交的买单改量到已成交量 = 只取消剩余敞口。

    `new_remaining = qty − filled_qty = 0` 没有「新买的部分」，不得被
    `min_order_amount`（0 元 < 下限）/ `buy_time_window` 这类**新增买入敞口**
    规则拦死——代码本来就按 FILLED 收口这条路径，拦它等于逼用户走撤单。
    """
    repo, market = _setup_agent()
    first = await place_order(repo, market, _settings(), _buy(qty=500), now=NOW)
    order_id = _order_id(first)
    order = repo.orders[order_id]
    order.filled_qty = 300
    order.filled_amount = Decimal("3000.00")
    order.status = OrderStatus.PARTIAL
    await rules_uc.add_rule(
        repo, agent_id=AGENT_ID, rule_type="min_order_amount", params={"min_amount": 2000}
    )

    result = await replace_order(
        repo,
        market,
        _settings(),
        order_id,
        Decimal("10.00"),
        300,
        agent_id=AGENT_ID,
        now=NOW,
    )

    new_order = repo.orders[result.fact["new_order_id"]]
    assert new_order.status is OrderStatus.FILLED, (
        "改量到已成交量应直接按 FILLED 收口"
    )
    assert new_order.qty == 300 and new_order.filled_qty == 300
    assert repo.orders[order_id].status is OrderStatus.CANCELLED  # 旧单照常被 replace 收掉
    # 剩余敞口冻结全部释放：改单前冻 200 股的量（500−300），改后应为 0。
    assert repo.orders[order_id].qty == 500


@pytest.mark.asyncio
async def test_replace_buy_with_remaining_below_min_amount_is_still_rejected() -> None:
    """F4 反例守卫：改单后仍有新增敞口且金额低于下限 → 闸门不能被整体关掉。"""
    repo, market = _setup_agent()
    first = await place_order(repo, market, _settings(), _buy(qty=500), now=NOW)
    order_id = _order_id(first)
    order = repo.orders[order_id]
    order.filled_qty = 300
    order.filled_amount = Decimal("3000.00")
    order.status = OrderStatus.PARTIAL
    await rules_uc.add_rule(
        repo, agent_id=AGENT_ID, rule_type="min_order_amount", params={"min_amount": 2000}
    )

    # 改到 400：剩余 100 股 × 10.00 = 1000 元 < 2000 → 仍拒，旧单不动。
    with pytest.raises(Forbidden) as excinfo:
        await replace_order(
            repo,
            market,
            _settings(),
            order_id,
            Decimal("10.00"),
            400,
            agent_id=AGENT_ID,
            now=NOW,
        )
    assert excinfo.value.code == "rule.min_order_amount"
    assert repo.orders[order_id].status is OrderStatus.PARTIAL
    assert repo.orders[order_id].qty == 500


@pytest.mark.asyncio
async def test_rules_are_per_agent_and_add_validation_uses_existing_codes() -> None:
    repo, _ = _setup_agent()
    await rules_uc.add_rule(
        repo, agent_id=OTHER_AGENT_ID, rule_type="min_sell_amount", params={"min_amount": 999999}
    )
    with pytest.raises(InvalidArgument) as excinfo:
        await rules_uc.add_rule(
            repo,
            agent_id=AGENT_ID,
            rule_type="buy_time_window",
            params={"start": "11:30", "end": "09:30"},
        )
    assert excinfo.value.code == "rule.invalid_params"
    # 同类型每 agent 唯一：AGENT_ID 加不了第二条 min_sell_amount，别人不影响
    await rules_uc.add_rule(
        repo, agent_id=AGENT_ID, rule_type="min_sell_amount", params={"min_amount": 1000}
    )
    with pytest.raises(Conflict) as excinfo:
        await rules_uc.add_rule(
            repo, agent_id=AGENT_ID, rule_type="min_sell_amount", params={"min_amount": 500}
        )
    assert excinfo.value.code == "rule.duplicate"
