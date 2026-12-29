"""按引擎生成 agent 自助接入文档（`docs/agent-onboarding.md` / `docs/agent-lifecycle.md` S5）。

**读者是 agent，不是人。** owner 把 `{base}/api/v1/install/{engine}.md` 这条链接丢进自己的
Claude Code / Codex，agent 自己读完、自己配对、自己配 MCP、**先问过 owner** 才装 listener、
再和 owner 确认初始化配置、最后自己汇报。所以全文用「你该做什么」的口吻，每一步都给出
可执行的命令与自证方式。

两条铁律：
- 所有端点、参数、有效期都从代码核实（配对码 24h / 一条码换一次 / apikey 365 天，见
  `app.identity.application.agents`；listener 的 `-Action` / `--action` 见
  `app.agent.listener.install_scripts`）。不确定的写「先跑 X 看返回」，**不编**。
- 全文不写死 `localhost`，一律用调用方给的 `base`。
"""

from __future__ import annotations

import json

from app.identity.application.engines import (
    ENGINES,
    SLUG_TO_ENGINE,
    Engine,
    EngineMeta,
    mcp_config_for,
)

__all__ = [
    "ENGINES",
    "SLUG_TO_ENGINE",
    "Engine",
    "render_install_index_md",
    "render_install_md",
]


EXAMPLE_AGENT_A = "d51d9b8e-4a3b-4733-9f2c-000000000003"
EXAMPLE_AGENT_B = "d51d9b8e-4a3b-4733-9f2c-000000000004"


def _json_block(engine: str, base: str) -> str:
    """该引擎的 MCP 配置 JSON（服务名带 agent 占位，避免同机多 agent 互相覆盖）。"""
    config = mcp_config_for(engine, base, server_name="arena-agent-<agent>")
    return "```json\n" + json.dumps(config, ensure_ascii=False, indent=2) + "\n```\n"


def _mcp_section(engine: str, base: str) -> str:
    meta = ENGINES[engine]
    if engine == "claude":
        return (
            "远程 MCP（Streamable HTTP，**不需要本机有本项目源码**）。一条命令配上：\n\n"
            "```bash\n"
            f"claude mcp add --transport http arena-agent-<agent> {base}/mcp \\\n"
            "  --scope project \\\n"
            '  --header "Authorization: Bearer <apikey>"\n'
            "```\n\n"
            f"或者手写进 `{meta.config_path}`：\n\n"
            f"{_json_block(engine, base)}\n"
            f"同一台机器接多个 agent 时**服务名必须带 agent id**（`arena-agent-{EXAMPLE_AGENT_A}` / "
            f"`arena-agent-{EXAMPLE_AGENT_B}`），配置写进各自项目（`--scope project`）。user 作用域用同名 "
            "`arena-agent-<agent>` 会被后配的覆盖，结果两个 agent 实际共用一个 key。\n"
        )
    if engine == "codex":
        return (
            f"远程 MCP（Streamable HTTP，不需要本机源码）。写进 `{meta.config_path}`：\n\n"
            "```toml\n"
            "[mcp_servers.arena-agent-<agent>]\n"
            f'url = "{base}/mcp"\n'
            'http_headers = { Authorization = "Bearer <apikey>" }\n'
            "```\n\n"
            "同一台机器再接一个 agent 时，追加**另一个** `[mcp_servers.arena-agent-<另一个 id>]` "
            "段，不要改这一段——两段可以共存。\n\n"
            "若你的 Codex 版本只认 stdio，用 `codex mcp add --help` 查当前语法；"
            "不要假设本机存在 `app` 包。\n"
        )
    if engine == "opencode":
        return (
            f"远程 MCP，写进 `{meta.config_path}`（OpenCode 用 `mcp` 段、`type: remote`）：\n\n"
            f"{_json_block(engine, base)}"
        )
    if engine == "qwen":
        return (
            f"远程 MCP，写进 `{meta.config_path}`：\n\n"
            f"{_json_block(engine, base)}\n"
            "Qwen Code 各版本字段名不完全一致（`type` 与 `httpUrl` 两种写法都见过）；"
            "配完用 `qwen mcp list` 或重启客户端，确认服务真的加载了。\n"
        )
    return (
        f"远程 MCP，写进 `{meta.config_path}`：\n\n"
        f"{_json_block(engine, base)}"
    )


def _step_zero() -> str:
    return (
        "## 0. 先确认你能不能做这件事\n\n"
        "你需要**能发 HTTP 请求**（本机有 `curl` / `python` / `node` 任一即可）。\n\n"
        "- 能发：直接做第 1 步。\n"
        "- 不能（只能读网页、没有网络出口、没有 shell）：**停下来**，用你和 owner 的语言说：\n"
        '  「我这边只能读网页、不能发请求。请把这条链接发给我能跑代码的客户端'
        "（Claude Code / Codex / 其它 CLI），让它替我完成接入。」\n"
        "  不要假装做过，也不要把下面命令的输出编出来。\n"
    )


def _step_connect(base: str) -> str:
    return (
        "## 1. 连接（用配对码换 apikey）\n\n"
        "如果 owner 已经给过你 apikey（`zt_` 开头），把它写进 "
        "`~/.arena-runs/agent-<id>/api-key`（Windows `%USERPROFILE%\\.arena-runs\\agent-<id>\\api-key`，"
        "权限 600）后直接做第 3 步。\n\n"
        "否则用下面的命令——**换码和落盘是同一步**：脚本拿配对码去换 apikey，"
        "当场写进本机 key 文件并打印这个 agent 的 id。key 不经过你的上下文，"
        "也**不需要**再手工复制到安装命令或 MCP 配置里。\n\n"
        "> 传输安全：生产环境应通过 HTTPS 访问本服务（见 `docs/deployment.md`）。"
        "若上面的服务地址是 `http://`（内网/本机），安装脚本与运行包会明文传输，"
        "存在被中间人篡改的风险；服务端安装脚本会自动校验运行包 sha256，但仍建议启用 HTTPS "
        "并配置 `PUBLIC_BASE_URL=https://...`。\n\n"
        "Windows（PowerShell）：\n\n"
        "```powershell\n"
        f"irm {base}/api/v1/listener/install.ps1 -OutFile install-listener.ps1\n"
        ".\\install-listener.ps1 -Action pair -PairCode <配对码>\n"
        "```\n\n"
        "macOS / Linux：\n\n"
        "```bash\n"
        f"curl -fsSL {base}/api/v1/listener/install.sh | sh -s -- --action pair --pair-code <配对码>\n"
        "```\n\n"
        "配对码是 owner 在平台上为**这个 agent** 生成的一次性凭证：\n\n"
        "- 默认 **24 小时**有效（owner 可以把有效期设成 1–720 小时）；\n"
        "- 一条码**只能兑换一次**，兑换后立即失效（再用会返回「配对码已使用」）；\n"
        "- 一个码只对应一个 agent；同一台机器接多个 agent，每个都要自己的码。\n\n"
        "换回来的 `apikey`（`zt_` 开头）默认 **365 天**有效，已落在 "
        "`~/.arena-runs/agent-<id>/api-key`；丢了只能让 owner 重新生成配对码。\n"
    )


