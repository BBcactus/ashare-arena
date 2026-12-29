"""接入文档（`install.md` / `install/{engine}.md` / `SKILL.md`）的一致性。

守三件事：
1. 七步骨架齐全（含「与 owner 确认初始化配置」），且**不写死 localhost**
   （agent 在别的机器上读，写死就连不上）；
2. 每个引擎的 MCP 写法互不相同（Claude 的 `claude mcp add` / Codex 的 TOML / 其余 JSON）；
3. 文档里出现的每个 `/api/v1/...` 端点都真的注册了——这条最重要：文档写错端点，
   agent 照着做会 404，而人不会替你跑一遍。

端点校验照 `test_mcp_tools_inventory.py` 的思路：遍历 `app.routes` 里的 `APIRoute.path`
（`include_in_schema=False` 的路由不在 OpenAPI 里，所以不能用 `app.openapi()`），
把模板里的 `{...}` 当通配符匹配。
"""

from __future__ import annotations

import re
from fnmatch import fnmatchcase
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from starlette.testclient import TestClient

from app.identity.api.install_docs import ENGINES, render_install_index_md, render_install_md
from app.main import app

BACKEND = Path(__file__).resolve().parents[1]
SKILL_PATH = BACKEND / "app/identity/api/SKILL.md"
BASE = "http://arena.local"

STEPS = (
    "## 0. 先确认你能不能做这件事",
    "## 1. 连接",
    "## 2. 记住 apikey",
    "## 3. 配 MCP",
    "## 4. 装 listener",
    "## 5. 与 owner 确认初始化配置",
    "## 6. 自查与更新",
    "## 7. 汇报给 owner",
)

ENDPOINT_RE = re.compile(r"/api/v1/[A-Za-z0-9_./{}-]+")


def _endpoints(text: str) -> set[str]:
    """抽出文档里出现的 `/api/v1/...` 路径（去掉行尾标点与反引号）。"""
    return {
        raw.rstrip("`'\".,;:)，。、")
        for raw in ENDPOINT_RE.findall(text)
        if raw.rstrip("`'\".,;:)，。、") != "/api/v1"
    }


def _walk_paths(routes: object) -> list[str]:
    """递归取路由路径。

    标准 FastAPI 的 `include_router` 会把 `APIRoute` 直接摊进 `app.routes`，但本机这版
    FastAPI 用 `_IncludedRouter` 包了一层（没有 `.path`，只有 `original_router.routes`），
    所以两种形态都要认。
    """
    paths: list[str] = []
    for route in routes:  # type: ignore[union-attr]
        if isinstance(route, APIRoute):
            paths.append(route.path)
            continue
        inner = getattr(route, "original_router", None)
        inner_routes = getattr(inner, "routes", None) or getattr(route, "routes", None)
        if inner_routes:
            paths.extend(_walk_paths(inner_routes))
    return paths


def _registered_paths() -> set[str]:
    """`include_in_schema=False` 的路由不在 OpenAPI 里，所以只能从 `app.routes` 取。"""
    return set(_walk_paths(app.routes))


def _assert_registered(text: str, *, source: str) -> None:
    templates = _registered_paths()
    missing = sorted(
        path
        for path in _endpoints(text)
        if not any(fnmatchcase(path, re.sub(r"\{[^}]+\}", "*", tpl)) for tpl in templates)
    )
    assert not missing, f"{source} 里写了未注册的端点：{missing}"


# -- 七步骨架 ---------------------------------------------------------------------


@pytest.mark.parametrize("engine", list(ENGINES))
def test_every_engine_renders_the_seven_steps(engine: str) -> None:
    text = render_install_md(BASE, engine)  # type: ignore[arg-type]

    for step in STEPS:
        assert step in text, f"{engine} 缺 {step}"
    assert f"{BASE}/mcp" in text  # 远程 MCP 入口
    assert "localhost" not in text  # 写死 localhost 的文档在别的机器上必然连不上
    assert "Authorization" in text


def test_engine_doc_pins_its_own_cli() -> None:
    for engine, meta in ENGINES.items():
        text = render_install_md(BASE, engine)  # type: ignore[arg-type]
        assert f"--cli {meta.bin}" in text
        assert f"-Cli {meta.bin}" in text


def test_index_lists_every_client_doc() -> None:
    text = render_install_index_md(BASE)

    for step in STEPS:
        assert step in text
    for meta in ENGINES.values():
        assert f"{BASE}/api/v1/install/{meta.slug}.md" in text
    assert "localhost" not in text


def test_index_asks_owner_before_installing() -> None:
    assert "先问 owner" in render_install_index_md(BASE)
    assert "先问 owner" in render_install_md(BASE, "claude")


