"""MCP 工具清单投影（工具全放开 item 436 · S1）。

角色能力不再决定「看得见哪些工具」：所有已注册工具对所有 agent 可见，`tools/list`
直通、admin / 用户作用域的工具清单也返回全量。真正的边界只剩两道**代码闸门**：

- 角色闸门：非交易角色不能开仓（`trading/application/orders.py` 的
  `role.trading_disabled`，判据仍走 `shared.kernel.capabilities.can_trade`）；
- 账户归属：带 agent 身份只能操作自己绑定的账户（`can_access_account`）。

`capabilities` 字段本身保留（闸门还要用），删掉的只是「工具 → 能力 → 可见性」这层
映射。本模块只留给 prompt 与前端展示用的 `tool_item` 投影。
"""
from __future__ import annotations

from typing import Any


def first_line(description: str | None) -> str:
    """工具描述是一段给模型看的长文本；列表里只留第一行做副标题。"""
    for line in (description or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def tool_item(tool: Any) -> dict[str, str]:
    """把一个已注册工具投影成清单项（name / 描述首行 / capability）。

    `capability` 固定为空串：字段仍在 admin / 用户作用域工具清单的返回形状里（前端旧
    版本按它渲染徽章），但工具到能力的映射已随可见性分层一起下线，不再有值。
    """
    return {
        "name": tool.name,
        "description": first_line(getattr(tool, "description", None)),
        "capability": "",
    }


__all__ = ["first_line", "tool_item"]