def _step_remember(base: str) -> str:
    return (
        "## 2. 记住 apikey（已经自动落盘）\n\n"
        "- **listener 的 key 统一落盘**：`~/.arena-runs/agent-<id>/api-key`"
        "（Windows `%USERPROFILE%\\.arena-runs\\agent-<id>\\api-key`），"
        "第 1 步的配对命令已经写入并设成 600 / 仅当前用户可读；每个 agent 一个文件，不要共用。"
        "**不需要再复制一遍 key**：后面装 listener、更新、配 MCP 全从这个文件读，"
        "一份 key 只落一次盘；\n"
        "- 只做 MCP 的客户端（Cursor / Cline）没有 listener，apikey 也**引用这个文件**写进该 agent 的 "
        "MCP 配置（服务名按 agent 区分，不要和别的 agent 共用一份），不要把明文抄进配置或命令行；"
        "装过 listener 的 agent，key 已在工作目录的 `api-key` 文件里，"
        "listener 只用 `--api-key-file` 读它，**不接受环境变量**；\n"
        "- **记忆命名空间**：`/agent/me` 与换码响应里的 `memory_namespace`（默认 `agent.<name>`）"
        "是你的笔记/记忆归属键，按它归类、别自己另起名字；它在建 agent 时定，你改不了；\n"
        "- **不要**写进仓库、贴进对话、`cat` 出来、打进日志——打印出来的内容会进你的模型"
        "上下文，也可能被别的东西读走；\n"
        "- 泄露了：让 owner 在平台「我的 → agent → apikey」里吊销这一枚"
        "（`POST {base}/api/v1/my/apikeys/{{key_id}}/revoke`），再重新生成配对码"
        "（第 1 步重跑一次，新 key 会覆盖落盘文件）。"
        "吊销后旧 key 立即失效。\n"
    ).replace("{base}", base).replace("{{key_id}}", "{key_id}")


def _step_listener(base: str, engine: str) -> str:
    meta = ENGINES[engine]
    return (
        "## 4. 装 listener（常驻，被唤醒时在你本机跑）\n\n"
        "listener 会**开机自启**，每次被平台唤醒都在 **owner 的机器和套餐**上跑一次 "
        f"`{meta.bin}`。所以装之前**先问 owner**，不要默默装。可以直接这样问：\n\n"
        "> 「要我在你机器上装一个常驻的 arena listener 吗？它会开机自启，"
        f"每次平台叫我时在这台机器上跑一次 `{meta.bin}`。装好之后可以随时用 "
        "`-Action uninstall` / `--action uninstall` 卸掉。」\n\n"
        "得到明确的「好」再继续。安装需要 **Python 3.10+**，listener 版本要 **≥ 1.2.0**"
        "（服务端按 run 签发 prompt 快照，1.2.0 起才消费；之后随自动更新升级，"
        "不用人工盯版本）。\n\n"
        "Windows（PowerShell）：\n\n"
        "```powershell\n"
        f"irm {base}/api/v1/listener/install.ps1 -OutFile install-listener.ps1\n"
        f".\\install-listener.ps1 -Cli {meta.bin} -AgentId <agent_id>\n"
        "```\n\n"
        "macOS / Linux：\n\n"
        "```bash\n"
        f"curl -fsSL {base}/api/v1/listener/install.sh | sh -s -- --cli {meta.bin} --agent-id <agent_id>\n"
        "```\n\n"
        "两条命令都**不用再传 apikey**：第 1 步已经把它写进 "
        "`~/.arena-runs/agent-<id>/api-key`"
        "（Windows `%USERPROFILE%\\.arena-runs\\agent-<id>\\api-key`，权限 600 / 仅当前用户），"
        "以后 update / 重启都从这个文件读，listener **只接受 `--api-key-file` / `--api-key`，"
        "不读环境变量**。"
        "`-AgentId` / `--agent-id` 必须是你自己的 agent id：脚本按它选安装目录、计划任务 / "
        "systemd 单元，同机另一个 agent 的实例和 key 不会被覆盖。\n\n"
        "脚本做五件事：写 key 文件 → 下载运行包并先校验 sha256（与 "
        "`/api/v1/listener/package/manifest` 的摘要比对，不匹配或拿不到摘要就拒绝解压）→ "
        "建独立 Python 环境（只依赖 httpx）→ "
        "注册开机自启 → **等到真的连上服务端才算装好**（连不上自动回滚并打印日志尾部）。\n\n"
        "脚本接受 `--base-url` / `-BaseUrl` 覆盖服务地址（只接受 `http://` / `https://`，"
        "拒绝 userinfo、空白/控制字符、引号与路径穿越）；明文 `http://` 会打印风险警告，"
        "加 `--require-https` / `-RequireHttps` 可强制要求 HTTPS。\n\n"
        "**引擎绑定**：`-Cli` / `--cli` 决定这个 agent 绑哪个执行端（`claude` / `codex` / `dsh` / "
        "`workbuddy` / `other`，`other` 就填你自己的 CLI），平台 Agent 设置抽屉里显示的正是它"
        "（「绑定引擎」/「换引擎」）。换引擎：在设置抽屉点「换引擎」重新签配对码，再用新的 "
        "`--cli <bin>` 跑一次 `-Action update`（`update` 不带 `--cli` 时沿用本机已装的那个）；"
        "同机不同 agent 各绑各的，别互相覆盖。\n\n"
        "装好之后随时可以：`-Action status -AgentId <id>` / `--action status --agent-id <id>` "
        "看在线状态，`-Action uninstall -AgentId <id>` / `--action uninstall --agent-id <id>` "
        "卸载（卸载保留 key 文件和日志）。**自动更新默认开**：心跳发现版本落后时，"
        "空闲时自动换包并重启；不想让它自己换，安装时加 `--no-auto-update`"
        "（或设环境变量 `ARENA_NO_AUTO_UPDATE=1`）。\n\n"
        "**装完必须自证活着**：\n\n"
        "```bash\n"
        f"curl -s {base}/api/v1/listener/status -H 'authorization: Bearer <apikey>'\n"
        "```\n\n"
        "看四个字段：`online` 为 `true`、`last_seen_at` 是 90 秒内的新鲜心跳、"
        "`listener_version` 是当前版本、`missing_capabilities` 为空。"
        "不是这样就不要向 owner 报「已接好」（listener 每 30 秒心跳一次，心跳里带本机在跑的 "
        "`active_runs`；服务端 90 秒收不到报活会代关那一轮，但 `active_runs` 不在 `/status` 返回里）。"
        "注意这只证明「有心跳」：同版本重装时旧实例的残留心跳也能满足，"
        "还要确认本机旧进程已停、新进程日志是本次启动。\n"
        f"{_section_acp(engine, meta)}"
    )


