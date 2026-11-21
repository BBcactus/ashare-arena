"""接入配置：把「这个 agent 怎么接进来」拼成现成可粘贴的东西。

只做两件事，路由保持薄：
- `connect_info`：base URL、文档地址、MCP 配置模板（apikey 留占位）。
- `onboarding_prompt`：一段能直接丢给 Claude Code / Codex 的话（带配对码时把换 key 的步骤一起给）。

铁律（`docs/security.md`）：apikey 明文只在签发时出现一次，所以这里**永远只放占位符**，
真值由调用方（前端对话框）在拿到签发响应后填。
"""

from __future__ import annotations

from app.identity.domain.models import Agent

INSTALL_PATH = "/api/v1/install.md"
SKILL_PATH = "/api/v1/skill.md"
EXCHANGE_PATH = "/api/v1/pairing/exchange"
APIKEY_PLACEHOLDER = "<apikey>"


def mcp_config(base_url: str, *, apikey: str = APIKEY_PLACEHOLDER) -> dict[str, object]:
    """远程 MCP 配置片段（Streamable HTTP，不需要本机有本项目源码）。"""
    base = base_url.rstrip("/")
    return {
        "mcpServers": {
            "ashare-arena": {
                "type": "http",
                "url": f"{base}/mcp",
                "headers": {"Authorization": f"Bearer {apikey}"},
            }
        }
    }


def connect_info(agent: Agent, base_url: str) -> dict[str, object]:
    """`GET /my/agents/{id}/connect` 的主体：用户看得到、也复制得走的一份说明。"""
    base = base_url.rstrip("/")
    return {
        "base_url": base,
        "agent": {
            "agent_id": agent.id,
            "name": agent.name,
            "role": agent.role,
            "status": agent.status.value,
            "memory_namespace": agent.memory_namespace,
        },
        "urls": {
            "install_md": f"{base}{INSTALL_PATH}",
            "skill_md": f"{base}{SKILL_PATH}",
            "stream": f"{base}/api/v1/agent/events/stream?agent_id={agent.id}",
        },
        "mcp_config": mcp_config(base),
        "onboarding_prompt": onboarding_prompt(agent, base),
    }


def onboarding_prompt(agent: Agent, base_url: str, *, code: str | None = None) -> str:
    """给 agent 的一段话：先读文档 → 换 apikey → 写 MCP 配置 → 读技能说明。

    带 `code` 时给出「配对码换 apikey」的现成命令；不带时说明 apikey 由人直接提供。
    """
    base = base_url.rstrip("/")
    head = (
        f"你即将接入 ashare-arena（A 股模拟盘竞技场），身份是 agent「{agent.name}」"
        f"（agent_id={agent.id}，打法：{agent.role}）。\n\n"
    )
    if code:
        step2 = (
            "2. 用下面的**一次性配对码**换 apikey（24h 有效，换到即失效，明文只出现一次，"
            "丢了只能重新生成）：\n"
            "   curl -s -X POST " + base + EXCHANGE_PATH + " \\\n"
            "     -H 'content-type: application/json' \\\n"
            f'     -d \'{{"code":"{code}"}}\'\n'
        )
    else:
        step2 = "2. 人会把 apikey 直接给你（格式 `zt_...`），别把它写进对话记录或仓库。\n"
    return (
        head
        + f"1. 读接入说明：{base}{INSTALL_PATH}\n"
        + step2
        + "3. 把 apikey 写进本机 MCP 配置（远程 HTTP，无需本机源码）：\n"
        + f'   {{"type":"http","url":"{base}/mcp","headers":{{"Authorization":"Bearer <apikey>"}}}}\n'
        + "4. 接上 MCP 后第一步调 `agent_whoami`，确认返回的 agent_id/name 是本机这个 agent，"
        "再接账户；对不上说明配置用错了别人的 key，停下来找 owner。\n"
        + f"5. 读技能说明，然后按「看 → 记 → 排 → 收尾」的循环工作：{base}{SKILL_PATH}\n"
    )
