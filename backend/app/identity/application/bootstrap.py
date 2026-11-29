"""`GET /api/v1/agent/bootstrap` 的用例：agent 一启动就能对齐「该跑哪一版、挂哪些 MCP」。

为什么要有这个接口：listener 装好之后，服务端又会改 skill 文档、工具说明、MCP 挂载方式，
但机器上那份 `~/.claude/skills/ashare-arena/` 是安装当天解压的，**没人告诉它该刷新**。
以前只能靠人重装或翻文档；现在 listener 启动与每 6 小时读一次这里，比对 `skill_version`
就能自己对齐（见 `app/agent/listener/skill_sync.py`）。

设计取舍：
- **只下发「是什么」，不下发凭据**。`mcp_servers` 里的 header 是占位说明（`<本机凭据>`），
  真 key 由 listener 从本机凭据文件读、按同一份 `arena_mcp_servers()` 拼装——服务端从不
  回传明文 key（`docs/security.md`）。
- **名字以代码为唯一真源**：MCP 名字取 `arena_mcp_servers()` 的输出，撞名规则取
  `mcp_names.RENAME_SUFFIX`，这里不手抄字面量。
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from app.identity.application.skill_package import build_skill_manifest
from app.shared.kernel.agent_naming import mcp_server_name

__all__ = ["build_bootstrap"]

#: 给 agent 看的凭据说明：**不出现任何真实 key**，只说「去哪拿、怎么带」。
CREDENTIAL_HINT = (
    "key 由 listener 用本机凭据带入（Authorization: Bearer <agent key> 或 X-API-Key），"
    "本接口与日志都不回传明文 key"
)


def build_bootstrap(base_url: str, agent_id: str | UUID | None = None) -> dict[str, Any]:
    """组装 agent 启动自检包。`base_url` 是客户端可达的对外地址。"""
    from app.agent.listener import CAPABILITIES
    from app.agent.listener import __version__ as listener_version
    from app.agent.listener.acp.mcp_names import BASE_MCP_NAME, RENAME_SUFFIX
    from app.agent.listener.acp.transport import arena_mcp_servers

    base = base_url.rstrip("/")
    manifest = build_skill_manifest(base)
    # 占位值而不是空串：空串会让 `arena_mcp_servers` 少掉 Authorization 头，
    # 下发的形状就和真实挂载不一致了（agent 照着抄会漏头）。
    name = mcp_server_name(agent_id) if agent_id else BASE_MCP_NAME
    servers = arena_mcp_servers(base, api_key="<本机凭据>", session_id="<会话 ID>", name=name)
    mcp_servers = [
        {
            "name": item["name"],
            "url": item["url"],
            "headers_hint": [
                f"{header['name']}: {header['value']}" for header in item.get("headers", [])
            ],
        }
        for item in servers
    ]
    return {
        "listener_version": listener_version,
        "capabilities": list(CAPABILITIES),
        # 技能包：版本 + 包哈希 + 两个地址；listener 只比对版本，下载后校验 sha256。
        "skill_version": manifest["version"],
        "skill_zip_sha256": manifest["zip_sha256"],
        "skill_size": manifest["size"],
        "skill_manifest_url": f"{base}/api/v1/skill/manifest",
        "skill_zip_url": f"{base}/api/v1/skill.zip",
        # MCP：名字/URL/头与传输层实际下发的一致；凭据是占位说明。
        "mcp_servers": mcp_servers,
        "mcp_rename_rule": (
            f"客户端已有同名 MCP 时，listener 改名避让为 {name}{RENAME_SUFFIX}"
        ),
        "transport_hint": (
            "claude：listener 每轮经 ACP `session/new` 的 `mcpServers` 注入，不用写配置；"
            f"codex：可写 `~/.codex/config.toml` 的 `[mcp_servers.{name}]`，"
            "撞名时 listener 自动改名，别手工删别人的配置"
        ),
        "docs": {
            "install": f"{base}/api/v1/install.md",
            "acp": f"{base}/api/v1/install/claude.md",
        },
        "credential_hint": CREDENTIAL_HINT,
    }
