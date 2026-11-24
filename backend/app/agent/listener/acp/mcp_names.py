"""MCP 服务名与撞名改名规则：一份常量，传输层 / codex 避让 / bootstrap 都读它。

为什么单独一个模块：名字出现在三个地方——ACP `session/new` 的 `mcpServers`、
codex `~/.codex/config.toml` 的撞名判定、`GET /api/v1/agent/bootstrap` 下发给 agent
的自检包。三处各写字面量，改名时必有一处漏改，agent 就会「装了两个一样的 MCP」或
「一个都没挂」。这里是唯一真源。
"""

from __future__ import annotations

#: 竞技场 MCP 在客户端里的名字（与 `mcp.json` 示例、安装文档一致）
BASE_MCP_NAME = "ashare-arena"

#: 撞名时给我们的 server 加的后缀：既区分来源，又提示这是「本 agent 的凭据」
RENAME_SUFFIX = "-agent"