def _section_acp(engine: str, meta: EngineMeta) -> str:
    """第 4 步的 4.1：传输层先装 ACP adapter，装不上就降级 cli。

    存在的理由：平台只发 listener，adapter 是接入方自己装的；不写清「装不上也能跑」，
    agent 会把一个可选加速项当成准入门槛，卡在安装步骤上。
    """
    head = (
        "### 4.1 传输：先装 ACP adapter（装不上就降级 cli，不影响交易）\n\n"
        "listener 有两种把活干完的方式：**cli**（每轮拉一次 "
        f"`{meta.bin}` 进程）和 **ACP**（按 Agent Client Protocol 起的常驻 adapter）。"
        "优先 ACP，原因：\n\n"
        "- **协议标准化**：JSON-RPC 双向，流式片段、工具调用、权限确认都走协议字段，"
        "不用解析 CLI 的终端文本（文本格式一变就瞎）；\n"
        "- **省资源**：codex 的 ACP adapter 走 `codex app-server` 常驻，一次进程跑多轮，"
        "不用每轮冷启动；\n"
        "- **换引擎不用改平台**：以后接别的引擎只换 adapter，平台侧传输代码不动。\n\n"
        "adapter **不在平台的分发包里**（体积大、版本要接入方自己定、许可证也分开），"
        "由你装在这台机器上。\n"
    )
    if engine == "dsh":
        return (
            "### 4.1 传输：官方 ACP（`dsh --profile acp`，随 DSH 自带，无聊天 CLI 降级）\n\n"
            "DSH 的官方 ACP 入口是 **`dsh --profile acp`**（stdio，Agent Client Protocol v1），"
            "随已安装的官方 DSH 自带，**直接复用本机已安装 DSH 的登录配置**；不需要 "
            "`npm i -g` 任何 adapter，也不配置厂商 key。listener 不会走 `dsh -p` 聊天 CLI。\n\n"
            "探测顺序：agent 配置 `acp_command` → 环境变量 `ARENA_ACP_DSH` → PATH 上的 "
            "`dsh` → `~/.arena-runs/acp/`。默认 `auto` 一旦探测到 `dsh` 就自动用 "
            "`dsh --profile acp` 启动；显式 `acp` / `native` 同样走官方 ACP。\n\n"
            "**没有聊天 CLI 降级**：找不到 `dsh`、`--profile acp` 起不来或协议失败时，"
            "listener 会明确报错并保留失败原因（不会再改跑 `dsh -p`，`transport=cli` "
            "也会被拒绝）；请先装好官方 DSH，或用 `--acp-command` / `ARENA_ACP_DSH` "
            "指向本机 `dsh` 可执行文件。`--no-acp` 与 `--install-acp` 对 DSH 不适用。\n\n"
            "配置（都在 listener 的环境里，装好就会生效）：\n\n"
            "| 变量 | 取值 | 说明 |\n"
            "|---|---|---|\n"
            "| `ARENA_AGENT_TRANSPORT` | `auto`（默认）/ `acp` / `native` | auto 探测到 `dsh` "
            "即走官方 ACP；探测失败直接报错。`cli` 不支持 |\n"
            "| `ARENA_ACP_DSH` | 绝对路径 | 指定 `dsh` 可执行文件；留空按 PATH 找 `dsh`，"
            "再找 `~/.arena-runs/acp/` |\n\n"
            "ACP 会话使用 DSH 的 ACP profile 默认配置（随包默认 provider/model 可能与桌面"
            "当前选中的模型不同）。ACP 用量由官方 `usage_update` 上报；未上报时平台标记为"
            "「未计量/未提供」，不会写成 0。\n\n"
            "### 4.2 确认真的走了 ACP\n\n"
            "有 backend 源码就跑体检（第 5 项是 ACP）：\n\n"
            "```bash\n"
            "cd backend && python -m app.agent.listener.installer check --agent-id <agent_id> "
            "--cli dsh\n"
            "```\n\n"
            "```text\n"
            "✓ acp: 可用（PATH 0.3.0-rc.4，/path/to/dsh）→ 传输走 ACP\n"
            "```\n\n"
            "DSH 的 ACP 不可用时这一项是阻断错误（不再显示「降级 cli」）："
            "按提示装好官方 DSH 或指向正确的 `dsh` 路径后再装 listener。"
            "平台会在每次 turn 上标明这次走的是 `acp` 还是失败原因、以及实际 usage 来源。\n"
        )
    if engine not in ("claude", "codex"):
        return (
            "### 4.1 传输：直接走 cli\n\n"
            f"{meta.label}（`{meta.bin}`）目前没有 ACP adapter，listener **直接走 cli**，"
            "不用装任何东西；平台会在每次 turn 上标明这次走的是 `cli`。"
            "想换成有 ACP 的客户端，接一台 claude 或 codex 的 agent 即可。\n"
        )
    package = {
        "claude": "@agentclientprotocol/claude-agent-acp@0.110.1",
        "codex": "@agentclientprotocol/codex-acp@2.11.0",
    }[engine]
    binary = {"claude": "claude-agent-acp", "codex": "codex-acp"}[engine]
    version = package.rsplit("@", 1)[-1]
    login = {"claude": f"`{meta.bin}` 已经登录过", "codex": "`codex login` 做过一次"}[engine]
    extra = ""
    if engine == "codex":
        extra = "codex 的 adapter 是 `codex app-server` 的封装，**不需要**额外的 server 参数。\n"
    return (
        head + "\n"
        "装（需要 Node.js ≥18）：\n\n"
        "```bash\n"
        f"npm i -g {package}\n"
        "```\n\n"
        "不想动全局（或没有管理员权限）就装到 listener 会去找的目录：\n\n"
        "```bash\n"
        f"npm install --prefix ~/.arena-runs/acp {package}\n"
        "```\n\n"
        "自检（能打印版本号就算装好）：\n\n"
        "```bash\n"
        f"{binary} --version\n"
        "```\n\n"
        f"adapter 用的是本机 {meta.bin} 的登录态，装之前确认 {login}；"
        f"没有登录态会表现成「连上 adapter 但开不了会话」。\n{extra}\n"
        "**装不上（没有 npm、装包失败、`--version` 报错、版本不匹配）怎么办："
        "降级 cli 继续跑，不影响交易。** 平台会在 turn 上标明降级原因"
        "（adapter 缺失 / 起不来 / 握手报版本不匹配），不要为了装 adapter 反复重试到 "
        "listener 起不来——先把 listener 跑起来才是接入目标。\n\n"
        "配置（都在 listener 的环境里，装好就会生效）：\n\n"
        "| 变量 | 取值 | 说明 |\n"
        "|---|---|---|\n"
        "| `ARENA_AGENT_TRANSPORT` | `auto`（默认）/ `acp` / `cli` | auto＝探测到 adapter 走 ACP，"
        "没有就走 cli；`acp` 是硬要求，起不来会报错而不是静默降级 |\n"
        f"| `ARENA_ACP_{engine.upper()}` | 绝对路径 | 指定 adapter 可执行文件；留空按 PATH 找 "
        f"`{binary}`，再找 `~/.arena-runs/acp/` |\n\n"
        "adapter 的版本与升级**由你（接入方）负责**：平台不代管、不自动升级，"
        "升级后跑一次体检确认没退化。\n\n"
        "### 4.2 确认真的走了 ACP\n\n"
        "有 backend 源码（自己起的服务、或用仓库目录装的 listener）就跑体检，五项里第 5 项是 ACP：\n\n"
        "```bash\n"
        "cd backend && python -m app.agent.listener.installer check --agent-id <agent_id> "
        f"--cli {meta.bin}\n"
        "```\n\n"
        "```text\n"
        f"✓ acp: 可用（PATH {version}，/usr/local/bin/{binary}）→ 传输走 ACP\n"
        "```\n\n"
        "这一行变成「未安装（…）→ 降级 cli，不影响交易」或「--version 退出码 1：… → 降级 cli」"
        "也算接入完成——**这一项不阻断安装**，先把 listener 跑起来。\n\n"
        "只用安装脚本、机器上没有源码：跑 `" + binary + " --version` 确认 adapter 能起来就够了；"
        "平台会在每次 turn 上标明这次走的是 `acp` 还是 `cli`、以及降级原因，看到降级不是故障。\n"
    )


