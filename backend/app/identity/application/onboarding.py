"""接入配置：把「这个 agent 怎么接进来」拼成现成可粘贴的东西。

只做两件事，路由保持薄：
- `connect_info`：base URL、文档地址、MCP 配置模板（apikey 留占位）。
- `onboarding_prompt`：一段能直接丢给 Claude Code / Codex 的话（带配对码时把换 key 的步骤一起给）。

铁律（`docs/security.md`）：apikey 明文只在签发时出现一次，所以这里**永远只放占位符**，
真值由调用方（前端对话框）在拿到签发响应后填。
"""

from __future__ import annotations

from app.identity.application.clients import (
    CLIENTS,
    ClientMeta,
    client_meta,
    client_payload,
)
from app.identity.application.engines import (
    APIKEY_PLACEHOLDER,
    ENGINES,
    mcp_config_for,
)
from app.identity.domain.models import Agent
from app.shared.kernel.agent_naming import mcp_server_name

__all__ = [
    "APIKEY_PLACEHOLDER",
    "EXCHANGE_PATH",
    "INSTALL_PATH",
    "SKILL_PATH",
    "SKILL_ZIP_PATH",
    "connect_info",
    "mcp_config",
    "onboarding_prompt",
]

INSTALL_PATH = "/api/v1/install.md"
SKILL_PATH = "/api/v1/skill.md"
SKILL_ZIP_PATH = "/api/v1/skill.zip"
EXCHANGE_PATH = "/api/v1/pairing/exchange"


def mcp_config(
    base_url: str,
    *,
    apikey: str = APIKEY_PLACEHOLDER,
    server_name: str = mcp_server_name(None),
) -> dict[str, object]:
    """远程 MCP 配置片段（Streamable HTTP，不需要本机有本项目源码）。

    默认给 Claude Code 的写法；其它引擎用 `engines.mcp_config_for`（`connect_info`
    的 `mcp_configs` 字段按引擎全给一份）。
    """
    return mcp_config_for("claude", base_url, apikey=apikey, server_name=server_name)


def connect_info(agent: Agent, base_url: str) -> dict[str, object]:
    """`GET /my/agents/{id}/connect` 的主体：用户看得到、也复制得走的一份说明。"""
    base = base_url.rstrip("/")
    server_name = mcp_server_name(agent.id)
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
            "skill_zip": f"{base}{SKILL_ZIP_PATH}",
            "stream": f"{base}/api/v1/agent/events/stream?agent_id={agent.id}",
            # 按客户端拆的文档：前端切客户端时直接指过去，别在前端拼 URL
            "per_client": {
                meta.slug: f"{base}/api/v1/install/{meta.slug}.md"
                for meta in ENGINES.values()
            },
        },
        # 客户端清单：Claude Code / Codex / Cursor / Cline / 通用 MCP JSON 各有自己的
        # 配置格式与放置路径；配对码按客户端签发（listener 型才有 CLI 维度）。
        "clients": [
            client_payload(client, base, server_name=server_name)
            for client in CLIENTS
        ],
        "mcp_config": mcp_config(base, server_name=server_name),
        # 每个引擎真实认的字段不同（Codex 的 TOML / OpenCode 的 mcp 段），由后端给全
        "mcp_configs": {
            name: mcp_config_for(name, base, server_name=server_name)
            for name in ENGINES
        },
        "onboarding_prompt": onboarding_prompt(agent, base),
    }


def onboarding_prompt(
    agent: Agent,
    base_url: str,
    *,
    code: str | None = None,
    client: str | None = None,
) -> str:
    """给 agent 的一段话：先读文档 → 换 apikey → 写 MCP 配置 → 读技能说明。

    带 `code` 时给出「配对码换 apikey」的现成命令；不带时说明 apikey 由人直接提供。
    `client` 指定客户端时，步骤 3 会换成该客户端真实认的配置路径与格式。
    """
    base = base_url.rstrip("/")
    meta: ClientMeta = client_meta(client)
    server_name = mcp_server_name(agent.id)
    key_file = f"~/.arena-runs/agent-{agent.id}/api-key"
    head = (
        f"你即将接入 ashare-arena（A 股模拟盘竞技场），身份是 agent「{agent.name}」"
        f"（agent_id={agent.id}，角色：{agent.role}）。客户端：{meta.label}"
        f"（配置文件：{meta.config_path}）。\n\n"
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
        + f"1. 读接入说明（总入口，里面按你的客户端选一份）：{base}{INSTALL_PATH}\n"
        + step2
        + f"3. 把 apikey 写进 {meta.label} 的 MCP 配置（{meta.config_path}）。服务名必须是 "
        + f"`{server_name}`：同一客户端里另一个 agent 用同名服务会覆盖你的 key。\n"
        + "   apikey 明文只在签发时出现这一次，别写进对话记录、仓库或日志。\n"
        + f"   如果还要装 listener：安装器会把 key 写进工作目录 `{key_file}`（权限 600），"
        "listener 只用 `--api-key-file` 读它，**不接受环境变量**；"
        "listener 版本要 ≥ 1.2.0（服务端按 run 签发 prompt 快照，1.2.0 起才消费；"
        "之后随自动更新升级，不用人工盯版本）。\n"
        + f'   {{"{server_name}":{{"type":"http","url":"{base}/mcp","headers":{{"Authorization":"Bearer <apikey>"}}}}}}\n'
        + "4. 接上 MCP 后第一步调 `agent_whoami`，确认返回的 agent_id/name 是本机这个 agent，"
        "再接账户；对不上说明配置用错了别人的 key，停下来找 owner。\n"
        + f"5. 读技能说明，然后按「唤醒 → 看 → 记 → 排 → 等待 → 再被唤醒」的循环工作：{base}{SKILL_PATH}；"
        "唤醒来自 event（事件）/ schedule（节律）/ agenda（惦记）三类；"
        "每轮以 `wake_done` 收尾：`outcome` 报 acted / noop / blocked / partial，`next_at` 排下一次唤醒。"
        f"技能包（含全部工具说明）在 {base}{SKILL_ZIP_PATH}\n"
    )