def test_step_five_asks_owner_for_init_config() -> None:
    """第 5 步必须把「预设/自定义、谁能设、设完回读」讲清楚，不能只写一句「配置完成」。

    套餐数字同时钉住种子里的角色名与预算默认值；种子改名/改默认值时这条会红，
    提醒同步文档，而不是让文档静默漂移。
    """
    text = render_install_md(BASE, "claude")

    assert "## 5. 与 owner 确认初始化配置（不可跳过）" in text
    assert "AskUserQuestion" in text
    assert "一次只问 1–3 个" in text
    for package in ("A 稳健打板", "稳健打板手", "B 低吸波段", "低吸潜伏", "C 趋势跟随"):
        assert package in text
    assert "PRESET_ROLES" in text and "DEFAULT_BUDGET" in text
    assert "100 次/日" in text and "100,000,000/日" in text
    assert "改角色不会自动改 mandate" in text
    # item 132：总仓有了编辑入口、token 与静默时段真的会拦唤醒——文档口径随之改口径，
    # 断言跟着改成「承诺现在成立」。反向守：别再写回「没有输入框 / 只落库」。
    assert "总仓由 owner 在控制台改" in text
    assert "控制台没有总仓输入框" not in text
    assert "只落库、还不参与投递判定" not in text
    assert "skipped_reasons" in text
    assert "少给的键会被丢掉" in text
    assert "单票不能大于总仓" in text
    assert "`playbook`（主打法" in text
    assert "`additional_playbooks`（附加参考清单" in text
    assert f"{BASE}/me/agents/<agent_id>?tab=manage" in text
    # 账户是用户自助：第 5 步收尾指向 /me/accounts，不再让 owner 找管理员进 /admin/accounts
    assert f"{BASE}/me/accounts" in text
    assert f"{BASE}/admin/accounts" not in text
    assert "只有管理员能开" not in text
    assert f"{BASE}/me/accounts/<account_id>" in text
    assert f"{BASE}/mcp/account" in text and "account_rules_update" in text
    assert "subscribe_list" in text and "account_query" in text


def test_step_five_covers_automation_boundaries() -> None:
    """自动化交易边界必须写清：开法、单位、原生 OCO 只限买单、提醒链不等于自动平仓。"""
    text = render_install_md(BASE, "claude")

    assert "### 5.4 自动化交易" in text
    assert "### 5.5 收尾" in text
    assert "risk.autoexec_disabled" in text
    assert "autoexec_enabled" in text and "没有额外额度" in text
    assert "都是 **ratio**" in text and "`0.03` 就是 3%" in text
    assert "原生 OCO" in text
    assert "BUY** 可以带 `protect`" in text
    assert "只唤醒 agent" in text and "不等于 `protect` 的自动平仓" in text
    assert "watch_create" in text and "30 秒" in text


def test_step_six_self_check_probes() -> None:
    """装完自证：进程 / 数据库 / listener 三个探针，都得在文档里。"""
    text = render_install_md(BASE, "claude")

    assert "### 6.1 装完先自证" in text
    assert "/health" in text
    assert "/api/v1/market/index-snapshot" in text
    assert "`online=true`" in text
    assert "last_seen_at" in text and "listener_version" in text
    assert "missing_capabilities" in text


def test_skill_md_documents_automation_boundaries() -> None:
    """agent 侧 skill 要与 install.md 对齐，不能只讲怎么下单、不讲边界。"""
    text = SKILL_PATH.read_text(encoding="utf-8")

    assert "## 自动化交易" in text
    assert "risk.autoexec_disabled" in text
    assert "0.03=3%" in text
    assert "原生 OCO" in text
    assert "不等于 `protect` 的自动平仓" in text
    assert "watch_create" in text


def test_other_engines_use_their_own_ask_tool() -> None:
    """不是所有客户端都有 AskUserQuestion：别把 Claude Code 的工具栏写进 Codex 文档。"""
    codex = render_install_md(BASE, "codex")

    assert "AskUserQuestion" not in codex
    assert "交互确认" in codex


# -- 每个引擎的 MCP 写法不同 -------------------------------------------------------


def test_claude_uses_mcp_add_command() -> None:
    text = render_install_md(BASE, "claude")

    assert "claude mcp add --transport http arena-agent-<agent>" in text
    assert f"{BASE}/mcp" in text


def test_codex_uses_toml() -> None:
    text = render_install_md(BASE, "codex")

    assert "[mcp_servers.arena-agent-<agent>]" in text
    assert f'url = "{BASE}/mcp"' in text
    assert '"mcpServers"' not in text


