"""拒单分层：把拒单码归到「谁不接」的三层（`docs/risk-control.md` §一）。

> 铁律：**前两层拒单是「市场不接」，第三层拒单是「平台不授权」**，两者都要在 audit_log 里
> 区分记录（`scope` 分别 `market` / `broker` / `platform`），不能让 agent 分不清是规则不允许
> 还是自己越权。

纯函数：只回答「这个拒单码属于哪一层」，不碰数据库、不碰框架。
"""
from __future__ import annotations

from enum import StrEnum


class RejectionScope(StrEnum):
    """拒单归属的三层。"""

    MARKET = "market"  # 交易所规则（写死）：涨跌停、价格笼子、申报单位
    BROKER = "broker"  # 券商风控（写死）：资金/持仓可用性、账户归属、行情新鲜度
    PLATFORM = "platform"  # 平台风控（可配）：mandate 越权、限额、熔断


#: 交易所层拒单码（`docs/risk-control.md` §二 第 4、6 项）
_MARKET_CODES = frozenset({"risk.bad_qty", "risk.price_out_of_cage"})

#: 平台层拒单码前缀（mandate / 熔断 / 会话降权）
#: `risk.held_` 覆盖 held 会话三道闸：held_session_forbidden（非交易时段）/
#: held_auction_forbidden（集合竞价）/ held_order_quota_exceeded（每日自主笔数）
_PLATFORM_PREFIXES = (
    "risk.mandate.",
    "risk.breaker.",
    "risk.auto_level.",
    "risk.frozen",
    "risk.held_",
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
