"""保护单绑定与 OCO 联动（执行链 S1，`docs/design/execution-chain.md` §5.2/§5.6/§5.7）。

不碰数据库：用一个内存仓储验证状态流转——绑定校验、成交激活（含 pct 解析）、
按剩余持仓重算（部分成交 / 人工卖出 / 全平取消）、子单失败重试上限、
父单撤单只清 pending_fill。事务边界由集成用例覆盖。
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest

from app.shared.kernel.errors import InvalidArgument, NotFound
from app.shared.kernel.trading_rules import Side
from app.trading.application.protection import (
    MAX_PROTECTION_RETRY,
    bind_protection,
    cancel,
    on_buy_fill,
    on_child_fill,
    on_child_rejected,
    on_child_terminal,
    on_parent_terminal,
    reconcile_position,
    validate_protect,
)
from app.trading.domain.models import Order, OrderStatus, Position
from app.trading.domain.trigger import OcoRole, OrderTrigger, TriggerKind, TriggerStatus

CN = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 11, 19, 10, 0, tzinfo=CN)
ACCOUNT = UUID("11111111-1111-1111-1111-111111111111")


class FakeTriggerRepo:
    """只实现 protection 用到的那几个端口；其余方法不存在即报错（防越界）。"""

    def __init__(self) -> None:
        self.triggers: dict[int, OrderTrigger] = {}
        self.positions: dict[tuple[UUID, str], Position] = {}
        self._seq = 0

    async def add_trigger(self, trigger: OrderTrigger) -> OrderTrigger:
        self._seq += 1
        stored = OrderTrigger(**{**_fields(trigger), "id": self._seq})
        self.triggers[self._seq] = stored
        return stored

    async def save_trigger(self, trigger: OrderTrigger) -> None:
        assert trigger.id is not None
        self.triggers[trigger.id] = trigger

    async def list_triggers_by_parent_order(
        self, parent_order_id: int
    ) -> list[OrderTrigger]:
        return [t for t in self.triggers.values() if t.parent_order_id == parent_order_id]

    async def list_triggers_by_account(
        self, account_id: UUID, *, statuses=None, limit: int = 100
    ) -> list[OrderTrigger]:
        rows = [t for t in self.triggers.values() if t.account_id == account_id]
        if statuses:
            rows = [t for t in rows if t.status in statuses]
        return rows

    async def list_triggers_by_oco_group(self, oco_group) -> list[OrderTrigger]:
        return [t for t in self.triggers.values() if t.oco_group == oco_group]

    async def get_trigger_by_child_order(self, child_order_id: int) -> OrderTrigger | None:
        for trigger in self.triggers.values():
            if trigger.child_order_id == child_order_id:
                return trigger
        return None

    async def get_position(self, account_id: UUID, code: str) -> Position | None:
        return self.positions.get((account_id, code))


def _fields(trigger: OrderTrigger) -> dict:
    return {
        field: getattr(trigger, field)
        for field in OrderTrigger.__dataclass_fields__
        if field != "id"
    }


def _order(
    *,
    side: Side = Side.BUY,
    qty: int = 1000,
    price: str = "10.00",
    status: OrderStatus = OrderStatus.SUBMITTED,
    filled_qty: int = 0,
    order_id: int = 1,
    code: str = "600000",
) -> Order:
    return Order(
        id=order_id,
        account_id=ACCOUNT,
        code=code,
        side=side,
        price=Decimal(price),
        qty=qty,
        filled_qty=filled_qty,
        status=status,
        submitted_at=NOW,
    )


def _position(qty_total: int = 1000, *, available: int | None = None) -> Position:
    return Position(
        account_id=ACCOUNT,
        code="600000",
        qty_total=qty_total,
        qty_available=qty_total if available is None else available,
        frozen_qty=0,
        cost_price=Decimal("10.00"),
    )


async def _bound(
    repo: FakeTriggerRepo,
    protect: dict,
    *,
    price: str = "10.00",
    qty: int = 1000,
    order: Order | None = None,
) -> list[OrderTrigger]:
    order = order or _order(qty=qty, price=price)
    triggers = bind_protection(
        order, protect, current_price=Decimal(price), now=NOW
    )
    return [await repo.add_trigger(t) for t in triggers]


# --------------------------------------------------------------------- 绑定


async def test_bind_oco_creates_two_pending_legs_sharing_group():
    repo = FakeTriggerRepo()
    legs = await _bound(repo, {"stop_loss_price": "9.50", "take_profit_price": "11.00"})
    assert len(legs) == 2
    assert {leg.kind for leg in legs} == {TriggerKind.OCO_STOP, TriggerKind.OCO_PROFIT}
    assert {leg.status for leg in legs} == {TriggerStatus.PENDING_FILL}
    assert legs[0].oco_group is not None
    assert legs[0].oco_group == legs[1].oco_group
    assert {leg.oco_role for leg in legs} == {OcoRole.STOP, OcoRole.PROFIT}
    assert legs[0].action_spec == {"type": "far_limit"}
    assert legs[1].action_spec["type"] == "opposite_best"


async def test_bind_single_leg_is_not_oco():
    repo = FakeTriggerRepo()
    legs = await _bound(repo, {"stop_loss_pct": "-5"})
    assert len(legs) == 1
    assert legs[0].kind is TriggerKind.STOP_LOSS
    assert legs[0].oco_group is None
    assert legs[0].trigger_spec["pct"] == "-5"


@pytest.mark.parametrize(
    ("protect", "code"),
    [
        ({}, "trigger.protect_empty"),
        ({"stop_loss_price": "9.5", "stop_loss_pct": "-5"}, "trigger.price_invalid"),
        ({"stop_loss_price": "10.50"}, "trigger.price_invalid"),
        ({"take_profit_price": "9.90"}, "trigger.price_invalid"),
        ({"stop_loss_pct": "5"}, "trigger.price_invalid"),
        ({"take_profit_pct": "-5"}, "trigger.price_invalid"),
        ({"stop_loss_price": "9.5", "qty": 1001}, "trigger.invalid_qty"),
        ({"stop_loss_price": "9.5", "stop_action": {"type": "wat"}}, "trigger.invalid_action"),
        ({"stop_loss_price": "9.5", "stop_action": {"type": "limit"}}, "trigger.price_invalid"),
    ],
)
def test_bind_rejects_invalid_protect(protect, code):
    with pytest.raises(InvalidArgument) as exc:
        bind_protection(_order(), protect, current_price=Decimal("10.00"), now=NOW)
    assert exc.value.code == code


def test_bind_rejects_sell_side():
    with pytest.raises(InvalidArgument) as exc:
        bind_protection(
            _order(side=Side.SELL),
            {"stop_loss_price": "9.5"},
            current_price=Decimal("10.00"),
            now=NOW,
        )
    assert exc.value.code == "trigger.protect_requires_buy"


# ------------------------------------------- 价格量级与精度（roadmap #20⑤）

#: 量化后不是 0.01 整数倍，或量级根本表示不了的价格：一律 `trigger.price_invalid`。
NON_CENT_PRICES = [
    ("take_profit_price", "1e100"),  # 28 位精度下 quantize 直接 InvalidOperation
    ("stop_loss_price", "1e-100"),  # 会静默量化成 0.00，止损永不命中
    ("stop_loss_price", "0.001"),
    ("take_profit_price", "10.004"),
    # 下面两条量化后本来能过相对校验（9.99 < 10 / 10.01 > 10），
    # 只有精度校验会拒；用来钉住「非分价不再静默舍入」本身。
    ("stop_loss_price", "9.994"),
    ("take_profit_price", "10.006"),
]


@pytest.mark.parametrize(("field", "value"), NON_CENT_PRICES)
def test_bind_rejects_non_cent_or_unrepresentable_prices(field, value):
    protect = {field: value}
    with pytest.raises(InvalidArgument) as exc:
        bind_protection(_order(), protect, current_price=Decimal("10.00"), now=NOW)
    assert exc.value.code == "trigger.price_invalid"
    # detail 只带本字段与原值，不回显现价等其它输入
    assert exc.value.detail == {"field": field, "value": value}


@pytest.mark.parametrize("value", ["0.000", "-0.000", Decimal("0.00")])
def test_cent_floor_rejects_zero_and_negative_zero(value):
    """零/负零量化后仍等于输入，只应由 `rounded < CENT` 下界拦截。"""
    with pytest.raises(InvalidArgument) as exc:
        bind_protection(
            _order(), {"stop_loss_price": value}, current_price=Decimal("10.00"), now=NOW
        )
    assert exc.value.code == "trigger.price_invalid"
    assert exc.value.detail == {"field": "stop_loss_price", "value": str(value)}


def test_take_profit_1e100_is_invalid_argument_not_decimal_error():
    """`round_price(1e100)` 的 `decimal.InvalidOperation` 必须被包成领域错误。

    以前它从 `build_protection_triggers` 漏出去：父单已入队、资金已冻结，
    事务回滚后接口回 500；现在在持久化之前就拒单（4xx + order_rejected 事件）。
    """
    with pytest.raises(InvalidArgument) as exc:
        bind_protection(
            _order(),
            {"take_profit_price": "1e100"},
            current_price=Decimal("10.00"),
            now=NOW,
        )
    assert exc.value.code == "trigger.price_invalid"


@pytest.mark.parametrize(
    ("protect", "current"),
    [
        # 现价取得比 1000000 高/低，让相对校验放行，单独钉住上限
        ({"stop_loss_price": "1000001"}, "2000000"),
        ({"take_profit_price": "1000001"}, "1000000"),
    ],
)
def test_bind_rejects_prices_above_ceiling(protect, current):
    field, value = next(iter(protect.items()))
    with pytest.raises(InvalidArgument) as exc:
        bind_protection(
            _order(), protect, current_price=Decimal(current), now=NOW
        )
    assert exc.value.code == "trigger.price_invalid"
    assert exc.value.detail == {"field": field, "value": value}


#: 动作限价与 stop/take 价同一套规则：极端值不能 500，也不能静默量化成 0.00。
INVALID_ACTION_PRICES = [
    ("stop_action", "1e100"),
    ("take_action", "1e100"),
    ("stop_action", "1e-100"),
    ("take_action", "0.001"),
    ("stop_action", "0.000"),
]


@pytest.mark.parametrize(("action_field", "value"), INVALID_ACTION_PRICES)
def test_action_limit_price_uses_protect_price_rules(action_field, value):
    protect = {"stop_loss_price": "9.50", action_field: {"type": "limit", "price": value}}
    with pytest.raises(InvalidArgument) as exc:
        bind_protection(_order(), protect, current_price=Decimal("10.00"), now=NOW)
    assert exc.value.code == "trigger.price_invalid"
    assert exc.value.detail == {"field": f"{action_field}.price", "value": value}


@pytest.mark.parametrize(
    ("action_field", "value", "expected"),
    [
        ("stop_action", "9.50", "9.50"),
        ("stop_action", "9.500", "9.50"),
        ("take_action", "10.50", "10.50"),
        ("take_action", "0.01", "0.01"),
        ("take_action", "1000000", "1000000.00"),
    ],
)
def test_valid_action_limit_prices_stay_accepted(action_field, value, expected):
    protect = {"stop_loss_price": "9.50", action_field: {"type": "limit", "price": value}}
    spec = validate_protect(
        protect, side=Side.BUY, qty=1000, current_price=Decimal("10.00")
    )
    action = spec.stop_action if action_field == "stop_action" else spec.take_action
    assert action["type"] == "limit"
    assert action["price"] == expected


def test_valid_price_forms_stay_accepted_and_are_quantized():
    """整数、两位小数、尾零都合法；落库值统一成两位小数，合法输入行为不变。"""
    cases = [
        ("stop_loss_price", 9, "9.00"),
        ("stop_loss_price", "9.5", "9.50"),
        ("stop_loss_price", "9.500", "9.50"),
        ("stop_loss_price", Decimal("9.50"), "9.50"),
        ("take_profit_price", 11, "11.00"),
        ("take_profit_price", "10.50", "10.50"),
        ("take_profit_price", "10.500", "10.50"),
    ]
    for field, value, expected in cases:
        spec = validate_protect(
            {field: value}, side=Side.BUY, qty=1000, current_price=Decimal("10.00")
        )
        level = spec.stop_level if field == "stop_loss_price" else spec.take_level
        assert level == Decimal(expected), (field, value)
        legs = bind_protection(
            _order(), {field: value}, current_price=Decimal("10.00"), now=NOW
        )
        assert legs[0].trigger_spec["value"] == expected


def test_ceiling_and_floor_boundaries_are_inclusive():
    spec = validate_protect(
        {"take_profit_price": "1000000"},
        side=Side.BUY,
        qty=1000,
        current_price=Decimal("999999.00"),
    )
    assert spec.take_level == Decimal("1000000.00")
    spec = validate_protect(
        {"stop_loss_price": "0.01"},
        side=Side.BUY,
        qty=1000,
        current_price=Decimal("10.00"),
    )
    assert spec.stop_level == Decimal("0.01")


def test_pct_legs_keep_their_own_validation():
    """`pct` 两腿不走价格网格：比例各自按原规则校验，互不影响。"""
    spec = validate_protect(
        {"stop_loss_pct": "-5", "take_profit_pct": "10"},
        side=Side.BUY,
        qty=1000,
        current_price=Decimal("10.00"),
    )
    assert spec.stop_level is None and spec.take_level is None
    assert spec.stop_ratio == Decimal(-5)
    assert spec.take_ratio == Decimal(10)


# --------------------------------------- pct 解析价与 buffer_bps（第三轮 L1/L2）


@pytest.mark.parametrize("pct", ["-99.99", "-99.999", "-99.96"])
def test_stop_pct_that_resolves_below_one_cent_is_rejected(pct):
    """现价 10.00：pct ≤ -99.96 会把止损解析到 0.00，绑定期直接拒。"""
    with pytest.raises(InvalidArgument) as exc:
        validate_protect(
            {"stop_loss_pct": pct},
            side=Side.BUY,
            qty=1000,
            current_price=Decimal("10.00"),
        )
    assert exc.value.code == "trigger.price_invalid"
    assert exc.value.detail == {"field": "stop_loss_pct", "value": pct, "price": "0.00"}


@pytest.mark.parametrize(
    ("pct", "current"),
    [
        ("-99.95", "10.00"),  # 10 * 0.0005 = 0.005 → 0.01
        ("-99.9", "10.00"),  # 10 * 0.001 = 0.01
        ("-99.5", "1.00"),  # 1 * 0.005 = 0.005 → 0.01
    ],
)
def test_stop_pct_that_still_resolves_to_a_cent_is_accepted(pct, current):
    spec = validate_protect(
        {"stop_loss_pct": pct},
        side=Side.BUY,
        qty=1000,
        current_price=Decimal(current),
    )
    assert spec.stop_ratio == Decimal(pct)


async def test_stop_pct_activation_marks_unresolvable_leg_rejected():
    """绑定时现价 10.00 通过；成交成本 4.00 时解析成 0.00 → 该腿 rejected。"""
    repo = FakeTriggerRepo()
    order = _order(status=OrderStatus.FILLED, filled_qty=1000)
    legs = []
    for trigger in bind_protection(
        order, {"stop_loss_pct": "-99.9"}, current_price=Decimal("10.00"), now=NOW
    ):
        legs.append(await repo.add_trigger(trigger))
    position = Position(
        account_id=ACCOUNT,
        code="600000",
        qty_total=1000,
        qty_available=1000,
        frozen_qty=0,
        cost_price=Decimal("4.00"),
    )
    await on_buy_fill(repo, order, position, now=NOW)
    leg = repo.triggers[legs[0].id]
    assert leg.status is TriggerStatus.REJECTED
    assert leg.reason == "trigger.price_unresolvable"


async def test_stop_pct_activation_keeps_resolvable_leg_armed():
    repo = FakeTriggerRepo()
    order = _order(status=OrderStatus.FILLED, filled_qty=1000)
    legs = await _bound(repo, {"stop_loss_pct": "-5"})
    await on_buy_fill(repo, order, _position(), now=NOW)
    leg = repo.triggers[legs[0].id]
    assert leg.status is TriggerStatus.ARMED
    assert leg.trigger_spec["value"] == "9.50"


@pytest.mark.parametrize("pct", ["100", "0.01"])
def test_take_pct_resolved_price_is_bounded(pct):
    """止盈比例解析价超上限 → 拒绝；0.01% 在当前价下仍是合法的一分以上。"""
    if pct == "100":
        with pytest.raises(InvalidArgument) as exc:
            validate_protect(
                {"take_profit_pct": pct},
                side=Side.BUY,
                qty=1000,
                current_price=Decimal("1000000.00"),
            )
        assert exc.value.code == "trigger.price_invalid"
        assert exc.value.detail["field"] == "take_profit_pct"
        return
    spec = validate_protect(
        {"take_profit_pct": pct},
        side=Side.BUY,
        qty=1000,
        current_price=Decimal("10.00"),
    )
    assert spec.take_ratio == Decimal("0.01")


@pytest.mark.parametrize("value", ["1e100", "1e27", "10001"])
def test_action_buffer_bps_above_ceiling_is_rejected(value):
    protect = {
        "stop_loss_price": "9.50",
        "take_action": {"type": "opposite_best", "buffer_bps": value},
    }
    with pytest.raises(InvalidArgument) as exc:
        validate_protect(
            protect, side=Side.BUY, qty=1000, current_price=Decimal("10.00")
        )
    assert exc.value.code == "trigger.invalid_action"
    assert exc.value.detail == {"field": "take_action.buffer_bps", "value": value}


@pytest.mark.parametrize("value", ["0", "10000"])
def test_action_buffer_bps_boundaries_are_accepted(value):
    spec = validate_protect(
        {
            "take_profit_price": "11.00",
            "take_action": {"type": "opposite_best", "buffer_bps": value},
        },
        side=Side.BUY,
        qty=1000,
        current_price=Decimal("10.00"),
    )
    assert spec.take_action["buffer_bps"] == str(Decimal(value))


# --------------------------------------------- _quote_price 非正/不可表示（L3）


@pytest.mark.parametrize("current", [None, "0", "-1", "0.004", "NaN", "1e100"])
def test_missing_or_unrepresentable_current_price_is_quote_missing(current):
    """量化后 ≤0 / 不可表示 / 非有限 → `quote.missing`，不是价格网格错误。"""
    current_price = None if current is None else Decimal(current)
    with pytest.raises(InvalidArgument) as exc:
        validate_protect(
            {"stop_loss_price": "9.50"},
            side=Side.BUY,
            qty=1000,
            current_price=current_price,
        )
    assert exc.value.code == "quote.missing"


@pytest.mark.parametrize(
    "protect",
    [
        {"stop_loss_price": "10.00"},  # 量化后不低于现价
        {"stop_loss_price": "10.004"},  # 非分价，先被精度校验拒
        {"take_profit_price": "10.00"},  # 量化后不高于现价
    ],
)
def test_levels_equal_or_past_current_are_rejected(protect):
    """现价本身是分整数倍时，价格与现价相等/越界一律拒绝。

    「先量化现价再比较」这个时序由下面的 `test_relative_checks_compare_
    quantized_current_price` 钉住；本组输入靠精度校验也会被拒，不能用来证明时序。
    """
    with pytest.raises(InvalidArgument) as exc:
        bind_protection(_order(), protect, current_price=Decimal("10.00"), now=NOW)
    assert exc.value.code == "trigger.price_invalid"


@pytest.mark.parametrize(
    ("protect", "current", "quantized_current"),
    [
        # 现价三位小数：量化后与保护价相等，必须按严格 < / > 拒绝
        ({"stop_loss_price": "10.00"}, "10.004", "10.00"),
        ({"take_profit_price": "10.01"}, "10.006", "10.01"),
    ],
)
def test_relative_checks_compare_quantized_current_price(
    protect, current, quantized_current
):
    with pytest.raises(InvalidArgument) as exc:
        bind_protection(
            _order(), protect, current_price=Decimal(current), now=NOW
        )
    assert exc.value.code == "trigger.price_invalid"
    assert exc.value.detail["price"] == quantized_current


@pytest.mark.parametrize(
    ("protect", "current"),
    [
        ({"stop_loss_price": "9.99"}, "10.00"),
        ({"take_profit_price": "10.01"}, "10.00"),
    ],
)
def test_relative_boundary_one_cent_away_stays_accepted(protect, current):
    field, value = next(iter(protect.items()))
    spec = validate_protect(
        protect, side=Side.BUY, qty=1000, current_price=Decimal(current)
    )
    level = spec.stop_level if field == "stop_loss_price" else spec.take_level
    assert level == Decimal(value)


# --------------------------------------------------------------- 成交激活


async def test_buy_fill_arms_both_legs_with_reserved_qty():
    repo = FakeTriggerRepo()
    order = _order(status=OrderStatus.FILLED, filled_qty=1000)
    for trigger in bind_protection(
        order, {"stop_loss_price": "9.50", "take_profit_price": "11.00"},
        current_price=Decimal("10.00"), now=NOW,
    ):
        await repo.add_trigger(trigger)
    await on_buy_fill(repo, order, _position(), now=NOW)

    legs = await repo.list_triggers_by_parent_order(order.id)
    assert {leg.status for leg in legs} == {TriggerStatus.ARMED}
    assert {leg.reserved_qty for leg in legs} == {1000}
    assert all(leg.armed_at == NOW for leg in legs)


async def test_partial_buy_fill_reserves_only_filled_qty():
    repo = FakeTriggerRepo()
    order = _order(status=OrderStatus.PARTIAL, filled_qty=400)
    for trigger in bind_protection(
        order, {"stop_loss_price": "9.50"}, current_price=Decimal("10.00"), now=NOW
    ):
        await repo.add_trigger(trigger)
    await on_buy_fill(repo, order, _position(400), now=NOW)
    leg = (await repo.list_triggers_by_parent_order(order.id))[0]
    assert leg.status is TriggerStatus.ARMED
    assert leg.reserved_qty == 400


async def test_pct_level_resolves_on_cost_price_and_is_stable_afterwards():
    repo = FakeTriggerRepo()
    order = _order(status=OrderStatus.FILLED, filled_qty=1000)
    for trigger in bind_protection(
        order, {"stop_loss_pct": "-5"}, current_price=Decimal("10.00"), now=NOW
    ):
        await repo.add_trigger(trigger)
    await on_buy_fill(repo, order, _position(), now=NOW)
    leg = (await repo.list_triggers_by_parent_order(order.id))[0]
    assert leg.trigger_spec["value"] == "9.50"

    # 再加仓改成本：已解析的止损价不随行就市
    await on_buy_fill(repo, order, _position(), now=NOW)
    again = (await repo.list_triggers_by_parent_order(order.id))[0]
    assert again.trigger_spec["value"] == "9.50"


# ----------------------------------------------------- OCO 按剩余持仓重算


async def test_partial_child_fill_keeps_remaining_qty_armed():
    repo = FakeTriggerRepo()
    order = _order(status=OrderStatus.FILLED, filled_qty=1000)
    for trigger in bind_protection(
        order, {"stop_loss_price": "9.50", "take_profit_price": "11.00"},
        current_price=Decimal("10.00"), now=NOW,
    ):
        await repo.add_trigger(trigger)
    await on_buy_fill(repo, order, _position(), now=NOW)

    # 止损腿成交 400（先占到 child_live），持仓剩 600
    legs = await repo.list_triggers_by_parent_order(order.id)
    stop = next(leg for leg in legs if leg.kind is TriggerKind.OCO_STOP)
    stop = OrderTrigger(**{**_fields(stop), "status": TriggerStatus.CHILD_LIVE,
                           "child_order_id": 77, "id": stop.id})
    await repo.save_trigger(stop)
    child = _order(side=Side.SELL, qty=400, price="9.00", status=OrderStatus.PARTIAL,
                   filled_qty=400, order_id=77)
    await on_child_fill(repo, stop, child, now=NOW)
    await reconcile_position(repo, ACCOUNT, "600000", _position(600), now=NOW)

    after = await repo.list_triggers_by_parent_order(order.id)
    assert {leg.reserved_qty for leg in after} == {600}
    assert {leg.status for leg in after} == {
        TriggerStatus.CHILD_LIVE,
        TriggerStatus.ARMED,
    }

    # 剩余 600 也成交：组预留归零，兄弟腿取消
    stop = await repo.get_trigger_by_child_order(77)
    assert stop is not None
    await on_child_terminal(
        repo, stop, _order(side=Side.SELL, status=OrderStatus.FILLED, filled_qty=400,
                           qty=400, order_id=77),
        now=NOW,
    )
    await reconcile_position(repo, ACCOUNT, "600000", _position(0), now=NOW)
    final = await repo.list_triggers_by_parent_order(order.id)
    assert {leg.status for leg in final} == {
        TriggerStatus.FILLED,
        TriggerStatus.CANCELLED,
    }
    cancelled = [leg for leg in final if leg.status is TriggerStatus.CANCELLED]
    assert cancelled[0].expires_reason == "position_closed"
    assert all(leg.reserved_qty == 0 for leg in final)


async def test_manual_sell_shrinks_reserved_then_cancels_group():
    repo = FakeTriggerRepo()
    order = _order(status=OrderStatus.FILLED, filled_qty=1000)
    for trigger in bind_protection(
        order, {"stop_loss_price": "9.50", "take_profit_price": "11.00"},
        current_price=Decimal("10.00"), now=NOW,
    ):
        await repo.add_trigger(trigger)
    await on_buy_fill(repo, order, _position(), now=NOW)

    await reconcile_position(repo, ACCOUNT, "600000", _position(600), now=NOW)
    legs = await repo.list_triggers_by_parent_order(order.id)
    assert {leg.reserved_qty for leg in legs} == {600}
    assert {leg.status for leg in legs} == {TriggerStatus.ARMED}

    await reconcile_position(repo, ACCOUNT, "600000", _position(0), now=NOW)
    legs = await repo.list_triggers_by_parent_order(order.id)
    assert {leg.status for leg in legs} == {TriggerStatus.CANCELLED}


# --------------------------------------------------------- 子单失败与重试


async def test_child_rejected_retries_until_cap_then_rejects_leg():
    repo = FakeTriggerRepo()
    order = _order(status=OrderStatus.FILLED, filled_qty=1000)
    legs = [
        await repo.add_trigger(trigger)
        for trigger in bind_protection(
            order, {"stop_loss_price": "9.50", "take_profit_price": "11.00"},
            current_price=Decimal("10.00"), now=NOW,
        )
    ]
    await on_buy_fill(repo, order, _position(), now=NOW)
    stop = next(leg for leg in legs if leg.kind is TriggerKind.OCO_STOP)

    for attempt in range(1, MAX_PROTECTION_RETRY + 2):
        firing = OrderTrigger(
            **{**_fields(stop), "status": TriggerStatus.FIRING, "id": stop.id}
        )
        await repo.save_trigger(firing)
        await on_child_rejected(repo, firing, now=NOW, reason="risk.quote_stale")
        fresh = repo.triggers[stop.id]
        if attempt <= MAX_PROTECTION_RETRY:
            assert fresh.status is TriggerStatus.ARMED
            assert fresh.retry_count == attempt
        else:
            # 用完 3 次重试后仍失败 → 终结该腿
            assert fresh.status is TriggerStatus.REJECTED
            assert fresh.retry_count == MAX_PROTECTION_RETRY
        stop = fresh

    # 兄弟腿回 armed，持仓还在
    profit = next(
        leg for leg in await repo.list_triggers_by_parent_order(order.id)
        if leg.kind is TriggerKind.OCO_PROFIT
    )
    assert profit.status is TriggerStatus.ARMED


async def test_child_rejected_insufficient_position_is_terminal():
    repo = FakeTriggerRepo()
    legs = await _bound(repo, {"stop_loss_price": "9.50"})
    leg = legs[0]
    firing = OrderTrigger(
        **{**_fields(leg), "status": TriggerStatus.FIRING, "id": leg.id}
    )
    await repo.save_trigger(firing)
    await on_child_rejected(
        repo, firing, now=NOW, reason="risk.insufficient_position"
    )
    assert repo.triggers[leg.id].status is TriggerStatus.REJECTED


async def test_child_terminal_rearms_trigger_with_retry():
    repo = FakeTriggerRepo()
    repo.positions[(ACCOUNT, "600000")] = _position()
    legs = await _bound(repo, {"stop_loss_price": "9.50"})
    await on_buy_fill(
        repo, _order(status=OrderStatus.FILLED, filled_qty=1000), _position(), now=NOW
    )
    leg = legs[0]
    live = OrderTrigger(
        **{**_fields(leg), "status": TriggerStatus.CHILD_LIVE,
           "child_order_id": 88, "id": leg.id}
    )
    await repo.save_trigger(live)
    await on_child_terminal(
        repo,
        live,
        _order(side=Side.SELL, status=OrderStatus.CANCELLED, qty=1000,
               filled_qty=0, order_id=88),
        now=NOW,
    )
    fresh = repo.triggers[leg.id]
    assert fresh.status is TriggerStatus.ARMED
    assert fresh.retry_count == 1
    assert fresh.child_order_id is None


# ------------------------------------------------------------ 父单终结/撤单


async def test_parent_cancel_only_drops_pending_fill():
    repo = FakeTriggerRepo()
    order = _order(status=OrderStatus.CANCELLED)
    for trigger in bind_protection(
        order, {"stop_loss_price": "9.50", "take_profit_price": "11.00"},
        current_price=Decimal("10.00"), now=NOW,
    ):
        await repo.add_trigger(trigger)
    await on_parent_terminal(repo, order, now=NOW, reason="parent_cancelled")
    legs = await repo.list_triggers_by_parent_order(order.id)
    assert {leg.status for leg in legs} == {TriggerStatus.CANCELLED}

    # 已 armed 的父单再终结：不动
    armed_order = _order(order_id=2, status=OrderStatus.FILLED, filled_qty=1000)
    armed = await _bound(repo, {"stop_loss_price": "9.40"}, order=armed_order)
    await on_buy_fill(repo, armed_order, _position(), now=NOW)
    await on_parent_terminal(repo, armed_order, now=NOW, reason="parent_expired")
    assert repo.triggers[armed[0].id].status is TriggerStatus.ARMED


async def test_cancel_group_cancels_all_legs_by_default():
    repo = FakeTriggerRepo()
    order = _order(status=OrderStatus.FILLED, filled_qty=1000)
    legs = [
        await repo.add_trigger(trigger)
        for trigger in bind_protection(
            order, {"stop_loss_price": "9.50", "take_profit_price": "11.00"},
            current_price=Decimal("10.00"), now=NOW,
        )
    ]
    await on_buy_fill(repo, order, _position(), now=NOW)
    cancelled = await cancel(repo, legs[0], now=NOW, oco=True, reason="manual")
    assert len(cancelled) == 2
    assert {t.status for t in cancelled} == {TriggerStatus.CANCELLED}


async def test_cancel_single_leg_keeps_sibling():
    repo = FakeTriggerRepo()
    order = _order(status=OrderStatus.FILLED, filled_qty=1000)
    legs = [
        await repo.add_trigger(trigger)
        for trigger in bind_protection(
            order, {"stop_loss_price": "9.50", "take_profit_price": "11.00"},
            current_price=Decimal("10.00"), now=NOW,
        )
    ]
    await on_buy_fill(repo, order, _position(), now=NOW)
    cancelled = await cancel(repo, legs[0], now=NOW, oco=False, reason="manual")
    assert len(cancelled) == 1
    sibling = next(t for t in repo.triggers.values() if t.id == legs[1].id)
    assert sibling.status is TriggerStatus.ARMED


async def test_cancel_rejects_firing_leg():
    repo = FakeTriggerRepo()
    legs = await _bound(repo, {"stop_loss_price": "9.50"})
    firing = OrderTrigger(
        **{**_fields(legs[0]), "status": TriggerStatus.FIRING, "id": legs[0].id}
    )
    await repo.save_trigger(firing)
    with pytest.raises(NotFound) as exc:
        await cancel(repo, firing, now=NOW, oco=True, reason="manual")
    assert exc.value.code == "trigger.not_cancellable"


def _unused(*args):  # pragma: no cover - 保持 date 引入被使用（类型提示在别处）
    return date, args, uuid4