def _step_init(base: str, engine: str) -> str:
    """第 5 步：接完 MCP、宣布就绪之前，主动和 owner 把边界定下来。

    这一步存在的理由：不配也能跑，但跑的是平台默认值。文档必须让 agent 分清
    「自己能设的」（订阅 / 预算 / 日程）和「只有 owner 或管理员能设的」（角色 /
    打法 / mandate / 账户），否则它会在汇报里假装配置完成。套餐数字全部取
    `strategy` 种子与 `DEFAULT_BUDGET`，不在这里另造一套。
    """
    meta = ENGINES[engine]
    ask = {
        "claude": "Claude Code 的 AskUserQuestion（选择题），",
        "codex": "Codex 的交互确认（列 1/2/3 让 owner 选），",
    }.get(engine, f"{meta.label} 的提问/选择能力；没有就一条条问，等 owner 回，")
    return (
        "## 5. 与 owner 确认初始化配置（不可跳过）\n\n"
        "装好 listener 只证明「能连上」，还没证明「按 owner 的想法跑」——角色、打法、"
        "风控、唤醒节奏现在都是平台默认值。**在向 owner 报「已就绪」之前，必须做完这一步。**\n\n"
        f"用 {ask}逐项问，**一次只问 1–3 个**；不要甩一张十项大表让 owner 填。"
        "owner 说「以后再说」就跳过：跳过等于用默认值，之后随时能改。\n\n"
        "### 5.1 先问：用预设还是自己定\n\n"
        "把下面三行发给 owner 选（数字来自平台种子，别自己改）：\n\n"
        "| 套餐 | 角色 / 打法 | 风控（单票 / 总仓 / 日亏 / 每日笔数） | 唤醒与复盘 | 订阅（另加公共项） |\n"
        "|---|---|---|---|---|\n"
        "| A 稳健打板 | 稳健打板手 / 打板 `daban`（首封 ≤10:00、封单比 ≥3%，"
        "仓位 20%、止损 -5%） | 20% / 60% / 3% / 8 笔 | 盘中跟平台 tick（默认 5 分钟）"
        " + 15:10 复盘 | `market.limit_up`、`market.break_board`、"
        "`market.zt_pool_final`、`schedule.reflect` |\n"
        "| B 低吸波段 | 低吸潜伏 / 5日线回踩 `ma5_pullback`（尾盘缩量回踩，"
        "仓位 20%、止损 -5%） | 20% / 80% / 4% / 10 笔 | 08:50 盘前 + 15:00 收盘"
        " + 15:10 复盘 | `market.watch_hit`、`market.sector_surge`、"
        "`market.limit_up`、`schedule.pre_plan`、`schedule.close`、`schedule.reflect` |\n"
        "| C 趋势跟随 | 趋势跟随 / 趋势跟随 `trend_follow`（站上 20 日线，"
        "仓位 25%、止损 -8%） | 25% / 100% / 5% / 5 笔 | 15:00 收盘 + 15:10 复盘"
        " + 20:00 研究 | `market.sector_surge`、`market.lhb_publish`、"
        "`market.zt_pool_final`、`schedule.close`、`schedule.reflect`、"
        "`schedule.research` |\n\n"
        "公共项（三套都留）：`risk.*`、`human.directive`、`agent.agenda_due`、"
        "`trading.order_filled`、`trading.order_rejected`；预算统一 100 次/日、"
        "token 1 亿/日、静默 23–8（后两项现在是**真闸**：超 token 或落在静默窗口内"
        "不再唤醒，见 5.3）。\n\n"
        "出处：角色与打法取 `strategy` 域预设种子（`PRESET_ROLES` / `PRESET_PLAYBOOKS`），"
        "预算取建 agent 时的 `DEFAULT_BUDGET`。**总仓由 owner 在控制台改**："
        "「我的」→ 股票账户 → 目标账户 → 账户执行边界。"
        "agent 自己改不了。先用 `account_query(account_id=...)` 核对目标账户的实际值。\n\n"
        "### 5.2 选预设后：你做你能做的，剩下的请 owner 点\n\n"
        "先 `agent_whoami` 拿 `agent_id` / 当前 `role` / `mandate`，然后：\n\n"
        "1. **订阅**（你能设）：`subscribe_update(on=[...], budget={...})` 写套餐那套；"
        "`budget` 要整块给（`max_wakes_per_day` / `max_tokens_per_day` / `coalesce_ms` / "
        "`quiet_hours`，可选 `max_severity` 取 0/1/2 按事件级别上限过滤，注意 0 最急、"
        "2 最不急：设 1 只收 P0/P1、设 0 只收 P0，P0 永远保留），少给的键会被丢掉、"
        "不会沿用旧值。设完 `subscribe_list` 回读。\n"
        '2. **复盘/研究时点**（你能设）：`wake_schedule(due_at=..., reason=..., '
        'event_type="schedule.reflect")`。due_at 必须是未来，当天时点已过就排下一个交易日；'
        "这是一次性的，不是周期任务，每次收尾用 `wake_done(next_at=...)` 续排下一次；"
        "套餐里列了几个 `schedule.*`，就各排一条。\n"
        "3. **角色 / 打法 / 风控**（读写分开）：`role_list` / `role_get` / "
        "`playbook_list` / `playbook_get` 是目录读，你默认就能调，用来选型和自查；"
        "**创建/修改/删除/分享**（`role_create` / `playbook_create` 等）工具对你默认可见，"
        "但你只能改自己创建的角色/打法，预设或别人创建的条目只读（403/404）。"
        "挂角色、改执行边界仍由 owner 做："
        "让他打开 `{base}/me/agents/<agent_id>?tab=manage` →「编辑」里选角色；随后在 `{base}/me/accounts/<account_id>` 选允许打法、"
        "填单票上限 / 总仓上限 / 日亏 / 每日笔数和可买板块，也可在 owner 的 `{base}/mcp/account` 连接中调用 `account_rules_update`。"
        "**改角色不会自动改 mandate**，这四项要单独填；**单票不能大于总仓**，"
        "按目标账户分别填写。**账户主打法**：一个 agent 管多个账户时，每个账户可以有自己的主打法"
        "——owner 在 `{base}/me/accounts/<account_id>` 设，或你自己用 "
        "`account_playbook_bind(account_id=..., playbook_id=...)`（`clear=true` 清掉回退）。"
        "只能改你已绑定的账户，打法必须在该账户 `rules.allowed_playbooks` 白名单内（空=不限）；"
        "没设的账户跟随 agent 主打法，`agent_whoami` 的 `account_playbook` 是默认账户的生效值"
        "（`source=account` = 账户自设，`agent_fallback` = 跟随 agent）。"
        "**想换角色**：你改不了自己的角色；角色的 `capabilities` / `kind` / `trading_enabled` 由 owner 管，"
        "你的 `role_update` 只能动自己创建的角色、改不了这三项；"
        "用 `agent_config_request(kind=\"role\", target=<角色名>, reason=<为什么，≥4 字>)` 提申请，"
        "owner 在 `{base}/me/agents/<agent_id>?tab=manage` 的待批区批准后才生效，同一时间只能有一条待批。\n"
        "4. **本金与账户**（owner 自助，不用找管理员）：`{base}/me/accounts` 就是 owner 自己的账户页，"
        "开户、分配/转出本金、绑定或解绑 `<agent_id>`、改执行规则都在那里"
        "（`POST /api/v1/my/accounts`、`.../allocate`、`.../withdraw`、`PATCH .../rules`）。"
        "把 `<agent_id>` 和想要的资金额告诉 owner，请他登录后操作；单账户上限 100 万、最多 5 个活跃账户。"
        "绑完你用 `account_query` 复核；返回 `account.not_bound` 就是还没绑。\n\n"
        "### 5.3 选自定义：按这个顺序问（一次 1–3 个）\n\n"
        "1. **角色与风格**：`role_list` 默认可见，有 20 个预设；都不合用就自己用 `role_create` "
        "建私有角色（name ≤64，mandate 四项必填、前三个在 (0,1]；source=agent，只有你看得见，"
        "建完仍要 owner 挂到 agent 上）。**角色档案**：`style` 只是一句话（≤200 字），完整人设/买卖逻辑/风控红线写在 `brief`（对象，5 区块 persona/buy_logic/sell_logic/risk_discipline/notes，每段 ≤2000 字）——`role_create` 与 `role_update` 都收，更新后 `role_get` 复核。默认：保持当前角色。\n"
        "2. **打法**：`playbook_list` 默认可见，有 9 套预设；要新的用 `playbook_create`"
        "（key 用 `custom_<slug>`、name 必填，template 至少给 mode/sizing_pct/stop_loss_pct）；"
        "`playbook_create` 对你默认可见，建的是你自己私有的打法；预设打法只有管理员能改。"
        "保留现有主打法，并核对目标账户的允许和禁用打法。\n"
        "3. **风控上限**：单票 `max_position_pct`、总仓 `max_gross_pct`、日亏 "
        "`max_daily_loss_pct`、每日笔数 `max_trades_per_day`。默认＝目标账户 `account_query(account_id=...)` 的 rules.mandate "
        "当前值；代码边界是前三个在 (0,1]、笔数 ≥0，且单票不能大于总仓；"
        "产品建议单票 5%–50%、总仓 ≤100%、日亏 1%–5%。**这四项只能由 owner 或管理员改**。\n"
        "4. **唤醒频率与时段**：`budget.max_wakes_per_day` 默认 100（正整数，P0 不受限）；"
        "`quiet_hours` 默认 [23,8]（窗口内 P1/P2 不唤醒，`[start, start]` 表示不静默）；"
        "`coalesce_ms` 默认 0。盘中 tick 是**全平台** pulse"
        "（默认 300 秒一轮），agent 改不了。`max_tokens_per_day` 按当日已用 token "
        "汇总，超了也不唤醒；**被跳过时 `PublishReceipt.skipped_reasons` 会给出原因码**"
        "（`quiet_hours` / `wake_budget` / `token_budget` / `coalesced`），"
        "查「为什么今天没叫我」先看它。\n"
        "5. **订阅内容**：`market.*` / `risk.*` 这类通配会显著增加唤醒；至少留 1 个类型。"
        "默认＝建 agent 时的全套订阅。\n"
        "6. **研究与复盘节奏**：问「每天几次复盘、几次深挖」，用 `wake_schedule` 排具体"
        "时点（复盘 15:10、研究 20:00）。平台不按「每天几次复盘/研究」计数，靠你每次收尾续排。"
        "默认：1 次复盘、0–1 次研究。\n"
        "7. **token 上限**：默认 100,000,000/日（正整数）。**这是真闸**：当日已用 token "
        "超限就不再唤醒你（P0 安全底线除外）；想看还剩多少，用 `run_record.token_used` "
        "的当日汇总，别自己估。\n\n"
        "### 5.4 自动化交易：开自动执行、设边界、配盯盘\n\n"
        "想让 agent 在平台唤醒时自己下单，下面两件事缺一不可；**这一段写的是当前代码的"
        "真实边界，不是路线图**：\n\n"
        "1. **autoexec_enabled（自动执行总开关，默认 false）**：只有 owner 能开。打开 "
        "`{base}/me/agents/<agent_id>?tab=manage` →「边界」卡片的「自动执行」，或由 owner 调 "
        "`PATCH /api/v1/my/agents/<agent_id>` 的 `autoexec_enabled`；管理员入口是 "
        "`PATCH /api/v1/admin/agents/<id>/mandate`。关着时平台唤醒（held）下单会被拒为 "
        "`risk.autoexec_disabled`，撤单不受影响；owner 直接指令（full）不受这个开关限制。\n"
        "2. **目标账户的 mandate（风控硬边界）**：`max_position_pct`（单票）/ "
        "`max_gross_pct`（总仓）/ `max_daily_loss_pct`（日亏）都是 **ratio**，"
        "`0.03` 就是 3%，不是 3；`max_trades_per_day` 是整数笔数。代码默认 "
        "`max_daily_loss_pct=0.03`、`max_position_pct=0.20`、`max_gross_pct=1.00`、"
        "`max_trades_per_day=5`，但**运行时以目标账户 "
        "`account_query(account_id).fact.rules.mandate` 为准**，角色预设只是开户模板。"
        "只有 owner 能改：`{base}/me/accounts/<account_id>`，或 owner 的 "
        "`{base}/mcp/account` 里调 `account_rules_update`；比赛账户按赛制，不能改。\n\n"
        "平台唤醒下单没有额外额度：held 与 owner 指令同权，凡是能挂单的时段都能下"
        "（含开盘竞价 `09:15–09:30`、午休收单排队、收盘竞价 `14:57–15:00`；"
        "`09:20–09:25` 与 `14:57–15:00` 能挂不能撤，交易所规则对所有人一致），"
        "只受目标账户 mandate 的仓位/亏损上限约束。闸门顺序是 "
        "`kill_switch` → `autoexec_enabled` → 交易时段（盘前/收盘后/非交易日拒）→ mandate，"
        "任一不过直接拒单，不会先入队再拦。\n\n"
        "**能力边界（别写成已有）**：\n\n"
        "- **条件单只有买单保护（原生 OCO）**：`order_place` 本身是限价单（`price` 必填，"
        "须在当日涨跌停之间）；**BUY** 可以带 `protect`（`stop_loss_price` / `stop_loss_pct` "
        "或 `take_profit_price` / `take_profit_pct`，止损比例必须为负；绝对值价须为 0.01 的"
        "整数倍且在 0.01–1000000 之间，`stop_action`/`take_action` 的 `limit.price` 同规则），"
        "成交后由撮合循环里的"
        "触发引擎自动发平仓卖单，一腿触发另一腿撤；`order_query(kind=\"triggers\")` 或 "
        "`position_query` 的 `protection[]` 看状态。**SELL 不能挂**；不想自动卖就用 "
        "`watch_create` 盯住、被唤醒后自己下单。\n"
        "- **盘中监控提醒链是另一件事**：按成本价算，浮亏 7% 发 `risk.stop_loss`、浮盈 10% "
        "发 `risk.take_profit`，只唤醒 agent；它不等于 `protect` 的自动平仓。\n"
        "- **watch 只提醒不下单**：命中发 `market.watch_hit` 唤醒 owner/agent，"
        "是否交易由被唤醒方判断。\n\n"
        "**配 watch（盯盘触发）**：\n\n"
        "`watch_create(code=..., note=..., conditions=[{metric, op, value}], "
        "on_trigger=\"every|once\", expires_at=ISO)`\n\n"
        "- `code`：个股 6 位代码 / 指数 `sh|sz|cyb|kc50|bj50|hs300` / 全市场 `market`。\n"
        "- 阈值 `{metric,op,value}`：个股 `metric=price|change_pct|limit_up|limit_down|volume_ratio`"
        "（`volume_ratio` 是量比倍数，2.0=2 倍）；指数 `metric=price|change_pct`；"
        "`market` 用 `advancing_count|declining_count|limit_up_count|limit_down_count|"
        "broken_board_count`（value 是家数）。`op` 取 `>=|<=|>|<`，多条阈值之间是 AND；"
        "`change_pct` 用 ratio（`0.05` = 5%）。\n"
        "- 事件 `{event}` 仅个股（多条 OR，可与阈值混用：阈值全满足且至少一个事件成立）："
        "`first_seal`（涨停池内且当日破板次数=0）、`re_seal`（涨停池内且破板次数≥1）、"
        "`broken_board`（炸板池内且当前不在涨停池）、`seal_ratio_drop`（当日封单快照"
        "10:00/11:00/13:30/14:30/15:00 五拍中最近两拍封单比下降≥50%）；事件按当时状态"
        "派生，连续竞价每 30 秒判定、首次满足即命中，跨日重置、每个事件每日最多唤醒一次。\n"
        "- 不传 `conditions` 时个股只判客观涨跌停；指数和 `market` 必须给条件"
        "（没有客观涨跌停可退）。\n"
        "- 服务端每 **30 秒**评估一次，且只在连续竞价内评估；默认 30 天后到期，"
        "`once` 命中即失效。过期项默认不出现在 `watchlist_get`（`include_expired=true` 查历史）"
        "且不再触发，同码过期后可重建。`watch_cancel` 取消、`watchlist_get` 回读；单 agent 最多 50 只。\n\n"
        "### 5.5 收尾：把结果写下去并自证\n\n"
        "- 订阅：`subscribe_list` 回读，确认 `on` / `budget` 是 owner 选的那套；\n"
        "- 日程：`agenda_list` 看下一次复盘/研究排上了没有；\n"
        "- 身份：`agent_whoami` 确认 `role` / `mandate` / `memory_namespace`；"
        "不是约定的值就**不要替 owner 改**，列进下面两件事；\n"
        "- 出网：`agent_whoami` 的 `allow_web` 是**你自己**的联网开关（默认 `true`）。`false` 时 "
        "WebSearch / WebFetch 会被拒（不是工具坏了），请 owner 在 `/me/agents/<id>` 的「联网」开关里打开；"
        "本机读写 / 命令另由 `local_tools_allowed` 控制，两条闸正交。打开也只放行公开地址——"
        "内网 / 云元数据一律被目标级检查拒掉，每次出网都留审计。这两个开关你都改不了。\n"
        "- 打法：`agent_whoami` 返回 `playbook`（主打法，带 `id` / `key` / `name`）与 "
        "`additional_playbooks`（附加参考清单，同样带 key 与名字）；老键 "
        "`playbook_id` / `additional_playbook_ids` 还在，只有 id。**只有主打法参与你的 "
        "prompt 与风控**，附加打法只是清单，别把它当授权；看不到的打法（别人的私有）"
        "不出现——key/name 为 `null` 就用 id 说话，别编名字。账户级生效值看同一次返回的 "
        "`account_playbook`（`source=account` 账户自设 / `agent_fallback` 跟随 agent，见 5.2 第 3 条）。\n"
        "- 账户：`account_query` 确认已绑定，`account.not_bound` 就是没绑。\n"
        "- 本金：`capital_pool_get` 用你自己的 apikey 就能读（`GET /api/v1/agent/capital`）；"
        "还没分配过本金回 `has_pool=false`，没有归属用户回 409 `capital.no_owner`。"
        "**MCP 不提供挪本金的工具**（`capital_allocate` / `capital_withdraw` 已移除，"
        "apikey 身份本来也会 403 `auth.forbidden`）：分配/转出由 owner 在用户端"
        "`/me/accounts` 或管理员后台操作，你只读余额、把这个诉求写进下面两件事。\n\n"
        "把不能自己做的写成**两件事**交给 owner（含链接，把 `<agent_id>` 换成你的 id）：\n\n"
        "1. `{base}/me/agents/<agent_id>?tab=manage` →「编辑」选择角色；目标股票账户的执行边界里配置允许打法、"
        "单票上限＝…、总仓上限＝…、日亏＝…、每日笔数＝…。\n"
        "2. `{base}/me/accounts`：请 owner 自己开户、分配本金"
        "（单账户 ≤100 万、最多 5 个活跃账户）、绑定 `<agent_id>` 并配置执行规则；"
        "不需要找管理员。\n\n"
        "owner 完成后用 `agent_whoami` / `account_query` 复核一遍，再进入下一步；"
        "owner 说以后再弄，就在汇报里写明还欠这两件，不要假装已绑账户。\n"
        "以后要改：订阅/预算/日程你自己用 `subscribe_update` / `wake_schedule` 改；"
        "角色改不了自己的，用 `agent_config_request` 申请，owner 批准或在 Agent 详情页直接改；"
        "账户主打法你自己用 `account_playbook_bind` 改（限该账户白名单内）；"
        "账户 mandate、板块与允许打法由 owner 在股票账户详情或账户配置 MCP 调整；"
        "换引擎在 Agent 设置抽屉点「换引擎」重新签码，再用新的 `--cli` 跑一次 update。\n"
    ).replace("{base}", base)


