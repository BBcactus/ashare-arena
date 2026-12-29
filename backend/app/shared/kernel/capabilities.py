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

#: 通配：拥有它等于拥有全部能力（`strategy.config` 例外，见下）。
CAP_ALL = "*"
CAP_MARKET_READ = "market.read"
CAP_ACCOUNT_READ = "account.read"
CAP_TRADING_WRITE = "trading.write"
CAP_STRATEGY_READ = "strategy.read"
CAP_STRATEGY_WRITE = "strategy.write"
#: owner 配置面：给 agent 定规矩的工具（角色 / 打法 / 比赛 / 派活 / 本金池）。
#: **`*` 不覆盖它**——交易角色的默认能力就是 `*`，若 `*` 连它一起给，这层分层永远不生效。
#: item 436（工具全放开）后它**不再决定工具可见性**（全量可见），词表值保留兼容存量角色。
CAP_STRATEGY_CONFIG = "strategy.config"

#: 已知能力全集（不允许自造：新增能力要同时改工具映射与文档）。
CAPABILITIES: tuple[str, ...] = (
    CAP_MARKET_READ,
    CAP_ACCOUNT_READ,
    CAP_TRADING_WRITE,
    CAP_STRATEGY_READ,
    CAP_STRATEGY_WRITE,
    CAP_STRATEGY_CONFIG,
)

#: 必须**字面写着**才生效的能力（`*` 不覆盖）。见 `has_explicit_capability`。
CAPABILITIES_NOT_IMPLIED_BY_ALL: frozenset[str] = frozenset({CAP_STRATEGY_CONFIG})


def has_capability(capabilities: Sequence[str], capability: str) -> bool:
    """`*` 命中一切；否则精确匹配。空集合 = 什么都不许。

    注意：判 `strategy.config` **不要**用这个函数（`*` 会命中），用
    `has_explicit_capability`——两个函数各管一段，混用是「能力静默放行」的经典入口。
    """
    return CAP_ALL in capabilities or capability in capabilities


def has_explicit_capability(capabilities: Sequence[str], capability: str) -> bool:
    """owner 显式开的能力：`CAPABILITIES_NOT_IMPLIED_BY_ALL` 里的能力只有字面出现才算。

    历史上只有一个用途：`strategy.config`（owner 配置面）默认不挂给普通 agent，
    即使它的角色能力是 `*`。item 436（工具全放开）后**没有闸门再读它**（工具全量可见），
    归一化规则保留，避免「`*` 悄悄吞掉例外」这类漂移在别的判定里复活。
    其余能力仍走 `has_capability` 的 `*` 通吃语义。
    """
    if capability in CAPABILITIES_NOT_IMPLIED_BY_ALL:
        return capability in capabilities
    return has_capability(capabilities, capability)


def can_trade(capabilities: Sequence[str], trading_enabled: bool) -> bool:
    """开仓判据：开关打开 **且** 有 `trading.write`。

    两个字段必须同时满足才放行：只有开关没有能力（或反过来）= 配置不一致，
    按**拒绝**处理（fail closed），而不是找一个字段放行。
    """
    return trading_enabled and has_capability(capabilities, CAP_TRADING_WRITE)


def effective_capabilities(
    role_capabilities: Sequence[str], override: Sequence[str] | None
) -> tuple[str, ...]:
    """agent 级覆盖优先于角色能力（item 274 片5）。

    `override is None` = 跟随角色（历史行为，含角色被删时调用方兜底的 `["*"]`）；
    `override == []` = 显式「什么都不给」，与 None 区分开——空列表是配置，不是缺省。
    覆盖是**整份替换**而不是并入：并入会让 owner 没法只给一个 agent 减能力。
    """
    if override is not None:
        return tuple(str(item) for item in override)
    return tuple(role_capabilities)


__all__ = [
    "CAPABILITIES",
    "CAPABILITIES_NOT_IMPLIED_BY_ALL",
    "CAP_ACCOUNT_READ",
    "CAP_ALL",
    "CAP_MARKET_READ",
    "CAP_STRATEGY_CONFIG",
    "CAP_STRATEGY_READ",
    "CAP_STRATEGY_WRITE",
    "CAP_TRADING_WRITE",
    "can_trade",
    "effective_capabilities",
    "has_capability",
    "has_explicit_capability",
]
