"""Orca 跟踪项 107：委托进终态必须退出竞价池（不变式的领域单测 + 静态守卫）。

不变式：**`auction_pending=true ⇒ status 在途（submitted / partial）`**。
竞价池（部分索引 `ix_oms_order_auction_pending`、09:25 结算入口、09:30 兜底清理）
只收在途委托；终态行留着 `true` 会让回执自相矛盾（`status=cancelled` 却
`auction_pending=true`），索引也持续吃终态行、选择性只降不升。

落点是 `Order.enter_terminal()`：把「置状态 + 盖终态时间戳 + 清竞价池标记」收成
一个领域动作，杜绝各终态转换处再漏清。**本文件不连库**——真链路（撤单 / 日终废单 /
收口撤单）的红→绿见 `test_trading_auction_pending_terminal_db.py`。

静态守卫（`test_no_bare_terminal_status_assignment`）是这片的主要防回归手段：
「新增一条终态转换却忘了清标记」在功能测试里通常看不出来（撮合/结算都以 status
过滤，flag 漏清只污染回执与索引），所以直接守写法——`app/` 里不许再出现裸的
`<obj>.status = OrderStatus.<终态>`，必须走 `enter_terminal`。基线代码实测 5 处红。
"""
from __future__ import annotations

import ast
import pathlib
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Side
from app.trading.domain.models import Order, OrderStatus

APP_ROOT = pathlib.Path(__file__).resolve().parents[1] / "app"
AT = datetime(2026, 11, 19, 15, 30, tzinfo=CN_TZ)

#: 终态 → 该片要求同时盖上的终态时间戳列
_TERMINAL_STAMP = {
    OrderStatus.FILLED: "filled_at",
    OrderStatus.CANCELLED: "cancelled_at",
    OrderStatus.EXPIRED: "expired_at",
}


def _order(**overrides) -> Order:
    """竞价窗口挂单形态：`submitted` + `auction_pending=true`。"""
    fields: dict = {
        "account_id": uuid4(),
        "code": "600000",
        "side": Side.BUY,
        "price": Decimal("10.00"),
        "qty": 100,
        "id": 1,
        "submitted_at": datetime(2026, 11, 19, 9, 16, tzinfo=CN_TZ),
        "auction_pending": True,
    }
    fields.update(overrides)
    return Order(**fields)


@pytest.mark.parametrize(
    ("status", "stamp_attr"), sorted(_TERMINAL_STAMP.items(), key=lambda kv: kv[0].value)
)
def test_enter_terminal_clears_auction_pending_and_stamps_time(
    status: OrderStatus, stamp_attr: str
) -> None:
    order = _order()
    order.enter_terminal(status, at=AT)

    assert order.status is status
    assert order.auction_pending is False, "终态行不得留在竞价池（不变式 auction_pending⇒在途）"
    assert getattr(order, stamp_attr) == AT, "终态时间戳由同一动作盖，避免各调用点漏写"
    # 只盖自己那一列，别把另外两种终态时间也填上（口径混淆会让废单看起来像撤单）
    for other_attr in set(_TERMINAL_STAMP.values()) - {stamp_attr}:
        assert getattr(order, other_attr) is None


def test_enter_terminal_leaves_inflight_orders_alone() -> None:
    """非终态（submitted / partial）不接受：这是调用方写错，不能静默改状态。"""
    for inflight in (OrderStatus.SUBMITTED, OrderStatus.PARTIAL):
        order = _order(status=inflight)
        with pytest.raises(InvalidArgument) as excinfo:
            order.enter_terminal(inflight, at=AT)

        assert excinfo.value.code == "order.status_not_terminal"
        assert order.status is inflight
        assert order.auction_pending is True, "拒绝时必须一个字段都不动"


def test_terminal_payload_is_never_self_contradictory() -> None:
    """回执契约：`to_payload()` 里 status 终态与 auction_pending 不能同时出现。"""
    for status in _TERMINAL_STAMP:
        order = _order()
        order.enter_terminal(status, at=AT)
        payload = order.to_payload()

        assert OrderStatus(payload["status"]).is_terminal
        assert payload["auction_pending"] is False, (
            f"agent 收到 status={payload['status']} 却 auction_pending=true 是自相矛盾的回执"
        )


def _bare_terminal_assignments() -> list[str]:
    """`app/` 里所有裸写的 `<obj>.status = OrderStatus.<终态>`（应为 0 处）。"""
    terminal = {status.name for status in OrderStatus if status.is_terminal}
    hits: list[str] = []
    for path in sorted(APP_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            value = node.value
            direct = (
                isinstance(value, ast.Attribute)
                and isinstance(value.value, ast.Name)
                and value.value.id == "OrderStatus"
                and value.attr in terminal
            )
            for target in node.targets:
                if isinstance(target, ast.Attribute) and target.attr == "status":
                    if direct:
                        hits.append(f"{path.relative_to(APP_ROOT.parent)}:{node.lineno}")
                    elif isinstance(value, ast.Constant) and value.value in {
                        "filled",
                        "cancelled",
                        "expired",
                    }:
                        # 字符串字面量同属裸写：绕过 enter_terminal 就是绕过不变式
                        hits.append(f"{path.relative_to(APP_ROOT.parent)}:{node.lineno}(字面量)")
    return hits


def test_no_bare_terminal_status_assignment() -> None:
    hits = _bare_terminal_assignments()
    assert not hits, (
        "终态转换必须走 `Order.enter_terminal(...)`（Orca 跟踪项 107：终态要同时清 "
        f"auction_pending），裸写 status 的位置：{hits}"
    )