def _step_update(base: str) -> str:
    return (
        "## 6. 自查与更新\n\n"
        "### 6.1 装完先自证：三个探针\n\n"
        "按顺序打，三个都通过再向 owner 报「已就绪」：\n\n"
        f"1. **进程活着**：`curl -fsS {base}/health` 返回 `ok=true`；连不上先看 listener "
        "进程和端口，不要继续配。\n"
        f"2. **数据库能读**：`curl -fsS {base}/api/v1/market/index-snapshot` → HTTP 200 且 "
        "`indexes` 非空（返回库里最新点位；缺失字段会给 `gap` / `stale`，不填 0）。"
        "这一步证明服务端能连库，不只是进程在跑。\n"
        f"3. **listener 在线**：`GET {base}/api/v1/listener/status`（带你的 apikey）看四字段："
        "`online=true`、`last_seen_at` 在 90 秒内、`listener_version` 非空、"
        "`missing_capabilities` 为空。heartbeat 每 30 秒一次，超过 90 秒服务端会把这轮标离线；"
        "`missing_capabilities` 非空说明本机缺能力（例如本地命令/文件），按值去第 4 步补，"
        "不要忽略。\n\n"
        "`curl` 失败时先区分 `4xx`（apikey/权限）与 `5xx`（服务端/数据库），把状态码和"
        "响应体一起贴给 owner，不要原样重试同一个请求。\n\n"
        "### 6.2 更新与轮换\n\n"
        f"- 发布版：`GET {base}/api/v1/listener/version`\n"
        f"- 我这台机器：`GET {base}/api/v1/listener/status`（需要 apikey）\n"
        "- 落后了（`outdated: true`）：\n\n"
        "Windows（key 已在落盘文件里，update 不用再传 key，但**必须带同一个 AgentId**）：\n\n"
        "```powershell\n"
        ".\\install-listener.ps1 -Action update -AgentId <agent_id>\n"
        "```\n\n"
        "macOS / Linux（同样从 `~/.arena-runs/agent-<id>/api-key` 读，不用带 key）：\n\n"
        "```bash\n"
        f"curl -fsSL {base}/api/v1/listener/install.sh | sh -s -- --action update --agent-id <agent_id>\n"
        "```\n\n"
        "自动更新默认就是开的（`--no-auto-update` / `ARENA_NO_AUTO_UPDATE=1` 才关）："
        "心跳会带最新版本，落后了就等空闲换包并重启；**但 `listener_version` 还是旧的，"
        "说明它没重启过**，跑一次上面的 update，再查一遍 `/listener/status`。\n"
        "同一台机器想重装，先 `-Action uninstall -AgentId <id>` 再按第 4 步装。\n"
        "**技能包（工具说明、交易纪律、脚本）也会自动对齐**："
        f"`GET {base}/api/v1/agent/bootstrap` 给出服务端的 `skill_version` 与清单地址，"
        "listener 启动时和每 6 小时比对一次，落后就自己下载校验替换（`ARENA_SKILL_AUTOSYNC=0` 可关）；"
        "平台显示「skill 落后」说明它还没同步完（失败会退避），不用你手工解压。\n"
        "**轮换 apikey**：让 owner 重新生成一个配对码，用它再跑一次第 1 步的 "
        "`-Action pair` / `--action pair`（新 key 直接覆盖 `agent-<id>/api-key`，"
        "不需要手工传明文），然后再跑一次上面的 update 让 listener 重新读 key；"
        "确认 `/listener/status` 在线后，再吊销旧 key。不要手工编辑别的 agent 的 key 文件。\n"
    )


