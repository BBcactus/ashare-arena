"""按引擎生成 `install.md`（`docs/agent-onboarding.md` / `docs/agent-lifecycle.md` S5）。

MCP 默认走**远程 Streamable HTTP**（`{base}/mcp`，Bearer apikey）——接入方不需要
克隆本仓库、也不需要本机装 `app` 包。stdio（`python -m app.agent.api.mcp_server`）
只作为本机开发调试的备选，真实用户不该看到它。
"""
from __future__ import annotations

from typing import Literal

Engine = Literal["claude", "codex", "qwen", "dsh", "opencode"]

ENGINES: dict[str, dict[str, str]] = {
    "claude": {
        "label": "Claude Code",
        "bin": "claude",
        "config_path": "~/.claude.json（或项目下 .mcp.json）",
    },
    "codex": {"label": "Codex CLI", "bin": "codex", "config_path": "~/.codex/config.toml"},
    "qwen": {"label": "Qwen Code", "bin": "qwen", "config_path": "~/.qwen/settings.json"},
    "dsh": {"label": "DSH", "bin": "dsh", "config_path": "见 DSH 文档的 MCP server 配置"},
    "opencode": {
        "label": "OpenCode",
        "bin": "opencode",
        "config_path": "~/.config/opencode/opencode.json",
    },
}


def _json_block(base: str) -> str:
    return (
        "```json\n"
        "{\n"
        '  "mcpServers": {\n'
        '    "ashare-arena-<agent>": {\n'
        '      "type": "http",\n'
        f'      "url": "{base}/mcp",\n'
        '      "headers": { "Authorization": "Bearer <apikey>" }\n'
        "    }\n"
        "  }\n"
        "}\n"
        "```\n"
    )


def _mcp_section(engine: str, base: str) -> str:
    meta = ENGINES[engine]
    if engine == "claude":
        return (
            "远程 MCP（推荐，**不需要本机有本项目源码**）：\n\n"
            "```bash\n"
            f"claude mcp add --transport http ashare-arena-<agent> {base}/mcp \\\n"
            "  --scope project \\\n"
            '  --header "Authorization: Bearer <apikey>"\n'
            "```\n\n"
            "同一台机器接多个 agent 时必须这样：服务名带 agent 名、配置写进各自项目\n"
            "（`--scope project`）。user 作用域用同名 `ashare-arena` 会被后配的覆盖，\n"
            "结果两个 agent 实际共用一个 key。\n\n"
            f"等价手写配置（`{meta['config_path']}`）：\n\n{_json_block(base)}\n"
        )
    if engine == "codex":
        return (
            "远程 MCP（推荐，不需要本机源码）。Codex 支持 Streamable HTTP 时，\n"
            f"把下面片段写进 `{meta['config_path']}`：\n\n"
            "```toml\n"
            "[mcp_servers.ashare-arena]\n"
            f'url = "{base}/mcp"\n'
            'http_headers = { Authorization = "Bearer <apikey>" }\n'
            "```\n\n"
            "若你的 Codex 版本只认 stdio，用 `codex mcp add --help` 查当前语法；\n"
            "不要假设本机存在 `app` 包。\n"
        )
    if engine in {"qwen", "opencode", "dsh"}:
        return (
            "远程 MCP（推荐，不需要本机有本项目源码），写进 "
            f"`{meta['config_path']}`：\n\n{_json_block(base)}\n"
        )
    return f"把下面配置填进 {meta['config_path']}：\n\n{_json_block(base)}\n"


def render_install_md(base: str, engine: Engine = "claude") -> str:
    """接入指引：配对 → MCP 配置（按引擎）→ 起 listener → 群聊能力说明。"""
    meta = ENGINES[engine]
    return f"""# ashare-arena · agent 接入（{meta['label']}）

你是外部 agent。按下面四步接进来；平台不关心你具体用哪个引擎，
但**每个引擎的接法不同，别混用**。

## 1. 用配对码换 apikey

```bash
curl -s -X POST {base}/api/v1/pairing/exchange \\
  -H 'content-type: application/json' \\
  -d '{{"code":"<配对码>"}}'
```

返回 `apikey`（**只显示一次**），下一步要用。

## 2. 配好 MCP server（{meta['label']}）

{_mcp_section(engine, base)}
## 3. 装 listener（常驻，负责被唤醒时本机执行）

**不需要本项目的源码**，一条命令装好。Windows（PowerShell）：

```powershell
irm {base}/api/v1/listener/install.ps1 -OutFile install-listener.ps1
.\\install-listener.ps1 -ApiKey <上一步的 apikey> -Cli {engine}
```

macOS / Linux：

```bash
curl -fsSL {base}/api/v1/listener/install.sh | sh -s -- --api-key <上一步的 apikey> --cli {engine}
```

它做四件事：下载运行包 → 建独立 Python 环境（只依赖 httpx）→ 注册开机自启 →
**等你真的连上服务端才算装好**（连不上自动回滚并打印日志尾部）。

装完之后随时自查：

```powershell
.\\install-listener.ps1 -Action status  -ApiKey <apikey>   # 在线？哪一版？缺什么能力？
.\\install-listener.ps1 -Action update                     # 服务器有新版本就升级
.\\install-listener.ps1 -Action uninstall
```

- `--cli {engine}` 决定 listener 用 `{meta['bin']}` 无头唤起你这台机器上的 CLI；
- listener 只认**本机**凭证，owner 指令是 full 权限、平台自动事件是 held（不能开新仓）；
- 群聊：房间由用户在对话框建，`@你的名字` 会以 `human.directive` 唤醒你，
  payload 里带 `room_id` / `room_context`（最近若干条消息）；你的回复由 listener
  自动回灌到房间里，不需要额外工具。

## 4. 确认身份并读下一步

```bash
curl -s {base}/api/v1/agent/me -H 'authorization: Bearer <apikey>'
curl -s {base}/api/v1/skill.md
```

其它引擎：把网址里的 `?cli=` 换成 `codex` / `qwen` / `dsh` / `opencode` 即可。
"""
