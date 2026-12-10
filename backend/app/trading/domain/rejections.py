"""拒单分层：把拒单码归到「谁不接」的三层（`docs/risk-control.md` §一）。

> 铁律：**前两层拒单是「市场不接」，第三层拒单是「平台不授权」**，两者都要在 audit_log 里
> 区分记录（`scope` 分别 `market` / `broker` / `platform`），不能让 agent 分不清是规则不允许
> 还是自己越权。

纯函数：只回答「这个拒单码属于哪一层」，不碰数据库、不碰框架。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID

from app.shared.kernel.trading_rules import Side


class RejectionScope(StrEnum):
    """拒单归属的三层。"""

    MARKET = "market"  # 交易所规则（写死）：涨跌停、价格笼子、申报单位
    BROKER = "broker"  # 券商风控（写死）：资金/持仓可用性、账户归属、行情新鲜度
    PLATFORM = "platform"  # 平台风控（可配）：mandate 越权、限额、熔断


#: 交易所层拒单码（`docs/risk-control.md` §二 第 4、6 项）。
#: 时段闸（`order.session_closed` / `order.cancel_closed`）由交易所营业时间决定，
#: 同属「市场不接」：换参数重试没用，要换时间（PR #292 评审 P3-1）。
_MARKET_CODES = frozenset(
    {
        "risk.bad_qty",
        "risk.price_out_of_cage",
        "order.session_closed",
        "order.cancel_closed",
    }
)

#: 平台层拒单码前缀（mandate / 熔断 / 会话降权）
#: `risk.held_` 覆盖 held 会话两道闸：held_session_forbidden（非交易时段）/
#: held_order_quota_exceeded（每日自主笔数）。竞价窗口禁单码（held_auction_forbidden）
#: 已随 item 478 二期退役——held 与 full 同权挂单。
_PLATFORM_PREFIXES = (
    "risk.mandate.",
    "risk.breaker.",
    "risk.auto_level.",
    "risk.frozen",
    "risk.held_",
    # §5.12 风险第 1 行：触发引擎 stale，平台自身保护不可用——不是市场/券商问题
    "risk.protection_unavailable",
    # item 111 / S2：角色没开交易（非交易角色想开仓）——平台不授权
    "role.",
)


def scope_of(code: str | None) -> RejectionScope:
    """拒单码 → 归属层。未知码按 `broker` 处理（「市场不接」优先，避免把规则问题说成越权）。"""
    if not code:
        return RejectionScope.BROKER
    if code in _MARKET_CODES:
        return RejectionScope.MARKET
    if code.startswith(_PLATFORM_PREFIXES):
        return RejectionScope.PLATFORM
    return RejectionScope.BROKER


@dataclass(slots=True)
class OrderRejection:
    """一次被拒的下单尝试（`oms_order_reject` 的领域形态，append-only）。

    这是给 agent 看的**业务回执**；owner 侧的不可变审计仍写 `audit_log`，两边字段用途不同。
    `price_band` / `counters` / `facts` 是结构化拒因，本片只做落库与查询，不在这里计算。
    """

    account_id: UUID
    code: str
    side: Side
    price: Decimal
    qty: int
    reason_code: str
    scope: RejectionScope
    message: str
    id: int | None = None
    agent_id: UUID | None = None
    price_band: dict[str, Any] | None = None
    counters: list[dict[str, Any]] = field(default_factory=list)
    facts: dict[str, Any] = field(default_factory=dict)
    resume: str | None = None
    session_access: str | None = None
    session_id: str | None = None
    trace_id: str | None = None
    created_at: datetime | None = None