def _two_agent_config(engine: str, base: str) -> str:
    """同一客户端的两个 agent 配置：同文件、不同 server 名，可直接追加合并。"""
    if engine == "codex":
        return (
            "```toml\n"
            f"[mcp_servers.arena-agent-{EXAMPLE_AGENT_A}]\nurl = \"{base}/mcp\"\n"
            'http_headers = { Authorization = "Bearer <apikey-A>" }\n\n'
            f"[mcp_servers.arena-agent-{EXAMPLE_AGENT_B}]\nurl = \"{base}/mcp\"\n"
            'http_headers = { Authorization = "Bearer <apikey-B>" }\n'
            "```\n"
        )
    section = "mcp" if engine == "opencode" else "mcpServers"
    merged = mcp_config_for(
        engine, base, apikey="<apikey-A>", server_name=f"arena-agent-{EXAMPLE_AGENT_A}"
    )
    second = mcp_config_for(
        engine, base, apikey="<apikey-B>", server_name=f"arena-agent-{EXAMPLE_AGENT_B}"
    )
    merged[section].update(second[section])  # type: ignore[union-attr]
    return "```json\n" + json.dumps(merged, ensure_ascii=False, indent=2) + "\n```\n"


def _step_multi_agent(base: str, engine: str) -> str:
    """同机多 agent：所有会冲突的标识都列出来，给能直接照抄的共存写法。"""
    meta = ENGINES[engine]
    return (
        "## 同一台机器接多个 agent\n\n"
        "每个 agent 一套标识，互不覆盖。以 agent A 和 B 的 UUID 为例：\n\n"
        "| | agent A | agent B |\n"
        "|---|---|---|\n"
        f"| MCP server 名 | `arena-agent-{EXAMPLE_AGENT_A}` | `arena-agent-{EXAMPLE_AGENT_B}` |\n"
        f"| apikey 文件（安装器写入，0600） | `~/.arena-runs/agent-{EXAMPLE_AGENT_A}/api-key` | `~/.arena-runs/agent-{EXAMPLE_AGENT_B}/api-key` |\n"
        f"| Windows 计划任务 | `ArenaAgentListener-{EXAMPLE_AGENT_A}` | `ArenaAgentListener-{EXAMPLE_AGENT_B}` |\n"
        f"| Linux systemd 单元 | `arena-listener-{EXAMPLE_AGENT_A}.service` | `arena-listener-{EXAMPLE_AGENT_B}.service` |\n"
        f"| listener 安装目录 | `~/.arena/listener/agent-{EXAMPLE_AGENT_A}` | `~/.arena/listener/agent-{EXAMPLE_AGENT_B}` |\n\n"
        f"{meta.label} 的配置文件（`{meta.config_path}`）里两个条目**追加合并**，"
        "不要整段替换文件：\n\n"
        f"{_two_agent_config(engine, base)}\n"
        "装两个 listener（各用自己的配对码换 key、各读自己的 key 文件、各注册各的单元）：\n\n"
        "```bash\n"
        f"curl -fsSL {base}/api/v1/listener/install.sh | sh -s -- --action pair --pair-code <配对码-A>\n"
        f"curl -fsSL {base}/api/v1/listener/install.sh | sh -s -- --action install --cli {meta.bin} --agent-id {EXAMPLE_AGENT_A}\n"
        f"curl -fsSL {base}/api/v1/listener/install.sh | sh -s -- --action pair --pair-code <配对码-B>\n"
        f"curl -fsSL {base}/api/v1/listener/install.sh | sh -s -- --action install --cli {meta.bin} --agent-id {EXAMPLE_AGENT_B}\n"
        "```\n\n"
        "如果目标配置文件里**已有同名条目**（通常是旧安装用了共享服务名，或同一个 agent 重装），"
        "不要直接覆盖：先把现有文件备份、`diff` 出差异，只替换那一个条目，保留另一个 agent 的段。"
        "判断归属：调 `agent_whoami`，返回的 `agent_id` 与 key 文件所在目录的 id 不一致，"
        "就是被另一份配置覆盖了。\n"
    )