@pytest.mark.parametrize("engine", ["qwen", "dsh"])
def test_json_engines_use_mcpservers(engine: str) -> None:
    text = render_install_md(BASE, engine)  # type: ignore[arg-type]

    assert "```json" in text
    assert '"mcpServers"' in text
    assert '"type": "http"' in text


def test_opencode_uses_its_own_mcp_section() -> None:
    text = render_install_md(BASE, "opencode")

    assert '"type": "remote"' in text
    assert '"mcp": {' in text
    assert '"mcpServers"' not in text


# -- 多 agent 隔离 -----------------------------------------------------------------


def test_docs_show_two_agents_can_coexist() -> None:
    text = render_install_md(BASE, "claude")

    assert "同一台机器接多个 agent" in text
    # 两个 server 名、两个 key 路径、两套任务/单元名都要出现在同一个文件里
    assert "arena-agent-d51d9b8e-4a3b-4733-9f2c-000000000003" in text and "arena-agent-d51d9b8e-4a3b-4733-9f2c-000000000004" in text
    assert "~/.arena-runs/agent-d51d9b8e-4a3b-4733-9f2c-000000000003/api-key" in text
    assert "~/.arena-runs/agent-d51d9b8e-4a3b-4733-9f2c-000000000004/api-key" in text
    assert "ArenaAgentListener-d51d9b8e-4a3b-4733-9f2c-000000000003" in text and "ArenaAgentListener-d51d9b8e-4a3b-4733-9f2c-000000000004" in text
    assert "arena-listener-d51d9b8e-4a3b-4733-9f2c-000000000003.service" in text and "arena-listener-d51d9b8e-4a3b-4733-9f2c-000000000004.service" in text
    # 追加合并，不整段替换
    assert "追加合并" in text


def test_listener_doc_persists_key_and_uses_agent_id() -> None:
    text = render_install_md(BASE, "claude")

    assert "~/.arena-runs/agent-<id>/api-key" in text
    assert "--agent-id" in text
    assert "-AgentId" in text
    # 旧方案：Linux 靠 environment.d 传 key；已改为落盘
    assert "environment.d" not in text
    assert "setx" not in text


def test_pairing_step_persists_key_without_a_second_import() -> None:
    """第 1 步换码即落盘：再让 agent 手工复制一次 key 就是「二次导入」（item 391）。

    旧文档先 `curl` 换码、把明文 key 交给用户，再在安装命令与 MCP 配置里各粘一遍；
    现在换码命令自己写 key 文件，后续步骤只认文件。
    """
    text = render_install_md(BASE, "claude")

    assert "-Action pair -PairCode <配对码>" in text
    assert "--action pair --pair-code <配对码>" in text
    # 换码响应里的 key 不进上下文：文档不再要求把明文传进安装命令
    assert "-ApiKey <apikey>" not in text
    assert "--api-key <apikey>" not in text
    # 第 1 步（换码落盘）必须排在讲「记住 apikey」之前
    assert text.index("## 1. 连接") < text.index("-Action pair -PairCode")
    assert text.index("-Action pair -PairCode") < text.index("## 2. 记住 apikey")
    # 多 agent 同机：各用自己的配对码，不共享明文
    assert "--action pair --pair-code <配对码-A>" in text
    assert "--action pair --pair-code <配对码-B>" in text


def test_docs_do_not_ask_agents_to_set_env_vars() -> None:
    # 安装器把 key 写进 workdir/api-key（0600），listener 用 --api-key-file 读；
    # 环境变量这套不再支持，文档里不能出现任何一处。
    for engine in ENGINES:
        text = render_install_md(BASE, engine)  # type: ignore[arg-type]

        assert "只做 MCP 的客户端（Cursor / Cline）放进按 agent 命名的环境变量" not in text
        assert "环境变量（仅备选）" not in text
        assert "ARENA_API_KEY" not in text
        assert "旧安装兼容" not in text
        assert "apikey 文件（安装器写入，0600）" in text
        assert "--api-key-file" in text
        assert "1.2.0" in text


def test_index_doc_also_covers_multi_agent() -> None:
    text = render_install_index_md(BASE)

    assert "同一台机器接多个 agent" in text
    assert "arena-agent-d51d9b8e-4a3b-4733-9f2c-000000000003" in text and "arena-agent-d51d9b8e-4a3b-4733-9f2c-000000000004" in text


# -- ACP 接入（agent 自己装、自己判断、装不上降级 cli） ---------------------------------


def test_acp_section_is_in_step_four() -> None:
    text = render_install_md(BASE, "claude")

    assert "### 4.1 传输：先装 ACP adapter" in text
    assert "### 4.2 确认真的走了 ACP" in text
    # 必须排在「装 listener」之后、第 5 步之前
    assert text.index("## 4. 装 listener") < text.index("### 4.1 传输") < text.index("## 5. 与 owner")


