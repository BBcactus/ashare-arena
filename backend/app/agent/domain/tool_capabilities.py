"""MCP 工具的 capability 归属（item 111 / S2；item 274 片4 加 owner 配置面）。

`tools/list` 按角色能力过滤：非交易角色（`role.kind != trading` 或 `trading_enabled=false`）
不应该在工具清单里看到 `order_*`——**看不见比看见了再拒更省事**：agent 不会规划一个
调不通的动作，也不会在 prompt 里反复试探。

口径：

- 每个工具必须在这里登记一个能力（`test_mcp_tool_capabilities` 守完整性，漏登记会挂）；
- `trading.write` 只有「能开仓的角色」才给（`capabilities.can_trade`）；
- `strategy.config`（`OWNER_CONFIG_TOOLS`）是 **owner 配置面**：角色 / 打法的写操作、比赛 /
  派活 / 本金池这类「给 agent 定规矩」的工具。它**默认不挂**，只有 owner 在角色能力里
  显式写 `strategy.config` 才挂——`*` 不覆盖它（`has_explicit_capability`），否则交易角色的
  默认能力就是 `*`，分层等于没做。理由见 `docs/role-kinds.md` §二、§三；
- 角色模板与打法模板的**读**（`CATALOG_READ_TOOLS`）不是配置动作，归 `strategy.read`，
  默认交易角色就能看见——agent 选型 / 自查需要目录；写操作仍留在配置面；
- `agent_whoami` / `wake_done` / `room_noop` / `session_rotate` 是会话生命线，**永远可见**——
  否则角色配错能力会让 agent 连「我是谁」都查不到、连收尾和换会话都做不了；
- 未登记的新工具运行时按**可见**处理（宁可多给一个读工具，也不让漏登记把全量工具
  静默藏掉）；登记完整性由测试兜住。

只做可见性，不做执行拦截：真正的执行闸门在 trading 用例最外层（`role.trading_disabled`），
两层都装是因为「MCP 只是入口之一，REST 还有直连」——见 `docs/role-kinds.md` §三层闸门。
"""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.shared.kernel.capabilities import (
    CAP_ACCOUNT_READ,
    CAP_ALL,
    CAP_MARKET_READ,
    CAP_STRATEGY_CONFIG,
    CAP_STRATEGY_READ,
    CAP_STRATEGY_WRITE,
    CAP_TRADING_WRITE,
    can_trade,
    has_capability,
    has_explicit_capability,
)

#: 账户 / 委托 / 持仓 / 风控状态的只读工具。
ACCOUNT_READ_TOOLS: frozenset[str] = frozenset(
    {
        "agent_whoami",
        "account_query",
        "position_query",
        "order_query",
        "ledger_get",
        "risk_get",
    }
)

#: 会产生资金/委托状态变化的交易工具（非交易角色的核心禁区别）。
TRADING_WRITE_TOOLS: frozenset[str] = frozenset({"order_place", "order_cancel"})

#: 记录 / 计划 / 订阅 / 任务回执（写自己的东西，不动钱）。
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
        "task_update",
        "event_create",
        "session_rotate",
        "subscribe_update",
        # 账户级主打法（D2）：写自己已绑定账户的策略选择，不动钱；执行闸门在
        # trading 用例（绑定归属 + 账户白名单），不是工具可见性。
        "account_playbook_bind",
        # 换角色申请（D4）：只是**提申请**，不改任何配置——批准权在 owner 的 REST。
        # 归 strategy.write 而不是 OWNER_CONFIG_TOOLS：研究角色最需要用它申请开交易，
        # 挂到 owner 配置面等于「想要权限的角色反而看不到求权限的入口」。
        "agent_config_request",
        # 自设交易规则（片 B）：只是给自己加约束（加完可能拒自己的单），不碰别人的
        # 规则、不动账户；归 strategy.write，任何能交易的 agent 都该能约束自己。
        "rule_add",
        "rule_remove",
    }
)

#: 读自己的记录 / 计划 / 订阅 / 任务。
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
        "memory_search",
        "rule_list",
    }
)

#: 角色模板 / 打法模板的**目录读**（item 275 D1）：选型与自查的输入，不是配置动作。
#: 归 `strategy.read`（`*` 默认可读）；创建 / 修改 / 删除 / 分享仍在 `OWNER_CONFIG_TOOLS`，
#: 需要 owner 显式开通 `strategy.config`。
CATALOG_READ_TOOLS: frozenset[str] = frozenset(
    {
        "role_list",
        "role_get",
        "playbook_list",
        "playbook_get",
    }
)

