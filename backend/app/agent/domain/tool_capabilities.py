"""MCP 工具的 capability 归属（item 111 / S2）。

`tools/list` 按角色能力过滤：非交易角色（`role.kind != trading` 或 `trading_enabled=false`）
不应该在工具清单里看到 `order_*`——**看不见比看见了再拒更省事**：agent 不会规划一个
调不通的动作，也不会在 prompt 里反复试探。

口径：

- 每个工具必须在这里登记一个能力（`test_mcp_tool_capabilities` 守完整性，漏登记会挂）；
- `trading.write` 只有「能开仓的角色」才给（`capabilities.can_trade`）；
- `agent_whoami` / `wake_done` 是会话生命线，**永远可见**——否则角色配错能力会让
  agent 连「我是谁」都查不到、连收尾都做不了；
- 未登记的新工具运行时按**可见**处理（宁可多给一个读工具，也不让漏登记把全量工具
  静默藏掉）；登记完整性由测试兜住。

只做可见性，不做执行拦截：真正的执行闸门在 trading 用例最外层（`role.trading_disabled`），
两层都装是因为「MCP 只是入口之一，REST 还有直连」——见 `docs/role-kinds.md` §三层闸门。
"""
from __future__ import annotations

from collections.abc import Sequence

from app.shared.kernel.capabilities import (
    CAP_ACCOUNT_READ,
    CAP_ALL,
    CAP_MARKET_READ,
    CAP_STRATEGY_READ,
    CAP_STRATEGY_WRITE,
    CAP_TRADING_WRITE,
    can_trade,
    has_capability,
)

#: 账户 / 委托 / 持仓 / 风控状态的只读工具。
ACCOUNT_READ_TOOLS: frozenset[str] = frozenset(
    {
        "agent_whoami",
        "account_list",
        "account_query",
        "position_query",
        "order_query",
        "trade_query",
        "ledger_get",
        "risk_status_get",
        "risk_breakers_get",
    }
)

#: 会产生资金/委托状态变化的交易工具（非交易角色的核心禁区别）。
TRADING_WRITE_TOOLS: frozenset[str] = frozenset({"order_place", "order_cancel"})

#: 记录 / 计划 / 订阅 / 报名 / 角色打法增删（写自己的东西，不动钱）。
STRATEGY_WRITE_TOOLS: frozenset[str] = frozenset(
    {
        "desk_set",
        "agenda_add",
        "agenda_done",
        "note_add",
        "output_write",
        "plan_create",
        "plan_update",
        "watch_create",
        "watch_cancel",
        "wake_schedule",
        "wake_done",
        "room_noop",
        "task_assign",
        "task_accept",
        "task_decline",
        "task_complete",
        "event_create",
        "session_rotate",
        "subscribe_update",
        "contest_join",
        "contest_cancel",
        "contest_withdraw",
        "role_create",
        "role_update",
        "role_delete",
        "role_share",
        "playbook_create",
        "playbook_update",
        "playbook_delete",
        "playbook_share",
        "capital_allocate",
        "capital_withdraw",
    }
)

#: 读自己的记录 / 角色 / 打法 / 比赛信息。
STRATEGY_READ_TOOLS: frozenset[str] = frozenset(
    {
        "desk_get",
        "agenda_list",
        "plan_list",
        "note_list",
        "output_list",
        "output_read",
        "watchlist_get",
        "subscribe_list",
        "event_list",
        "task_list",
        "contest_list",
        "contest_get",
        "contest_me",
        "contest_leaderboard",
        "role_list",
        "role_get",
        "playbook_list",
        "playbook_get",
        "capital_pool_get",
    }
)

#: 会话生命线：任何角色都可见（不过滤），理由见模块 docstring。
#: `room_noop` 跟 `wake_done` 同源——房间成员身份不受角色能力约束，所以「收到群聊摘要
#: 后决定不回」这个动作每个角色都得能调，否则研究型角色在 digest 房里只能干沉默、审计里
#: 看不到它为什么没回。
ALWAYS_VISIBLE_TOOLS: frozenset[str] = frozenset(
    {"agent_whoami", "wake_done", "room_noop", "session_rotate"}
)

#: 工具 → 能力。行情读工具不在表里，统一落到 `market.read`（见 `capability_of`）。
TOOL_CAPABILITIES: dict[str, str] = {
    **{name: CAP_ACCOUNT_READ for name in ACCOUNT_READ_TOOLS},
    **{name: CAP_TRADING_WRITE for name in TRADING_WRITE_TOOLS},
    **{name: CAP_STRATEGY_READ for name in STRATEGY_READ_TOOLS},
    **{name: CAP_STRATEGY_WRITE for name in STRATEGY_WRITE_TOOLS},
}

#: 明确归到 `market.read` 的工具（行情/榜单/池子/新闻/股票档案）。
MARKET_READ_TOOLS: frozenset[str] = frozenset(
    {
        "quote_get",
        "overseas_get",
        "kline_get",
        "minute_get",
        "limit_up_pool_get",
        "dragon_tiger_get",
        "sector_flow_get",
        "news_get",
        "emotion_get",
        "limit_up_ladder_get",
        "sprint_pool_get",
        "broken_board_pool_get",
        "auction_get",
        "lhb_seats_get",
        "sector_water_get",
        "stock_profile_get",
        "ranking_get",
        "index_snapshot_get",
        "sector_board_get",
        "sector_pool_get",
        "limit_down_pool_get",
        "zt_reasons_get",
        "sector_members_get",
        "resolve_code_get",
        "seal_snapshot_get",
        # 选股结果是「读市场筛选结果」，不是写策略；研究角色也需要看
        "candidate_list",
        "candidate_get",
    }
)


def capability_of(tool: str) -> str:
    """工具 → 能力；未登记的按 `market.read`（只读兜底）处理。"""
    return TOOL_CAPABILITIES.get(tool) or CAP_MARKET_READ


def tool_visible(tool: str, capabilities: Sequence[str], trading_enabled: bool) -> bool:
    """这个角色看不看得见某个工具。

    `trading_enabled=False` 时即使 `capabilities=["*"]` 也**隐藏**交易写工具：
    开关与能力是「与」关系，两个都要满足（`shared.kernel.capabilities.can_trade`）。
    """
    if tool in ALWAYS_VISIBLE_TOOLS:
        return True
    if CAP_ALL in capabilities:
        if tool in TRADING_WRITE_TOOLS:
            return can_trade(capabilities, trading_enabled)
        return True
    capability = capability_of(tool)
    if capability == CAP_TRADING_WRITE:
        return can_trade(capabilities, trading_enabled)
    return has_capability(capabilities, capability)


def visible_tool_names(
    tool_names: Sequence[str], capabilities: Sequence[str], trading_enabled: bool
) -> list[str]:
    """按角色闸门过滤工具名（保持原顺序）。"""
    return [name for name in tool_names if tool_visible(name, capabilities, trading_enabled)]


def hidden_tool_names(tool_names: Sequence[str]) -> frozenset[str]:
    """**任何角色都该消失**的工具集合（当前为空，留作审计/调试入口）。"""
    return frozenset()


__all__ = [
    "ACCOUNT_READ_TOOLS",
    "ALWAYS_VISIBLE_TOOLS",
    "MARKET_READ_TOOLS",
    "STRATEGY_READ_TOOLS",
    "STRATEGY_WRITE_TOOLS",
    "TOOL_CAPABILITIES",
    "TRADING_WRITE_TOOLS",
    "capability_of",
    "hidden_tool_names",
    "tool_visible",
    "visible_tool_names",
]
