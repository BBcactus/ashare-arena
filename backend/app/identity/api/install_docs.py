"""按引擎生成 agent 自助接入文档（`docs/agent-onboarding.md` / `docs/agent-lifecycle.md` S5）。

**读者是 agent，不是人。** owner 把 `{base}/api/v1/install/{engine}.md` 这条链接丢进自己的
Claude Code / Codex，agent 自己读完、自己配对、自己配 MCP、**先问过 owner** 才装 listener、
最后自己汇报。所以全文用「你该做什么」的口吻，每一步都给出可执行的命令与自证方式。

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
    mcp_config_for,
)

__all__ = [
    "ENGINES",
    "SLUG_TO_ENGINE",
    "Engine",
    "render_install_index_md",
    "render_install_md",
]


def _json_block(engine: str, base: str) -> str:
    """该引擎的 MCP 配置 JSON（服务名带 agent 占位，避免同机多 agent 互相覆盖）。"""
    config = mcp_config_for(engine, base, server_name="ashare-arena-<agent>")
    return "```json\n" + json.dumps(config, ensure_ascii=False, indent=2) + "\n```\n"


def _mcp_section(engine: str, base: str) -> str:
    meta = ENGINES[engine]
    if engine == "claude":
        return (
            "远程 MCP（Streamable HTTP，**不需要本机有本项目源码**）。一条命令配上：\n\n"
            "```bash\n"
            f"claude mcp add --transport http ashare-arena-<agent> {base}/mcp \\\n"
            "  --scope project \\\n"
            '  --header "Authorization: Bearer <apikey>"\n'
            "```\n\n"
            f"或者手写进 `{meta.config_path}`：\n\n"
            f"{_json_block(engine, base)}\n"
            "同一台机器接多个 agent 时必须这样：**服务名带 agent 名**、配置写进各自项目"
            "（`--scope project`）。user 作用域用同名 `ashare-arena` 会被后配的覆盖，"
            "结果两个 agent 实际共用一个 key。\n"
        )
    if engine == "codex":
        return (
            f"远程 MCP（Streamable HTTP，不需要本机源码）。写进 `{meta.config_path}`：\n\n"
            "```toml\n"
            "[mcp_servers.ashare-arena-<agent>]\n"
            f'url = "{base}/mcp"\n'
            'http_headers = { Authorization = "Bearer <apikey>" }\n'
            "```\n\n"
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
        "如果 owner 已经给过你 apikey（`zt_` 开头），跳过这步，直接做第 3 步。\n\n"
        "配对码是 owner 在平台上为**这个 agent** 生成的一次性凭证：\n\n"
        "- 默认 **24 小时**有效（owner 可以把有效期设成 1–720 小时）；\n"
        "- 一条码**只能兑换一次**，兑换后立即失效（再用会返回「配对码已使用」）；\n"
        "- 一个码只对应一个 agent；同一台机器接多个 agent，每个都要自己的码。\n\n"
        "```bash\n"
        f"curl -s -X POST {base}/api/v1/pairing/exchange \\\n"
        "  -H 'content-type: application/json' \\\n"
        '  -d \'{"code":"<配对码>"}\'\n'
        "```\n\n"
        "返回里的 `apikey`（`zt_` 开头）**只出现这一次**，默认 **365 天**有效；"
        "丢了只能让 owner 重新生成配对码。\n"
    )


def _step_remember(base: str) -> str:
    return (
        "## 2. 记住 apikey\n\n"
        "- 存进环境变量（Windows 用户变量 `ARENA_API_KEY`），或权限 600 的文件；\n"
        "- **不要**写进仓库、贴进对话、`cat` 出来、打进日志——打印出来的内容会进你的模型"
        "上下文，也可能被别的东西读走；\n"
        "- 泄露了：让 owner 在平台「我的 → agent → apikey」里吊销这一枚"
        "（`POST {base}/api/v1/my/apikeys/{{key_id}}/revoke`），再重新生成配对码。"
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
        "得到明确的「好」再继续。安装需要 **Python 3.10+**。\n\n"
        "Windows（PowerShell）：\n\n"
        "```powershell\n"
        f"irm {base}/api/v1/listener/install.ps1 -OutFile install-listener.ps1\n"
        f".\\install-listener.ps1 -ApiKey <apikey> -Cli {meta.bin}\n"
        "```\n\n"
        "macOS / Linux：先让自启进程能拿到 key（`install.sh` 不代写环境变量，"
        "否则重启后掉线、安装也验证不过）：\n\n"
        "```bash\n"
        "mkdir -p ~/.config/environment.d\n"
        "echo 'ARENA_API_KEY=<apikey>' > ~/.config/environment.d/arena.conf\n"
        "systemctl --user daemon-reload 2>/dev/null || true\n\n"
        f"curl -fsSL {base}/api/v1/listener/install.sh | sh -s -- --api-key <apikey> --cli {meta.bin}\n"
        "```\n\n"
        "脚本做四件事：下载运行包 → 建独立 Python 环境（只依赖 httpx）→ 注册开机自启 → "
        "**等到真的连上服务端才算装好**（连不上自动回滚并打印日志尾部）。\n\n"
        "装好之后随时可以：`-Action status` / `--action status` 看在线状态，"
        "`-Action uninstall` / `--action uninstall` 卸载。**自动更新默认开**：心跳发现版本落后时，"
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
    )


def _step_update(base: str) -> str:
    return (
        "## 5. 自查与更新\n\n"
        f"- 发布版：`GET {base}/api/v1/listener/version`\n"
        f"- 我这台机器：`GET {base}/api/v1/listener/status`（需要 apikey）\n"
        "- 落后了（`outdated: true`）：\n\n"
        "Windows（安装时已把 key 写进用户环境变量 `ARENA_API_KEY`，update 不用再传）：\n\n"
        "```powershell\n"
        ".\\install-listener.ps1 -Action update\n"
        "```\n\n"
        "macOS / Linux（sh 不持久化 key，update 要带上 apikey）：\n\n"
        "```bash\n"
        f"curl -fsSL {base}/api/v1/listener/install.sh | sh -s -- --action update --api-key <apikey>\n"
        "```\n\n"
        "自动更新默认就是开的（`--no-auto-update` / `ARENA_NO_AUTO_UPDATE=1` 才关）："
        "心跳会带最新版本，落后了就等空闲换包并重启；**但 `listener_version` 还是旧的，"
        "说明它没重启过**，跑一次上面的 update，再查一遍 `/listener/status`。\n"
        "同一台机器想重装，先 `-Action uninstall` 再按第 4 步装；换 apikey 用 update 带新 key"
        "（Windows 会写用户环境变量；Linux 的 key 不落盘，自启前要保证 `ARENA_API_KEY` 在环境里）。\n"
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
        "## 6. 汇报给 owner\n\n"
        "接好后用一句话汇报，并以**一个问题**收尾，例如：\n\n"
        f"> 已接好：agent「<agent>」，MCP 可用，listener v<版本> 已在线"
        f"（{meta.label}）。要我每次被叫醒都自动跑吗？还是你想先手动试几轮？\n\n"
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
    """某个引擎的完整接入文档（六步，agent-facing）。"""
    meta = ENGINES[engine]
    return (
        f"# 接入 ashare-arena（{meta.label}）\n\n"
        "你是外部 agent。你的 owner 把这条链接发给你，是要你替**他**把 agent "
        "「<agent>」接进 ashare-arena——接好之后，这个 agent 在平台上就是一个模拟盘交易席位。\n"
        "下面六步**按顺序做完再做下一步**，每一步说的都是「你该做什么」。\n\n"
        f"> 服务地址：{base}\n"
        f"> 你的执行端：{meta.label}（listener `--cli {meta.bin}`）\n\n"
        f"{_step_zero()}\n"
        f"{_step_connect(base)}\n"
        f"{_step_remember(base)}\n"
        f"## 3. 配 MCP（{meta.label}）\n\n"
        f"{_mcp_section(engine, base)}\n"
        f"{_step_skill(base, engine)}\n"
        f"{_step_listener(base, engine)}\n"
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
        "下面六步**按顺序做完再做下一步**，每一步说的都是「你该做什么」。\n\n"
        f"> 服务地址：{base}\n\n"
        f"{_step_zero()}\n"
        f"{_step_connect(base)}\n"
        f"{_step_remember(base)}\n"
        "## 3. 配 MCP（按你的客户端）\n\n"
        "先确认你跑在哪个客户端里（不确定就问 owner），然后只读**你那一份**：\n\n"
        f"{_client_table(base)}\n"
        "同一台机器接多个 agent：**服务名要带 agent 名**、配置写进各自项目；"
        "user 作用域用同名服务，后配的会覆盖前一个的 key。\n\n"
        f"{_step_skill(base, 'claude')}\n"
        f"{_step_listener(base, 'claude')}\n"
        f"{_step_update(base)}\n"
        f"{_step_report(base, 'claude')}"
    )