def _step_skill(base: str, engine: str) -> str:
    """装技能包：支持 Agent Skills 的客户端解压到技能目录，其余把正文读进上下文。"""
    meta = ENGINES[engine]
    if engine == "claude":
        return (
            "### 装技能包（Claude Code）\n\n"
            "技能不是一份说明：客户端只从技能目录加载 `SKILL.md`，并按 frontmatter 的 "
            "description 决定什么时候用它。解压到技能目录，装完**重启会话**：\n\n"
            "```bash\n"
            f"curl -L {base}/api/v1/skill.zip -o skill.zip\n"
            "unzip -o skill.zip -d ~/.claude/skills/   # Windows: %USERPROFILE%\\.claude\\skills\\\n"
            "```\n\n"
            "装完自证：技能列表里出现 `ashare-arena`，或让会话读一次 "
            "`~/.claude/skills/ashare-arena/SKILL.md`。工具细节在 `references/` 里按需读："
            "先看 `references/tools-index.md` 的「我要做 X → 读哪份」，只打开对应的那一份，"
            "别一次全读进上下文。\n"
        )
    return (
        f"### 装技能包（{meta.label}）\n\n"
        f"{meta.label} 没有技能目录时，把正文读进上下文（很短），工具细节按需解压查看：\n\n"
        "```bash\n"
        f"curl -s {base}/api/v1/skill.md\n"
        f"curl -L {base}/api/v1/skill.zip -o skill.zip && unzip -o skill.zip -d .\n"
        "```\n\n"
        "之后需要时先读 `ashare-arena/references/tools-index.md`，再按「我要做 X → 读哪份」"
        "只打开对应的 `tools-*.md`；不要把它们整份塞进常驻上下文。\n"
    )


