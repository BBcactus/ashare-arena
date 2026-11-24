"""能力名（capability）词表：跨领域的粗粒度权限口径（item 111 / S2）。

为什么放 shared/kernel：同一组能力名要被三方读——strategy 域写进 `role.capabilities`、
identity 域 `/agent/me` 原样透出、trading 域在下单用例最外层判定。任一方各自写一份
字符串常量，迟早出现 `trading.write` / `trade.write` 这种一个字母的漂移，而漂移的
表现是「闸门静默失效」——最难发现的一类 bug。

**只放词表与纯函数**：怎么给角色配能力是 strategy 域的事，怎么按能力过滤工具是 agent
域的事，怎么判开仓是 trading 域的事；shared 只保证大家说的是同一个词。
"""
from __future__ import annotations

from collections.abc import Sequence

#: 通配：拥有它等于拥有全部能力。
CAP_ALL = "*"
CAP_MARKET_READ = "market.read"
CAP_ACCOUNT_READ = "account.read"
CAP_TRADING_WRITE = "trading.write"
CAP_STRATEGY_READ = "strategy.read"
CAP_STRATEGY_WRITE = "strategy.write"

#: 已知能力全集（不允许自造：新增能力要同时改工具映射与文档）。
CAPABILITIES: tuple[str, ...] = (
    CAP_MARKET_READ,
    CAP_ACCOUNT_READ,
    CAP_TRADING_WRITE,
    CAP_STRATEGY_READ,
    CAP_STRATEGY_WRITE,
)


def has_capability(capabilities: Sequence[str], capability: str) -> bool:
    """`*` 命中一切；否则精确匹配。空集合 = 什么都不许。"""
    return CAP_ALL in capabilities or capability in capabilities


def can_trade(capabilities: Sequence[str], trading_enabled: bool) -> bool:
    """开仓判据：开关打开 **且** 有 `trading.write`。

    两个字段必须同时满足才放行：只有开关没有能力（或反过来）= 配置不一致，
    按**拒绝**处理（fail closed），而不是找一个字段放行。
    """
    return trading_enabled and has_capability(capabilities, CAP_TRADING_WRITE)


__all__ = [
    "CAPABILITIES",
    "CAP_ACCOUNT_READ",
    "CAP_ALL",
    "CAP_MARKET_READ",
    "CAP_STRATEGY_READ",
    "CAP_STRATEGY_WRITE",
    "CAP_TRADING_WRITE",
    "can_trade",
    "has_capability",
]
