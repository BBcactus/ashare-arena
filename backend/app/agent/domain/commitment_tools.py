"""承诺可引用的只读工具（零 IO；授权事实由调用方注入）。

承诺里的 `required_tools` 不是「agent 说它会跑什么」，而是绑定到一次执行的**工具名
引用**。这里只回答「这个名字是否属于已登记只读工具」，**不执行任何东西**：

- 平台内置只读 MCP 工具：显式白名单（不按 `*_get` 命名猜，也没有写工具混进来）；
- agent 自建工具：必须由 owner 在 `agent_readonly_tool` 显式登记且未撤销。登记只存
  **名字 + 展示名**，不存命令、脚本或 URL——聊天 / 记忆文件 / 摘要里的任意命令都不会
  因为登记变成可执行脚本，执行仍走 listener 自己的 MCP 配置。

名字口径与 listener 一致：`mcp__server__emotion_get` → `emotion_get`
（`backend/app/agent/listener/runner.py:normalize_tool_name`）。
"""
from __future__ import annotations

import re
import shlex
from collections.abc import Collection, Iterable, Mapping, Sequence

#: ACP 里本地命令工具的常见名字。它们本身不是「工具名」：真正的工具由
#: `rawInput.command` 指向的脚本决定（Claude Code 报 `Bash`，Codex 报 `shell`）。
SHELL_TOOL_NAMES: frozenset[str] = frozenset(
    {"bash", "shell", "exec", "execute", "run_command", "command"}
)
_LOCAL_INTERPRETERS: frozenset[str] = frozenset(
    {"python", "python3", "py", "node", "nodejs", "bash", "sh", "zsh"}
)
_LOCAL_EXTENSIONS: frozenset[str] = frozenset({".py", ".js", ".mjs", ".cjs", ".sh"})
#: 一条命令里出现这些字符就不当成「只跑一个脚本」：可能是串联、重定向或命令替换。
_SHELL_META = re.compile(r"[;&|<>`$\n\r]")

#: 平台内置、只读、可在承诺里引用的 MCP 工具。新增条目前先确认工具本身无写副作用。
READ_ONLY_MCP_TOOLS: frozenset[str] = frozenset(
    {
        "account_query",
        "agent_whoami",
        "agenda_list",
        "auction_get",
        "auction_process_get",
        "calendar_get",
        "candidate_get",
        "capital_pool_get",
        "contest_get",
        "contest_leaderboard",
        "contest_list",
        "contest_me",
        "depth_get",
        "desk_get",
        "dragon_tiger_get",
        "emotion_get",
        "event_list",
        "forward_return_get",
        "index_snapshot_get",
        "kline_get",
        "ledger_get",
        "limit_up_ladder_get",
        "market_temperature_get",
        "memory_search",
        "memory_graph_search",
        "minute_get",
        "news_get",
        "note_list",
        "order_query",
        "output_list",
        "output_read",
        "overseas_get",
        "plan_list",
        "playbook_get",
        "playbook_list",
        "pool_get",
        "position_query",
        "quote_get",
        "ranking_get",
        "relative_strength_get",
        "risk_get",
        "role_get",
        "role_list",
        "screen_explain",
        "screen_fields",
        "screen_query",
        "seal_snapshot_get",
        "sector_board_get",
        "sector_flow_get",
        "sector_flow_history_get",
        "sector_members_get",
        "sector_pool_get",
        "sector_profile_get",
        "sector_rotation_get",
        "sector_speed_get",
        "sector_temperature_get",
        "sector_trend_matrix_get",
        "sector_water_get",
        "speed_get",
        "stock_get",
        "stock_temperature_get",
        "subscribe_list",
        "task_list",
        "theme_validation_get",
        "watchlist_get",
        "zt_reasons_get",
    }
)


def authorized_read_only_tools(grants: Iterable[str] = ()) -> frozenset[str]:
    """内置只读工具 ∪ 该 agent 已授权登记的自建工具名。"""
    return READ_ONLY_MCP_TOOLS | {name for name in grants if name.strip()}


def unauthorized_tool_names(
    names: Collection[str], authorized: Collection[str]
) -> tuple[str, ...]:
    """不在授权集合里的名字（保序去重）；空名字也算未授权。"""
    allowed = set(authorized)
    return tuple(name for name in dict.fromkeys(names) if name not in allowed)


def _command_argv(tool_input: object) -> list[str] | None:
    """把 listener 记下的 `rawInput` 还原成 argv；不能确定是单条命令就返回 None。"""
    if isinstance(tool_input, Mapping):
        return _command_argv(tool_input.get("command") or tool_input.get("cmd"))
    if isinstance(tool_input, str):
        if _SHELL_META.search(tool_input):
            return None
        try:
            return shlex.split(tool_input, posix=True)
        except ValueError:
            return None
    if isinstance(tool_input, (list, tuple)) and all(
        isinstance(part, str) for part in tool_input
    ):
        argv = [str(part) for part in tool_input]
        # Codex 常用 `["bash", "-lc", "python tools/x.py"]`：内层再按单条命令解析，
        # 外层一旦带管道/分号仍会被 `_SHELL_META` 挡掉。
        if (
            len(argv) >= 3
            and argv[0].rsplit("/", 1)[-1] in {"bash", "sh", "zsh"}
            and argv[1] in {"-c", "-lc"}
        ):
            return _command_argv(argv[2])
        if any(_SHELL_META.search(part) for part in argv):
            return None
        return argv
    return None


def _local_script_name(
    argv: Sequence[str], self_built_tools: Collection[str]
) -> str | None:
    """`python tools/foo.py` → `foo`；只认 owner 已授权、且不是内置名的脚本。"""
    if len(argv) < 2:
        return None
    interpreter = argv[0].replace("\\", "/").rsplit("/", 1)[-1]
    interpreter = interpreter.removesuffix(".exe")
    if interpreter not in _LOCAL_INTERPRETERS:
        return None
    path = argv[1].replace("\\", "/")
    path = path.removeprefix("./")
    if not path.startswith("tools/"):
        return None
    rest = path[len("tools/") :]
    stem, dot, extension = rest.rpartition(".")
    if not dot or f".{extension}" not in _LOCAL_EXTENSIONS:
        return None
    if not stem or "/" in stem:
        return None
    # 内置工具名不能由本地同名脚本冒名顶替：`tools/emotion_get.py` 永远不算
    # 调用了平台 `emotion_get`，否则 agent 可以自写脚本伪造数据时点。
    if stem in READ_ONLY_MCP_TOOLS or stem not in set(self_built_tools):
        return None
    return stem


def canonical_tool_name(
    raw_name: str,
    tool_input: object = None,
    self_built_tools: Collection[str] = (),
) -> str:
    """把一次工具事件归一到承诺可引用的名字。

    - `mcp__server__emotion_get` → `emotion_get`（与 listener 同口径）；
    - `Bash` + `python tools/emotion_probe.py` → `emotion_probe`，但仅当 owner
      已授权该名字；其他 shell 命令保持 `Bash`，不会因为跑过命令就算调了工具。
    """
    name = raw_name.rsplit("__", 1)[-1].strip().replace(".", "_")
    if name.lower() in SHELL_TOOL_NAMES:
        argv = _command_argv(tool_input)
        if argv is not None:
            local = _local_script_name(argv, self_built_tools)
            if local is not None:
                return local
    return name
