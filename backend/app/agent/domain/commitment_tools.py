"""承诺可引用的只读工具（零 IO；授权事实由调用方注入）。

承诺里的 `required_tools` 不是「agent 说它会跑什么」，而是绑定到一次执行的**工具名
引用**。这里只回答「这个名字是否属于已登记只读工具」，**不执行任何东西**：

- 平台内置只读 MCP 工具：显式白名单（不按 `*_get` 命名猜，也没有写工具混进来）；
- agent 自建工具：必须由 owner 在 `agent_readonly_tool` 显式登记且未撤销。登记只存
  **名字 + 展示名**，不存命令、脚本或 URL——聊天 / 记忆文件 / 摘要里的任意命令都不会
  因为登记变成可执行脚本，执行仍走 listener 自己的 MCP 配置。

名字口径与 listener 一致：`mcp__server__emotion_get` → `emotion_get`
（`backend/app/agent/listener/runner.py:normalize_tool_name`）。
"""
from __future__ import annotations

from collections.abc import Collection, Iterable

#: 平台内置、只读、可在承诺里引用的 MCP 工具。新增条目前先确认工具本身无写副作用。
READ_ONLY_MCP_TOOLS: frozenset[str] = frozenset(
    {
        "account_query",
        "agent_whoami",
        "agenda_list",
        "auction_get",
        "auction_process_get",
        "calendar_get",
        "candidate_get",
        "capital_pool_get",
        "contest_get",
        "contest_leaderboard",
        "contest_list",
        "contest_me",
        "depth_get",
        "desk_get",
        "dragon_tiger_get",
        "emotion_get",
        "event_list",
        "index_snapshot_get",
        "kline_get",
        "ledger_get",
        "limit_up_ladder_get",
        "memory_search",
        "minute_get",
        "news_get",
        "note_list",
        "order_query",
        "output_list",
        "output_read",
        "overseas_get",
        "plan_list",
        "playbook_get",
        "playbook_list",
        "pool_get",
        "position_query",
        "quote_get",
        "ranking_get",
        "relative_strength_get",
        "risk_get",
        "role_get",
        "role_list",
        "screen_explain",
        "screen_fields",
        "screen_query",
        "seal_snapshot_get",
        "sector_board_get",
        "sector_flow_get",
        "sector_flow_history_get",
        "sector_members_get",
        "sector_pool_get",
        "sector_profile_get",
        "sector_speed_get",
        "sector_water_get",
        "speed_get",
        "stock_get",
        "subscribe_list",
        "task_list",
        "watchlist_get",
        "zt_reasons_get",
    }
)


def authorized_read_only_tools(grants: Iterable[str] = ()) -> frozenset[str]:
    """内置只读工具 ∪ 该 agent 已授权登记的自建工具名。"""
    return READ_ONLY_MCP_TOOLS | {name for name in grants if name.strip()}


def unauthorized_tool_names(
    names: Collection[str], authorized: Collection[str]
) -> tuple[str, ...]:
    """不在授权集合里的名字（保序去重）；空名字也算未授权。"""
    allowed = set(authorized)
    return tuple(name for name in dict.fromkeys(names) if name not in allowed)