#: **owner 配置面**（item 274 §3.3）：给 agent 定规矩的工具——角色/打法的**写操作**、比赛、
#: 派活、本金池。默认不挂给普通 agent，只有 owner 在角色能力里显式写 `strategy.config`
#: 才可见（`*` 不覆盖）。逐条理由：
#:
#: - `role_*`：`role_update` 能改自己角色的 capabilities——挂给 agent 等于让它给自己发权限，
#:   是提权路径；目录读 `role_list`/`role_get` 已移出到 `CATALOG_READ_TOOLS`；
#: - `playbook_*`：同理（打法模板是 owner 侧基线，agent 生成的私有打法也要 owner 挂上才生效）；
#: - `contest_*`：报名/退赛/报名费是 owner 决策面（`contest_withdraw` 不可逆，item 236 实测
#:   agent 自己把报名退掉了）；比赛状态对判断不构成输入；
#: - `task_assign`：派活（`task_list`/`task_update` 仍可见——收活与回执是 agent 该做的）；
#: - `capital_pool_get`：本金池是 owner 的分配面，agent 看钱走 `account_query`。
OWNER_CONFIG_TOOLS: frozenset[str] = frozenset(
    {
        # 角色模板（写）
        "role_create",
        "role_update",
        "role_delete",
        "role_share",
        # 打法模板（写）
        "playbook_create",
        "playbook_update",
        "playbook_delete",
        "playbook_share",
        # 比赛
        "contest_list",
        "contest_get",
        "contest_me",
        "contest_leaderboard",
        "contest_join",
        "contest_cancel",
        "contest_withdraw",
        # 派活
        "task_assign",
        # 本金池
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
    **{name: CAP_STRATEGY_READ for name in CATALOG_READ_TOOLS},
    **{name: CAP_STRATEGY_WRITE for name in STRATEGY_WRITE_TOOLS},
    **{name: CAP_STRATEGY_CONFIG for name in OWNER_CONFIG_TOOLS},
}

#: 明确归到 `market.read` 的工具（行情/榜单/池子/新闻/股票档案）。
MARKET_READ_TOOLS: frozenset[str] = frozenset(
    {
        "quote_get",
        "depth_get",
        "speed_get",
        "sector_speed_get",
        "overseas_get",
        "kline_get",
        "minute_get",
        "pool_get",
        "dragon_tiger_get",
        "sector_flow_get",
        "news_get",
        "emotion_get",
        "limit_up_ladder_get",
        "auction_get",
        "sector_water_get",
        "stock_get",
        "ranking_get",
        "index_snapshot_get",
        "sector_board_get",
        "sector_pool_get",
        "zt_reasons_get",
        "sector_members_get",
        "seal_snapshot_get",
        # 选股结果是「读市场筛选结果」，不是写策略；研究角色也需要看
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

    `strategy.config` 是唯一「`*` 不覆盖」的能力：默认能力就是 `*`，若放通这层分层等于没有。
    判定走 `has_explicit_capability`（`*` 不算数，必须字面写着）。
    """
    if tool in ALWAYS_VISIBLE_TOOLS:
        return True
    if tool in OWNER_CONFIG_TOOLS:
        return has_explicit_capability(capabilities, CAP_STRATEGY_CONFIG)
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


def first_line(description: str | None) -> str:
    """工具描述是一段给模型看的长文本；列表里只留第一行做副标题。"""
    for line in (description or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def tool_item(tool: Any) -> dict[str, str]:
    """把一个已注册工具投影成清单项（name / 描述首行 / 能力）。"""
    return {
        "name": tool.name,
        "description": first_line(getattr(tool, "description", None)),
        "capability": capability_of(tool.name),
    }


def split_tools(
    tools: list[dict[str, str]],
    capabilities: list[str],
    trading_enabled: bool,
) -> dict[str, list[dict[str, str]]]:
    """把工具全集切成「可见 / owner 配置面未开 / 其它不可见」三栏。

    纯函数，便于单测：可见判定只走 `visible_tool_names`（与 MCP `tools/list` 同一口径），
    「为何不可见」只是给后台加的人话分类，不参与权限判断。
    """
    visible_names = set(
        visible_tool_names(
            [tool["name"] for tool in tools], capabilities, trading_enabled
        )
    )
    visible = [tool for tool in tools if tool["name"] in visible_names]
    locked = [
        tool
        for tool in tools
        if tool["name"] not in visible_names
        and tool["capability"] == CAP_STRATEGY_CONFIG
    ]
    hidden = [
        tool
        for tool in tools
        if tool["name"] not in visible_names
        and tool["capability"] != CAP_STRATEGY_CONFIG
    ]
    return {"visible": visible, "locked": locked, "hidden": hidden}


__all__ = [
    "ACCOUNT_READ_TOOLS",
    "ALWAYS_VISIBLE_TOOLS",
    "CATALOG_READ_TOOLS",
    "MARKET_READ_TOOLS",
    "OWNER_CONFIG_TOOLS",
    "STRATEGY_READ_TOOLS",
    "STRATEGY_WRITE_TOOLS",
    "TOOL_CAPABILITIES",
    "TRADING_WRITE_TOOLS",
    "capability_of",
    "first_line",
    "hidden_tool_names",
    "split_tools",
    "tool_item",
    "tool_visible",
    "visible_tool_names",
]
