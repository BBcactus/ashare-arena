"""跨 agent 只读访问范围（S6）。

owner 2026-12-06 拍板：所有 MCP 工具对所有 agent 可见；**跨 agent 数据访问 = 同 owner
下互相只读**，不能跨 owner。

`scope` 只出现在**读用例**的账户解析里：

- `self`（默认）：只认本 agent 自己的绑定，行为与 S6 之前完全一致；
- `owner`：额外放行「同一个 `owner_user_id` 名下其他 agent」绑定的账户，命中时落
  `account.cross_agent_read` 审计。

写路径（下单 / 撤单 / 转账 / 调仓）只调 `orders.resolve_account`，**不认 scope**——
`scope=owner` 永远不会有任何写操作。
"""
from __future__ import annotations

from typing import Literal

ReadScope = Literal["self", "owner"]

#: 默认口径：只读本 agent 绑定的账户。
READ_SCOPE_SELF: ReadScope = "self"
#: 同 owner 下跨 agent 只读。
READ_SCOPE_OWNER: ReadScope = "owner"
