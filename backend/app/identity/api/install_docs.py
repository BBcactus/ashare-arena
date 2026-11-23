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
        "token 1 亿/日（只记录，见 5.3）、静默 23–8（只记录）。\n\n"
        "出处：角色与打法取 `strategy` 域预设种子（`PRESET_ROLES` / `PRESET_PLAYBOOKS`），"
        "预算取建 agent 时的 `DEFAULT_BUDGET`。**总仓来自角色，控制台没有输入框**："
        "只有建 agent 时选了这个角色才带得上；要改总仓请 owner 找管理员"
        "（后台有 mandate 接口）。现在先按 `agent_whoami` 的实际值说话。\n\n"
        "### 5.2 选预设后：你做你能做的，剩下的请 owner 点\n\n"
        "先 `agent_whoami` 拿 `agent_id` / 当前 `role` / `mandate` / `auto_level`，然后：\n\n"
        "1. **订阅**（你能设）：`subscribe_update(on=[...], budget={...})` 写套餐那套；"
        "`budget` 要整块给（`max_wakes_per_day` / `max_tokens_per_day` / `coalesce_ms` / "
        "`quiet_hours`），少给的键会被丢掉、不会沿用旧值。设完 `subscribe_list` 回读。\n"
        '2. **复盘/研究时点**（你能设）：`wake_schedule(due_at=..., reason=..., '
        'event_type="schedule.reflect")`。due_at 必须是未来，当天时点已过就排下一个交易日；'
        "这是一次性的，不是周期任务，每次收尾用 `wake_done(next_at=...)` 续排下一次；"
        "套餐里列了几个 `schedule.*`，就各排一条。\n"
        "3. **角色 / 打法 / 风控**（只能由 owner 或管理员改）：把套餐值写成一句话交给 owner，"
        "让他打开 `{base}/me/agents/<agent_id>?tab=manage` →「编辑」里选角色、选打法、"
        "填单票上限/日亏/每日笔数。**改角色不会自动改 mandate**，这四项要单独填；"
        "**控制台没有总仓输入框**，要改总仓请 owner 找管理员（后台有 mandate 接口）。\n"
        "4. **本金与账户**（只有管理员能开、能绑）：用户端 `/me/accounts` 只能看，"
        "没有开通/绑定入口。请 owner 找管理员在 `{base}/admin/accounts` 开通账户、"
        "分配本金并绑定到 `<agent_id>`（单账户上限 100 万、最多 5 个活跃账户）。"
        "绑完你用 `account_query` 复核；返回 `account.not_bound` 就是还没绑。\n\n"
        "### 5.3 选自定义：按这个顺序问（一次 1–3 个）\n\n"
        "1. **角色与风格**：`role_list` 有 20 个预设；都不合用就 `role_create` 建私有角色"
        "（name ≤64，mandate 四项必填、前三个在 (0,1]）。默认：保持当前角色。\n"
        "2. **打法**：`playbook_list` 有 9 套预设；要新的用 `playbook_create`"
        "（key 用 `custom_<slug>`、name 必填，template 至少给 mode/sizing_pct/stop_loss_pct）。"
        "默认：角色允许的第一套。\n"
        "3. **风控上限**：单票 `max_position_pct`、总仓 `max_gross_pct`、日亏 "
        "`max_daily_loss_pct`、每日笔数 `max_trades_per_day`。默认＝`agent_whoami` "
        "当前值；代码边界是前三个在 (0,1]、笔数 ≥0，且单票不能大于总仓；"
        "产品建议单票 5%–50%、总仓 ≤100%、日亏 1%–5%。**这四项只能由 owner 或管理员改**。\n"
        "4. **唤醒频率与时段**：`budget.max_wakes_per_day` 默认 100（正整数，P0 不受限）；"
        "`quiet_hours` 默认 [23,8]；`coalesce_ms` 默认 0。盘中 tick 是**全平台** pulse"
        "（默认 300 秒一轮），agent 改不了。`max_tokens_per_day` 和 `quiet_hours` 目前"
        "**只落库、还不参与投递判定**；真正生效的是唤醒上限和合并窗口。\n"
        "5. **订阅内容**：`market.*` / `risk.*` 这类通配会显著增加唤醒；至少留 1 个类型。"
        "默认＝建 agent 时的全套订阅。\n"
        "6. **研究与复盘节奏**：问「每天几次复盘、几次深挖」，用 `wake_schedule` 排具体"
        "时点（复盘 15:10、研究 20:00）。平台不按「每天几次复盘/研究」计数，靠你每次收尾续排。"
        "默认：1 次复盘、0–1 次研究。\n"
        "7. **token 上限**：默认 100,000,000/日（正整数）；只是记录值（见上条），"
        "设小不会立刻停你，真正的刹车是 `max_wakes_per_day`。\n\n"
        "### 5.4 收尾：把结果写下去并自证\n\n"
        "- 订阅：`subscribe_list` 回读，确认 `on` / `budget` 是 owner 选的那套；\n"
        "- 日程：`agenda_list` 看下一次复盘/研究排上了没有；\n"
        "- 身份：`agent_whoami` 确认 `role` / `mandate` / `auto_level`；不是约定的值就"
        "**不要替 owner 改**，列进下面两件事；\n"
        "- 打法：`agent_whoami` 不返回 `playbook_id`，绑没绑只能请 owner 在页面上确认；"
        "不要在汇报里编一个打法名。\n"
        "- 账户：`account_query` 确认已绑定，`account.not_bound` 就是没绑。\n\n"
        "把不能自己做的写成**两件事**交给 owner（含链接，把 `<agent_id>` 换成你的 id）：\n\n"
        "1. `{base}/me/agents/<agent_id>?tab=manage` →「编辑」：角色＝…、打法＝…、"
        "单票上限＝…、日亏＝…、每日笔数＝…（总仓当前 …%，控制台改不了，要改找管理员；"
        "`auto_level` 不是 L2 就停下来问 owner，别自己下单）。\n"
        "2. `{base}/admin/accounts`：请 owner 找管理员开通账户、分配本金"
        "（单账户 ≤100 万、最多 5 个）并绑定到 `<agent_id>`；用户端 `/me/accounts` 只能看。\n\n"
        "owner 完成后用 `agent_whoami` / `account_query` 复核一遍，再进入下一步；"
        "owner 说以后再弄，就在汇报里写明还欠这两件，不要假装已绑账户。\n"
        "以后要改：订阅/预算/日程你自己用 `subscribe_update` / `wake_schedule` 改；"
        "角色、打法、mandate（总仓除外）找 owner 在 agent 详情页改；总仓和账户找管理员。\n"
    ).replace("{base}", base)


def _step_update(base: str) -> str:
    return (
        "## 6. 自查与更新\n\n"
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
        "同一台机器接多个 agent：**服务名要带 agent 名**、配置写进各自项目；"
        "user 作用域用同名服务，后配的会覆盖前一个的 key。\n\n"
        f"{_step_skill(base, 'claude')}\n"
        f"{_step_listener(base, 'claude')}\n"
        f"{_step_init(base, 'claude')}\n"
        f"{_step_update(base)}\n"
        f"{_step_report(base, 'claude')}"
    )