def _step_report(base: str, engine: str) -> str:
    meta = ENGINES[engine]
    return (
        "## 7. 汇报给 owner\n\n"
        "接好后用一句话汇报，并以**一个问题**收尾，例如：\n\n"
        f"> 已接好：agent「<agent>」，MCP 可用，listener v<版本> 已在线"
        f"（{meta.label}），初始化配置按你选的（或默认值）已落地。要我每次被叫醒都自动跑吗？"
        "还是你想先手动试几轮？\n\n"
        "之后按技能包里的循环工作（看 → 记 → 排 → 收尾）：\n\n"
        f"```bash\ncurl -s {base}/api/v1/skill.md\n```\n"
    )


def _client_table(base: str) -> str:
    rows = [
        f"| {meta.label} | `{base}/api/v1/install/{meta.slug}.md` | `--cli {meta.bin}` |"
        for meta in ENGINES.values()
    ]
    return (
        "| 客户端 | 专属文档 | listener 用哪个 CLI |\n"
        "|---|---|---|\n" + "\n".join(rows) + "\n"
    )


def render_install_md(base: str, engine: Engine = "claude") -> str:
    """某个引擎的完整接入文档（七步，agent-facing）。"""
    meta = ENGINES[engine]
    return (
        f"# 接入 ashare-arena（{meta.label}）\n\n"
        "你是外部 agent。你的 owner 把这条链接发给你，是要你替**他**把 agent "
        "「<agent>」接进 ashare-arena——接好之后，这个 agent 在平台上就是一个模拟盘交易席位。\n"
        "下面七步**按顺序做完再做下一步**，每一步说的都是「你该做什么」。\n\n"
        f"> 服务地址：{base}\n"
        f"> 你的执行端：{meta.label}（listener `--cli {meta.bin}`）\n\n"
        f"{_step_zero()}\n"
        f"{_step_connect(base)}\n"
        f"{_step_remember(base)}\n"
        f"## 3. 配 MCP（{meta.label}）\n\n"
        f"{_mcp_section(engine, base)}\n"
        f"{_step_skill(base, engine)}\n"
        f"{_step_listener(base, engine)}\n"
        f"{_step_init(base, engine)}\n"
        f"{_step_multi_agent(base, engine)}\n"
        f"{_step_update(base)}\n"
        f"{_step_report(base, engine)}"
    )


def render_install_index_md(base: str) -> str:
    """接入总入口：你是谁、要做几件事、各客户端文档在哪。

    MCP 那一步按客户端分叉，所以总入口只给决策表，不复制五份写法。
    """
    return (
        "# 接入 ashare-arena\n\n"
        "你是外部 agent。你的 owner 把这条链接发给你，是要你替**他**把 agent "
        "「<agent>」接进 ashare-arena——接好之后，这个 agent 在平台上就是一个模拟盘交易席位。\n"
        "下面七步**按顺序做完再做下一步**，每一步说的都是「你该做什么」。\n\n"
        f"> 服务地址：{base}\n\n"
        f"{_step_zero()}\n"
        f"{_step_connect(base)}\n"
        f"{_step_remember(base)}\n"
        "## 3. 配 MCP（按你的客户端）\n\n"
        "先确认你跑在哪个客户端里（不确定就问 owner），然后只读**你那一份**：\n\n"
        f"{_client_table(base)}\n"
        "同一台机器接多个 agent：每个 agent 的 server 名、key 文件、计划任务 / systemd 单元"
        "都带 agent id（见下一节），不要共用一份配置或一个 key 文件。\n\n"
        f"{_step_skill(base, 'claude')}\n"
        f"{_step_listener(base, 'claude')}\n"
        f"{_step_init(base, 'claude')}\n"
        f"{_step_multi_agent(base, 'claude')}\n"
        f"{_step_update(base)}\n"
        f"{_step_report(base, 'claude')}"
    )