def test_acp_section_pins_packages_and_selfcheck() -> None:
    claude = render_install_md(BASE, "claude")
    codex = render_install_md(BASE, "codex")

    assert "npm i -g @agentclientprotocol/claude-agent-acp@0.110.1" in claude
    assert "claude-agent-acp --version" in claude
    assert "npm i -g @agentclientprotocol/codex-acp@2.11.0" in codex
    assert "codex-acp --version" in codex
    # 示例体检行要跟该引擎的 adapter 版本一致，别把 claude 的版本号抄给 codex
    assert "2.11.0" in codex.split("### 4.2")[1]
    assert "0.110.1" in claude.split("### 4.2")[1]


def test_acp_section_says_fallback_to_cli() -> None:
    text = render_install_md(BASE, "claude")

    assert "降级 cli 继续跑，不影响交易" in text
    assert "turn 上标明降级原因" in text
    # 装不上不该让 agent 卡在这一步
    assert "先把 listener 跑起来才是接入目标" in text
    # 明确非全局装法，避免 agent 在 owner 机器上直接动 node_modules
    assert "npm install --prefix ~/.arena-runs/acp" in text


def test_acp_section_documents_transport_switch() -> None:
    text = render_install_md(BASE, "codex")

    assert "ARENA_AGENT_TRANSPORT" in text and "auto" in text
    assert "ARENA_ACP_CODEX" in text
    assert "由你（接入方）负责" in text  # 版本与升级归接入方


def test_engines_without_adapter_go_straight_to_cli() -> None:
    for engine in ("qwen", "opencode"):
        text = render_install_md(BASE, engine)  # type: ignore[arg-type]
        assert "### 4.1 传输：直接走 cli" in text
        assert "没有 ACP adapter" in text
        assert "npm i -g @agentclientprotocol" not in text


def test_dsh_install_doc_uses_official_acp_without_cli_fallback() -> None:
    """DSH 不允许回退 dsh -p：文档必须写清官方 ACP、无需 npm、缺 dsh 阻断。"""
    text = render_install_md(BASE, "dsh")

    assert "### 4.1 传输：官方 ACP（`dsh --profile acp`，随 DSH 自带，无聊天 CLI 降级）" in text
    assert "dsh --profile acp" in text
    assert "ARENA_ACP_DSH" in text
    assert "没有聊天 CLI 降级" in text
    assert "不会再改跑 `dsh -p`" in text
    assert "不再显示「降级 cli」" in text
    assert "npm i -g @" not in text and "npm install --prefix" not in text
    assert "--cli dsh" in text
    assert "0.3.0-rc.4" in text
    # 其它引擎（qwen/opencode）仍保持直接走 cli 的旧文档
    assert "没有 ACP adapter" in render_install_md(BASE, "qwen")  # type: ignore[arg-type]


# -- 路由 -------------------------------------------------------------------------


def test_per_client_doc_is_plain_text() -> None:
    response = TestClient(app).get("/api/v1/install/claude-code.md")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "先问 owner" in response.text
    assert "## 5. 与 owner 确认初始化配置" in response.text
    assert "## 7. 汇报给 owner" in response.text


def test_index_route_returns_client_table() -> None:
    response = TestClient(app).get("/api/v1/install.md")

    assert response.status_code == 200
    assert "/api/v1/install/claude-code.md" in response.text


def test_legacy_cli_query_still_returns_engine_doc() -> None:
    response = TestClient(app).get("/api/v1/install.md?cli=codex")

    assert response.status_code == 200
    assert "[mcp_servers.arena-agent-<agent>]" in response.text


def test_unknown_engine_is_404() -> None:
    """未知客户端选 404（不是 422）：`{engine_slug}` 是路径段，没有枚举可校验。"""
    response = TestClient(app).get("/api/v1/install/cursor.md")

    assert response.status_code == 404
    assert "未知客户端" in response.text


# -- 端点真实性（最重要） ----------------------------------------------------------


@pytest.mark.parametrize("engine", list(ENGINES))
def test_install_docs_only_reference_registered_endpoints(engine: str) -> None:
    _assert_registered(render_install_md(BASE, engine), source=f"install/{engine}.md")


def test_install_index_only_references_registered_endpoints() -> None:
    _assert_registered(render_install_index_md(BASE), source="install.md")


def test_skill_md_only_references_registered_endpoints() -> None:
    _assert_registered(SKILL_PATH.read_text(encoding="utf-8"), source="SKILL.md")
