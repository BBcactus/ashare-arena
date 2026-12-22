"""无头唤起 agent CLI（`docs/agent-listener.md` §5）。

每次唤醒 = 一个新进程 + 一个独立工作目录。prompt 走 stdin，产出走 stdout。
Listener 不解析 agent 的业务判断，只认「进程退出码 + 有没有调 wake_done」。

CLI 输出各家格式不同，由 `StreamParser` 按 preset 归一成三类信号：
`delta`（可显示的增量文本）/ `progress`（工具调用、状态提示）/ `session`（会话号，
供下一轮 `--resume` 续用，见 `docs/agent-chat-latency.md` 优化项 C）。

**ACP 噪音过滤**：ACP（billion-context 上下文压缩插件）是外部插件，它往 stdout
打的运维告警（`📦 [ACP] …` / `❌ [ACP] …`）和消息信封标签（`<acp …>` / `</acp>` /
被截断后残留的 `tokens="…" type="…" time="…">`）不属于 agent 正文，不该出现在用户
对话里。过滤集中在 `_is_acp_notice`（整行丢弃）与 `_strip_acp_noise`（文本剥离）
两个函数，所有 `delta` 出口都过 `feed` 的统一清洗；将来 ACP 改标记只改这两个函数。

**token 计量与单 run 硬闸**（item 111 / S1）：`StreamParser` 顺手把 CLI 自报的 usage 归一成
`TokenUsage`（口径见 `listener/usage.py`），`run_cli_streaming` 每收一行就看一眼累计量，
超过 `token_limit` 就杀进程树并把这一轮标成 `token_cutoff`——这是平台**唯一**能在本轮结束前
发现「这一轮烧超了」的地方（`wake.done` 是事后）。已经烧掉的部分照常上报，不写 0。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from app.agent.listener.banner import CliBannerFilter
from app.agent.listener.usage import CLI_CLAUDE, CLI_CODEX, TokenUsage
from app.agent.listener.windowless import no_window_kwargs

logger = logging.getLogger(__name__)

#: 一次 run 的默认上限（15 分钟；超过由平台按超时分档代关，见 agent-bridge §5）
DEFAULT_RUN_TIMEOUT_SECONDS = 900
#: asyncio 子进程流的单行上限：claude 会把整段工具结果塞进一行 JSON，
#: 默认 64 KiB 会抛 `ValueError: Separator is found, but chunk is longer than limit`，
#: 进程没人 kill 就永久挂住（wake 113/123/124/134/135/136 的根因）。
STREAM_LIMIT_BYTES = 32 * 1024 * 1024
#: 中断轮询间隔：1s 够快（用户感知），又不会把平台打满
CANCEL_POLL_SECONDS = 1.0
# 对话轮不另设超时：与唤醒轮同源（平台按角色下发 `run_timeout_seconds`，缺省回落
# `--run-timeout`）。此前这里有一条 `ARENA_CHAT_RUN_TIMEOUT` 的 240s 一刀切，导致
# 平台给 900s/3600s 的档位对对话轮无效，长任务跑到 240s 被掐。（owner 2026-11-30）
#: 非对话轮（行情批 / 定时批 / 规则轮）的软超时默认秒数：到点不是硬杀，而是**请求本轮
#: 收尾并产出报告**（"本轮超时，已完成 X，未完成 Y"），正常写 `wake_done`。对话轮
#: （`origin=human`）不受影响——人发起的轮次该跑多久跑多久。
#: **默认关闭（owner 2026-12-22）**：300s 一刀切会把「19 个工具调用 + 两万字思考」这类
#: 长任务腰斩，用户明确要求能跑长任务。需要护栏的机器用 `--non-chat-soft-timeout` 或
#: env `ARENA_NON_CHAT_SOFT_TIMEOUT` 显式打开（0 = 关闭，>0 = 秒数）。
DEFAULT_SOFT_TIMEOUT_SECONDS = 0.0
#: 软超时请求收尾后，给 CLI 自行退出的宽限；超过仍不退出才回落既有硬杀路径
#: （`_kill_tree`）。10s 够 claude flush 完已产出的正文。
SOFT_WRAPUP_GRACE_SECONDS = 10.0

#: 解析器类型：raw = 原样透传（逐行文本），claude = stream-json（含 partial messages），
#: codex = `codex exec --json` 的 JSONL 事件流
PARSER_RAW = "raw"
PARSER_CLAUDE = "claude"
PARSER_CODEX = "codex"


@dataclass(frozen=True, slots=True)
class CliPreset:
    """一个 agent CLI 的无头调用方式。"""

    name: str
    #: 无头调用命令（prompt 一律从 stdin 喂进去）
    command: tuple[str, ...]
    #: 输出解析器（见 `StreamParser`）
    parser: str = PARSER_RAW
    #: 续用上一轮会话的命令模板（`{session_id}` 占位）；空 = 不支持续用
    resume: tuple[str, ...] = ()
    #: 传 system 提示词的 flag（item 227）；`None` = 该 CLI 没有稳定公开入口。
    #: 只在 `ARENA_PROMPT_SYSTEM` 允许且 static 段不超长时追加，值紧跟 static 文本。
    system_prompt_flag: tuple[str, ...] | None = None


#: 已支持的 CLI（新增实现加一行；`echo` 用于自测，不调模型）
PRESETS: dict[str, CliPreset] = {
    "claude": CliPreset(
        name="claude",
        # `--include-partial-messages` 才会吐 stream_event 增量（否则整段一次性给）
        command=(
            "claude",
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
        ),
        parser=PARSER_CLAUDE,
        resume=("claude", "-p", "--output-format", "stream-json", "--verbose",
                "--include-partial-messages", "--resume", "{session_id}"),
        # 只有 claude 有稳定的 system 提示词入口；其余 CLI 走 inline
        system_prompt_flag=("--append-system-prompt",),
    ),
    "codex": CliPreset(
        name="codex",
        # 不加 `--json` 时 usage 只以人类可读的 `tokens used / 14,482` 打在 stderr，
        # 拆不出 input/output，也没法做单 run 硬闸（实测 codex-cli 0.171.0）
        command=("codex", "exec", "--json", "-"),
        parser=PARSER_CODEX,
        resume=("codex", "exec", "resume", "--json", "{session_id}", "-"),
    ),
    # 兼容其它 agent CLI：只要能「无头吃 stdin、把回答写 stdout」就能接
    # （qwen-code / dsh / workerbuddy 等，命令名与参数按各自文档填；不支持无头模式的只能走 pty，另议）
    "qwen": CliPreset(name="qwen", command=("qwen", "-p")),
    "dsh": CliPreset(name="dsh", command=("dsh", "-p")),
    "workerbuddy": CliPreset(name="workerbuddy", command=("workerbuddy", "-p")),
    # 自测用：把 prompt 原样打回来，不调模型、不依赖外部命令
    "echo": CliPreset(
        name="echo",
        command=(sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read())"),
    ),
}


def resolve_command(argv: tuple[str, ...]) -> tuple[str, ...]:
    """Windows 上 `claude` 是 `claude.cmd` 垫片，CreateProcess 只认 PATHEXT 解析出的全名。"""
    if not argv:
        return argv
    found = shutil.which(argv[0])
    return (found, *argv[1:]) if found else argv


#: 对话轮（human 来源）裁掉的 claude 内置工具：编码/系统工具与交易无关，
#: 它们的 schema 是 token 大头（实测裁掉后 input_tokens 23.4k → 16.1k）。
CHAT_DISALLOWED_TOOLS: tuple[str, ...] = (
    "Bash", "Read", "Write", "Edit", "MultiEdit", "Glob", "Grep",
    "WebFetch", "WebSearch", "NotebookEdit", "TodoWrite", "Task",
)

#: web 工具在 claude 权限系统里的名字（`--disallowedTools` 用）。
WEB_TOOLS: tuple[str, ...] = ("WebSearch", "WebFetch")


def disallowed_claude_tools(*, trim_tools: bool, allow_web: bool) -> tuple[str, ...]:
    """这一轮要给 claude 的 `--disallowedTools`。

    两条独立的闸叠在一起，顺序稳定（便于单测与读日志）：

    1. `trim_tools`：对话轮裁掉整批内置工具（item 242 的本地工具总闸，含 web）；
    2. `allow_web=False`：只关 web（这个 agent 自己的出网开关，缺行=开）。本地工具照常，
       所以不能复用 `trim_tools` —— 那会把 read/edit/execute 一起关掉。
    """
    names: list[str] = list(CHAT_DISALLOWED_TOOLS) if trim_tools else []
    if not allow_web:
        names.extend(tool for tool in WEB_TOOLS if tool not in names)
    return tuple(names)


def claude_session_args(
    *,
    python: str,
    backend_dir: str,
    base_url: str,
    api_key: str,
    session_id: str,
    trim_tools: bool,
    mcp_name: str = "ashare-arena",
    allow_web: bool = True,
) -> tuple[str, ...]:
    """claude 每次唤起都要显式挂竞技场 MCP（全局配置里没有），并按轮次裁内置工具。

    MCP 走**远程 Streamable HTTP**：listener 分发包里不带 MCP server，也不需要
    本机装 `app` 包；apikey 与会话号放 header，权限仍由后端按请求判定。
    `python`/`backend_dir` 保留参数只为兼容旧调用（本地 stdio 调试用不到）。

    `allow_web` 默认 True 只为兼容没有这两个闸的旧调用方；daemon 一律显式传
    `ctx.allow_web`（服务端默认关）。
    """
    mcp = {
        "mcpServers": {
            mcp_name: {
                "type": "http",
                "url": f"{base_url.rstrip('/')}/mcp",
                "headers": {
                    "Authorization": f"Bearer {api_key}",
                    "X-Arena-Session": session_id,
                },
            }
        }
    }
    args: list[str] = [
        "--mcp-config",
        json.dumps(mcp, ensure_ascii=False),
        "--strict-mcp-config",
    ]
    if trim_tools or not allow_web:
        names = disallowed_claude_tools(trim_tools=trim_tools, allow_web=allow_web)
        args.append("--disallowedTools")
        args.extend(names)
    return tuple(args)


def codex_web_args(allow_web: bool) -> tuple[str, ...]:
    """codex 的 web_search 开关（`-c tools.web_search=...`）。

    打开也只给 `"cached"`（用 codex 自带的缓存索引），不给 `"live"`：live 会实时
    抓任意 URL，绕过 WebFetch 的 SSRF 检查——开关下放到 agent 后这条更关键，owner
    打开的是「能不能查资料」，不是「能不能打内网」。关闭时显式写 `"disabled"`，因为
    用户本机 `~/.codex/config.toml` 里可能已经开了。
    """
    value = '"cached"' if allow_web else '"disabled"'
    return ("-c", f"tools.web_search={value}")


def codex_command(
    command: tuple[str, ...], *, allow_web: bool
) -> tuple[str, ...]:
    """把 `-c tools.web_search=...` 插到 codex 命令的最后一个 `-` 之前。

    `codex exec --json -` 的 `-` 是「prompt 从 stdin 读」的占位符，必须留在最后；
    直接 append 会被 codex 当成多余的 positional 参数。
    """
    args = list(command)
    if args and args[-1] == "-":
        return (*args[:-1], *codex_web_args(allow_web), "-")
    return (*args, *codex_web_args(allow_web))


def resume_command(preset: CliPreset, session_id: str) -> tuple[str, ...] | None:
    """拼出续用命令；preset 不支持或没会话号时返回 None（走全量 prompt）。"""
    if not session_id or not preset.resume:
        return None
    return tuple(part.replace("{session_id}", session_id) for part in preset.resume)


#: Windows `cmd.exe` 解释 `.cmd`/`.bat` 包装器的命令行长度上限（实测 ~8160 个
#: `list2cmdline` 字符；超过时 cmd.exe 用 OEM 代码页打印「命令行太长。」并以 1 退出）。
#: 给路径/引号留余量，取 8000。
WINDOWS_CMD_LINE_LIMIT = 8000
#: Windows 原生 exe 走 CreateProcess 的上限（32767 字符）。
WINDOWS_CREATE_PROCESS_LINE_LIMIT = 32767


def _command_line_bound(resolved: str) -> int:
    """按真正被启动的文件类型给命令行长度上限（`.cmd` 垫片走 cmd.exe 的 8191）。"""
    if Path(resolved).suffix.lower() in (".cmd", ".bat"):
        return WINDOWS_CMD_LINE_LIMIT
    return WINDOWS_CREATE_PROCESS_LINE_LIMIT


def command_line_limit_for(argv: Sequence[str]) -> int:
    """该命令在 Windows 下的命令行长度上限；0 = 不限制（非 Windows）。

    `.cmd`/`.bat` 垫片由 cmd.exe 解释，受更严的 8191 字符上限约束；原生 exe 走
    CreateProcess（32767）。`resolve_command` 解析后的后缀才是真正被启动的那个文件。
    """
    if os.name != "nt" or not argv:
        return 0
    return _command_line_bound(resolve_command(tuple(argv))[0])


def command_line_too_long(argv: Sequence[str], *, limit: int | None = None) -> bool:
    """拼出来的命令行是否超过上限（`limit` 显式给出时按它判断，便于单测）。

    量的是**真正被启动的那个文件**：`claude` 在 PATH 里解析成
    `C:\\Users\\...\\npm\\claude.cmd`，安装路径那几十个字符同样计入 cmd.exe 的上限，
    只量原始 argv 会在边界上漏判。
    """
    if not argv:
        return False
    if limit is None:
        if os.name != "nt":
            return False
        resolved = resolve_command(tuple(argv))
        bound = _command_line_bound(resolved[0])
    else:
        resolved = tuple(argv)
        bound = limit
    if bound <= 0:
        return False
    return len(subprocess.list2cmdline(list(resolved))) > bound


@dataclass(slots=True)
class RunResult:
    exit_code: int
    stdout: str
    stderr: str
    duration_s: float
    timed_out: bool = False
    #: 用户点了「中断」而主动杀掉（与超时区分：这是预期内的收尾，不是故障）
    cancelled: bool = False
    #: 首条可显示增量距进程启动的秒数（None = 全程没吐字）
    first_output_s: float | None = None
    #: CLI 报出的会话号（claude session_id / codex thread id），供下轮续用
    session_id: str = ""
    #: CLI 报的 token 用量（input_tokens/output_tokens/total_cost_usd），没有就是空
    usage: dict[str, float] = field(default_factory=dict)
    #: 归一后的本轮 token 用量（口径见 `listener/usage.py`）；`measured=False` = 没拿到
    token_usage: TokenUsage = field(default_factory=TokenUsage)
    #: 本轮撞到单 run token 上限被 listener 掐断（与超时/中断区分：这是预算判定）
    token_cutoff: bool = False
    #: ACP 的 `session/prompt` 收尾原因（end_turn / max_tokens / refusal / cancelled…）；
    #: CLI 传输不产这个字段，保持空串（线上 payload 零变化）
    stop_reason: str = ""
    #: 本轮 ACP 是否**真的**复用了上一轮 adapter 会话（`session/load` 成功）；
    #: CLI 传输恒为 False（它有自己的 `--resume`，语义不混）
    session_reused: bool = False
    #: 复用判定通过、但 `session/load` 未预期失败（adapter 不支持/报错），本轮已退回
    #: `session/new` 全量。daemon 用它上报「恢复失败降级原因」，不让复用失败静默。
    load_failed: bool = False
    #: 传输层内部的错误分类（auth / rate_limit / timeout / crash / protocol），供事件 code
    error_code: str = ""
    #: 本轮被**软超时**请求收尾（非对话轮到点主动请求退出，产出按 partial 落库）。
    #: 与 `timed_out`（硬超时，直接杀）区分：软收尾成功时进程是正常退出的。
    soft_timed_out: bool = False
    #: 软收尾请求后 CLI 未在宽限内退出，已回落硬杀（既有硬超时路径）；此时
    #: `timed_out=True`，本字段只用于日志/排障区分「先礼后兵」失败。
    soft_wrapup_failed: bool = False
    #: ACP `session/prompt` 已经发出（adapter 握手完成、进入模型回合）。auto 模式只对
    #: 「adapter 起不来」降级 cli；prompt 阶段返回的 agent/上下文错误（如 Prompt is too
    #: long）再跑一遍 cli 既不能修复原因，也会把真实错误换成误导性的协议错误。
    prompt_started: bool = False
    #: ACP 会话实际广告的 configOptions（只有 adapter 真返回才有；不含猜造的档位）。
    config_options: list[dict[str, object]] = field(default_factory=list)
    #: ACP 握手回包是否出现 `configOptions` 键（空列表算已观测，缺键=未知）。
    config_options_observed: bool = False
    #: 本轮 ACP 是否新建了会话（`session/new` 成功）；复用为 False。
    session_created: bool = False
    #: 本轮实际建立/复用的 ACP 会话号（即使回合失败也保留，用于绑定模型旁路状态）。
    active_session_id: str = ""
    #: 新建会话时、应用任何覆盖之前从原始 `configOptions` 捕获的本地默认（仅 `model`）。
    config_defaults: dict[str, str | bool] = field(default_factory=dict)
    #: 本轮是否在会话上发出了非重置的显式 `session/set_config_option`（可能已写入覆盖）。
    config_override_applied: bool = False
    #: 实际生效的 ACP 权限模式（session/set_mode 后 adapter 确认的 currentModeId）；
    #: 空串 = 未设置/未广告。`available_permission_modes` 是 adapter 本次广告的 id 列表。
    permission_mode: str = ""
    available_permission_modes: list[str] = field(default_factory=list)
    #: 请求的权限档位（默认 full 或 owner 显式选择）；空 = 无 mode provider/未请求。
    permission_mode_requested: str = ""
    #: 真实能力结果：`in_effect` / `partial`（默认 full 未广告，降级最强可用/DSH 逐请求 allow）/
    #: `unsupported`（无 mode 且未应用）/ `failed`。绝不把未生效写成 in_effect。
    permission_mode_status: str = ""
    permission_mode_detail: str = ""
    #: ACP adapter 子进程原始 stderr 全量（仅排障用）。`stderr` 只放结构化失败原因；
    #: adapter 的进度/警告日志不能混进用户可见错误文本、错误归类或后续判断。
    debug_stderr: str = ""

    @property
    def ok(self) -> bool:
        return (
            self.exit_code == 0
            and not self.timed_out
            and not self.cancelled
            and not self.soft_timed_out
        )

    def summary(self, limit: int = 400) -> str:
        """给 wake.done 的一句话产出摘要（stdout 尾巴优先）。"""
        text = (self.stdout or self.stderr or "").strip()
        if not text:
            return "无输出"
        tail = text[-limit:]
        return text if len(text) <= limit else "…" + tail


async def _kill_tree(process: asyncio.subprocess.Process) -> None:
    """杀整个进程树：Windows 上 `claude` 是 `.cmd` 垫片 + `claude.exe` + MCP 子进程。

    **必须 await taskkill**：只 spawn 不等，任务可能在事件循环收尾时还没跑完，
    留下孤儿 `claude.exe` 继续往继承的管道里写——`pump_stdout` 读不到 EOF，
    这一轮就永远挂住（wake 142 的中断无效就是这个）。

    `process.kill()`（直接子进程兜底）放 finally：等待 taskkill 的 await 被取消
    （`CancelledError`，例如二次取消）或 taskkill 异常/OSError 时仍会同步杀直接子进程，
    取消原样向上抛出、不吞。Windows 进程树最坏退化为只杀直接子进程（与 taskkill 启动
    失败 OSError 的既有兜底同级）。
    """
    try:
        if os.name == "nt" and process.pid:
            try:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/PID",
                    str(process.pid),
                    "/T",
                    "/F",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    # taskkill 也是控制台程序：不建窗口，别让「掐断这一轮」也闪一下
                    **no_window_kwargs(),
                )
                out, err = await killer.communicate()
                logger.debug(
                    "taskkill pid=%s rc=%s %s%s",
                    process.pid,
                    killer.returncode,
                    out.decode("gbk", "replace").strip(),
                    err.decode("gbk", "replace").strip(),
                )
            except OSError as exc:
                logger.warning("taskkill 失败（pid=%s）：%s", process.pid, exc)
    finally:
        try:
            process.kill()
        except (ProcessLookupError, OSError):
            pass


async def run_cli(
    preset: CliPreset,
    prompt: str,
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_RUN_TIMEOUT_SECONDS,
) -> RunResult:
    """把 prompt 从 stdin 喂给 CLI，等它退出；超时 kill 并标记 `timed_out`。"""
    started = time.monotonic()
    merged_env = {**os.environ, **(env or {})}
    try:
        process = await asyncio.create_subprocess_exec(
            *resolve_command(preset.command),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(cwd),
            env=merged_env,
            limit=STREAM_LIMIT_BYTES,
            **no_window_kwargs(),
        )
    except FileNotFoundError as exc:
        return RunResult(
            exit_code=127,
            stdout="",
            stderr=f"命令不存在：{preset.command[0]}（{exc}）",
            duration_s=time.monotonic() - started,
        )

    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            process.communicate(prompt.encode("utf-8")), timeout=timeout
        )
        timed_out = False
    except TimeoutError:
        await _kill_tree(process)
        stdout_b, stderr_b = await process.communicate()
        timed_out = True

    return RunResult(
        exit_code=process.returncode if process.returncode is not None else -1,
        stdout=stdout_b.decode("utf-8", errors="replace"),
        stderr=stderr_b.decode("utf-8", errors="replace"),
        duration_s=time.monotonic() - started,
        timed_out=timed_out,
    )


async def run_cli_streaming(
    preset: CliPreset,
    prompt: str,
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_RUN_TIMEOUT_SECONDS,
    command: tuple[str, ...] | None = None,
    on_line: Callable[[str], Awaitable[None]] | None = None,
    on_progress: Callable[[str], Awaitable[None]] | None = None,
    on_session: Callable[[str], Awaitable[None]] | None = None,
    on_thinking: Callable[[str], Awaitable[None]] | None = None,
    on_block: Callable[[dict], Awaitable[None]] | None = None,
    cancel_check: Callable[[], Awaitable[bool]] | None = None,
    token_limit: int | None = None,
    on_usage: Callable[[TokenUsage], Awaitable[None]] | None = None,
    soft_timeout: float | None = None,
) -> RunResult:
    """同 `run_cli`，但逐行把 stdout 解析成增量/进度交给回调。

    - `command` 覆盖 preset 的默认命令（续用会话时用 `resume_command` 拼）；
    - `on_line`：可显示文本增量；
    - `on_progress`：过程提示（工具调用 / 状态）；
    - `on_session`：CLI 报出的会话号（落库供下一轮 resume）；
    - `on_thinking`：思考增量（上游自行累计/节流）；
    - `on_block`：结构化消息块（trade / quote，由 MCP 工具结果映射而来）；
    - `cancel_check`：每秒问一次「用户是否要求中断」，是就杀进程树；
    - `token_limit`：本轮 token 上限，累计用量越过就杀进程树并标 `token_cutoff`
      （只认 CLI 自报的 usage，拿不到 usage 的 CLI 这里不会误杀）；
    - `on_usage`：累计用量每次变大时回调一次（item 111 / S3 心跳进度用）：
      一轮跑 20 分钟的研究在收尾前也要能被看见烧了多少，不能只在 `wake.done` 报；
    - `soft_timeout`：非对话轮的软超时秒数（`None` = 不启用）。到点先请求 CLI 收尾
      （`terminate`）并给 `SOFT_WRAPUP_GRACE_SECONDS` 宽限；CLI 不响应才回落硬杀
      （`_kill_tree`），此时 `soft_wrapup_failed=True` 且 `timed_out=True`。软收尾成功
      时进程正常退出，`soft_timed_out=True`、`timed_out=False`——两者别混；
    - stderr 边跑边排空（否则 verbose 输出会把管道写满卡死进程），逐行转进度。
    """
    started = time.monotonic()
    merged_env = {**os.environ, **(env or {})}
    requested = command or preset.command
    logger.debug("CLI 命令解析前：%r（cli=%s cwd=%s）", requested, preset.name, cwd)
    argv = resolve_command(requested)
    logger.debug("CLI 命令解析后：%r（cli=%s）", argv, preset.name)
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []
    first_output_s: float | None = None
    cancelled = False
    soft_timed_out = False
    soft_wrapup_failed = False
    token_cutoff = False
    reported_tokens = 0
    parser = StreamParser(preset.parser)

    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(cwd),
            env=merged_env,
            limit=STREAM_LIMIT_BYTES,
            **no_window_kwargs(),
        )
    except FileNotFoundError as exc:
        # 命令没解析到（PATH 变了 / 装在了别的用户下）：把原始异常一起带出来，
        # 否则日志里只剩「命令不存在：claude」，看不出是 PATH 还是 PATHEXT 的问题。
        logger.warning("CLI 启动失败（FileNotFoundError）：%r（%s）", argv, exc)
        return RunResult(
            exit_code=127, stdout="",
            stderr=f"命令不存在：{argv[0]}（{exc}）", duration_s=0.0,
        )
    except OSError as exc:
        # Windows 的 WinError 不是 FileNotFoundError 的子类（193 = 不是有效的 Win32 程序，
        # 5 = 拒绝访问…）。以前这些会被直接抛出去，轮次连错误码都没有；这里按「没跑起来」
        # 收成 127，并保留命令 + 异常原文，daemon 据此判「上游未执行」而不是 agent 违约。
        if getattr(exc, "winerror", None) is None:
            raise
        logger.warning("CLI 启动失败（WinError %s）：%r（%s）", exc.winerror, argv, exc)
        return RunResult(
            exit_code=127, stdout="",
            stderr=f"命令无法启动：{argv[0]}（WinError {exc.winerror}：{exc}）", duration_s=0.0,
        )

    async def emit(events: list[tuple[str, object]]) -> None:
        nonlocal first_output_s
        for kind, value in events:
            if kind == "delta":
                text = str(value)
                if first_output_s is None and text.strip():
                    first_output_s = time.monotonic() - started
                if on_line is not None:
                    await on_line(text)
            elif kind == "thinking":
                if on_thinking is not None:
                    await on_thinking(str(value))
            elif kind == "block":
                if on_block is not None and isinstance(value, dict):
                    await on_block(value)
            elif kind == "progress":
                if on_progress is not None:
                    await on_progress(str(value))
            elif kind == "session" and on_session is not None:
                await on_session(str(value))

    async def pump_stdout() -> None:
        nonlocal token_cutoff, reported_tokens
        assert process.stdout is not None
        while True:
            raw = await process.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", "replace")
            stdout_chunks.append(line)
            await emit(parser.feed(line))
            # 进度上报先于硬闸：掐断前把「已经烧了多少」先交出去，收尾时才对得上账
            if on_usage is not None and parser.observed.total > reported_tokens:
                reported_tokens = parser.observed.total
                await on_usage(parser.observed)
            # 单 run 硬闸：CLI 每报一次 usage 就看一眼累计量，越过就立刻掐断，
            # 不等这一轮自己跑完（刻意的：越早掐越省）。已烧掉的部分照常上报。
            if token_limit and not token_cutoff and parser.observed.total > token_limit:
                token_cutoff = True
                logger.warning(
                    "单 run token 超限 %s > %s，掐断进程（session=%s）",
                    parser.observed.total,
                    token_limit,
                    parser.session_id or "-",
                )
                await _kill_tree(process)
                return

    async def pump_stderr() -> None:
        assert process.stderr is not None
        while True:
            raw = await process.stderr.readline()
            if not raw:
                break
            line = raw.decode("utf-8", "replace")
            stderr_chunks.append(line)
            hint = stderr_progress(line)
            if hint and on_progress is not None:
                await on_progress(hint)

    async def watch_cancel() -> None:
        nonlocal cancelled
        while True:
            await asyncio.sleep(CANCEL_POLL_SECONDS)
            try:
                requested = cancel_check is not None and await cancel_check()
            except Exception as exc:  # noqa: BLE001 - 查询失败不该杀进程，下一拍再试
                logger.debug("中断轮询失败：%s", exc)
                requested = False
            if not requested:
                continue
            cancelled = True
            await _kill_tree(process)
            # 给管道一点收尾时间；还没退出说明有孤儿进程继承了管道，再补一刀
            try:
                await asyncio.wait_for(asyncio.shield(process.wait()), timeout=5)
            except TimeoutError:
                logger.error("中断后进程仍未退出（pid=%s），再杀一次", process.pid)
                await _kill_tree(process)
            return

    watcher = asyncio.create_task(watch_cancel()) if cancel_check is not None else None

    async def watch_soft_timeout() -> None:
        """非对话轮到点先礼后兵：请求收尾 → 宽限 → 不响应才硬杀。

        只有 `soft_timeout` 非空时才建任务。到点时进程若已自己退出，这不是软超时，
        直接返回（避免把正常收尾误标成超时）。
        """
        nonlocal soft_timed_out, soft_wrapup_failed
        assert soft_timeout is not None
        await asyncio.sleep(soft_timeout)
        if process.returncode is not None:
            return
        # 先礼：请求 CLI 自行退出，给已产出的内容 flush 的机会（POSIX=SIGTERM，
        # Windows=TerminateProcess）。不 kill 进程树——子进程若还握着管道，
        # 宽限到点再回落硬杀。
        try:
            process.terminate()
        except (ProcessLookupError, OSError):
            # 到点这一刻进程已自己退出：这是正常收尾，不是软超时。
            return
        soft_timed_out = True
        logger.warning(
            "turn.soft_timeout session=%s soft=%.0fs elapsed=%.1fs hard=%.0fs："
            "到点请求收尾（非对话轮，先礼后兵）",
            parser.session_id or "-",
            soft_timeout,
            time.monotonic() - started,
            timeout,
        )
        try:
            await asyncio.wait_for(
                asyncio.shield(process.wait()), timeout=SOFT_WRAPUP_GRACE_SECONDS
            )
        except TimeoutError:
            # 软收尾失败：CLI 不响应，回落既有硬超时路径（kill 整棵进程树）。
            # 这条路径与 `except TimeoutError` 汇合到同一套记账：timed_out=True。
            soft_wrapup_failed = True
            logger.warning(
                "turn.soft_timeout 收尾失败（CLI %.0fs 内未退出），回落硬杀 session=%s",
                SOFT_WRAPUP_GRACE_SECONDS,
                parser.session_id or "-",
            )
            await _kill_tree(process)

    soft_watcher = (
        asyncio.create_task(watch_soft_timeout()) if soft_timeout is not None else None
    )
    try:
        assert process.stdin is not None
        process.stdin.write(prompt.encode("utf-8"))
        await process.stdin.drain()
        process.stdin.close()
        await asyncio.wait_for(
            asyncio.gather(pump_stdout(), pump_stderr(), process.wait()), timeout=timeout
        )
        # 软收尾成功时进程是被 terminate 掉的（returncode 非 0），但这不是硬超时；
        # 只有宽限内没退出（已回落 _kill_tree）才记成硬超时。
        timed_out = soft_wrapup_failed
    except asyncio.CancelledError:
        # 上层任务被取消（Ctrl+C / 关闭控制台 / listener 退出）：子进程必须一起收掉。
        # 只取消协程的话 CLI 还活着，它继承的管道不会关，pump 读不到 EOF——这一轮会
        # 挂到系统把整棵树杀掉（Windows 关闭控制台只给几秒），期间已产出的正文也就
        # 来不及按 partial 落库。
        try:
            await asyncio.wait_for(_kill_tree(process), timeout=5)
        except (TimeoutError, asyncio.CancelledError):
            logger.warning("取消后杀进程树超时（pid=%s）", process.pid)
        raise
    except TimeoutError:
        await _kill_tree(process)
        timed_out = True
        # 管道要排空，否则 kill 后 read 会挂住
        await asyncio.gather(pump_stdout(), pump_stderr(), return_exceptions=True)
    finally:
        if watcher is not None:
            watcher.cancel()
        if soft_watcher is not None:
            soft_watcher.cancel()
            # 等它把 soft_timed_out / soft_wrapup_failed 写稳再读；进程此时已退出
            await asyncio.gather(soft_watcher, return_exceptions=True)
    # 收尾：把还压在公告过滤器里的候选段落倒出来（真公告丢掉、普通文本放行）
    await emit(parser.flush())
    return RunResult(
        exit_code=process.returncode or 0,
        cancelled=cancelled,
        stdout="".join(stdout_chunks),
        stderr="".join(stderr_chunks),
        duration_s=time.monotonic() - started,
        timed_out=timed_out,
        soft_timed_out=soft_timed_out,
        soft_wrapup_failed=soft_wrapup_failed,
        first_output_s=first_output_s,
        session_id=parser.session_id,
        usage=dict(parser.usage),
        token_usage=parser.observed,
        token_cutoff=token_cutoff,
    )


class StreamParser:
    """把 CLI 的一行输出解析成 `(kind, value)` 序列。

    kind ∈ `delta`（可显示正文）/ `thinking`（思考增量）/ `progress`（过程提示）/
    `session`（会话号）/ `block`（结构化消息块：trade / quote）。
    """

    def __init__(self, parser: str = PARSER_RAW) -> None:
        self.parser = parser
        self.session_id = ""
        #: claude result 里的 token 用量（原样，含 total_cost_usd）
        self.usage: dict[str, float] = {}
        #: 归一后的本轮累计用量（口径见 `listener/usage.py`；未计量 = measured False）
        self.token_usage: TokenUsage = TokenUsage.unmeasured(
            "unmeasured" if parser != PARSER_RAW else "raw"
        )
        #: claude 单次 API 调用的快照（一次 agent 回合里可能调好几次模型，按次累加）
        self._call_usage: TokenUsage = TokenUsage.unmeasured()
        #: claude 没开 partial 时只有整段 `assistant`，用它兜底；已流式则忽略避免重复
        self._partial_seen = False
        #: tool_use id → {name, input}：tool_result 回来时按 id 找回工具名
        self._tool_calls: dict[str, dict] = {}
        #: 已经产出过消息块的 tool_use id（同一结果只出一张卡）
        self._blocked_tools: set[str] = set()
        #: 跨行的 CLI 公告过滤器（公告可能被 partial 模式拆成多个 delta）
        self._banner = CliBannerFilter()

    @property
    def observed(self) -> TokenUsage:
        """到目前为止看到的用量，**含还没结算的那次调用**。

        流式 usage 先落在 `_call_usage`（同一次调用的累计快照），下一次 `message_start`
        或 `result` 才结算进 `token_usage`。闸门与 `RunResult` 必须读这里：读 `token_usage`
        会漏掉「正在跑的这一轮」，单 run 上限要等这一轮结束才生效就失去意义了。
        """
        return self.token_usage.plus(self._call_usage)

    def feed(self, line: str) -> list[tuple[str, object]]:
        if not line.strip():
            return []
        if _is_acp_notice(line):
            return []
        if self.parser == PARSER_CLAUDE:
            events = self._feed_claude(line)
        elif self.parser == PARSER_CODEX:
            events = self._feed_codex(line)
        else:
            text = _delta_of(line)
            events = [("delta", text)] if text else []
        return _clean_deltas(events, self._banner)

    def flush(self) -> list[tuple[str, object]]:
        """收尾：把还压着的候选段落判掉（真公告就丢，普通文本原样交出）。

        `feed` 为防漏剥会缓冲「段首像 `Warning:` 但还没到段落结尾」的内容，进程
        结束时必须倒出来，否则最后一段正文会被吞。
        """
        return [
            ("delta" if piece_kind == "text" else "progress", piece)
            for piece_kind, piece in self._banner.flush()
        ]

    # -- claude stream-json --------------------------------------------

    def _feed_claude(self, line: str) -> list[tuple[str, object]]:
        text = line.strip()
        if not text.startswith("{"):
            return [("delta", line)]
        try:
            obj = json.loads(text)
        except ValueError:
            return [("delta", line)]
        if not isinstance(obj, dict):
            return []

        kind = obj.get("type")
        if kind == "system":
            subtype = obj.get("subtype")
            if subtype == "init":
                sid = str(obj.get("session_id") or "")
                events: list[tuple[str, object]] = [("progress", "已启动")]
                if sid:
                    self.session_id = sid
                    events.insert(0, ("session", sid))
                return events
            return []
        if kind == "stream_event":
            return self._feed_stream_event(obj.get("event") or {})
        if kind == "assistant":
            return self._feed_assistant(obj.get("message") or {})
        if kind == "user":
            return self._feed_user(obj.get("message") or {})
        if kind == "result":
            sid = str(obj.get("session_id") or "")
            if sid:
                self.session_id = sid
            # 最后一次调用的快照还没结算进本轮（没有下一条 message_start 了）
            self.token_usage = self.token_usage.plus(self._call_usage)
            self._call_usage = TokenUsage.unmeasured()
            self._collect_usage(obj)
            if self._partial_seen:
                return []
            result = obj.get("result")
            return [("delta", result)] if isinstance(result, str) and result else []
        return []

    def _collect_usage(self, obj: dict) -> None:
        """收 result 事件的 usage/cost。

        result 是**整轮**的权威终值（一次 agent 回合里可能调了好几次模型，各项是总和），
        所以和流式攒下来的值取逐项较大者：既有实时闸门要的快照，又不会被中途的快照低估。
        """
        usage = obj.get("usage")
        if isinstance(usage, dict):
            for key in ("input_tokens", "output_tokens"):
                value = usage.get(key)
                if isinstance(value, (int, float)):
                    self.usage[key] = float(value)
            cached = usage.get("cache_read_input_tokens")
            if isinstance(cached, (int, float)):
                self.usage["cache_read_input_tokens"] = float(cached)
            self.token_usage = self.token_usage.grown(
                TokenUsage.from_raw(CLI_CLAUDE, usage, source="claude-result")
            )
        cost = obj.get("total_cost_usd")
        if isinstance(cost, (int, float)):
            self.usage["total_cost_usd"] = float(cost)

    # -- codex `exec --json` -------------------------------------------

    def _feed_codex(self, line: str) -> list[tuple[str, object]]:
        """`codex exec --json` 的 JSONL 事件流（实测 codex-cli 0.171.0）。

        事件：`thread.started`（会话号）/ `item.started|item.updated|item.completed`
        （每项一个 item，agent 正文在 `item.completed` 且 `item.type == "agent_message"`）/
        `turn.completed`（带 `usage`，**是整条 thread 的累计值**，所以只能取大不能相加）/
        `turn.failed` / `error`（读 stderr 那行人类可读的错）。
        """
        text = line.strip()
        if not text.startswith("{"):
            return [("delta", line)] if text else []
        try:
            obj = json.loads(text)
        except ValueError:
            return [("delta", line)]
        if not isinstance(obj, dict):
            return []
        kind = obj.get("type")
        if kind == "thread.started":
            sid = str(obj.get("thread_id") or "")
            if not sid:
                return []
            self.session_id = sid
            return [("session", sid), ("progress", "已启动")]
        if kind == "item.completed":
            item = obj.get("item") or {}
            if not isinstance(item, dict):
                return []
            itype = item.get("type")
            if itype == "agent_message":
                value = item.get("text")
                return [("delta", value)] if isinstance(value, str) and value else []
            if itype == "reasoning":
                value = item.get("text")
                return [("thinking", value)] if isinstance(value, str) and value else []
            # 命令执行/文件编辑等：只报一行过程提示，正文别混进对话
            label = item.get("command") or itype
            return [("progress", f"{itype or '工具'}：{label}")] if itype else []
        if kind == "turn.completed":
            usage = obj.get("usage")
            if isinstance(usage, dict):
                self.token_usage = self.token_usage.grown(
                    TokenUsage.from_raw(CLI_CODEX, usage, source="codex-turn")
                )
            return []
        if kind == "turn.failed":
            err = obj.get("error") or {}
            message = err.get("message") if isinstance(err, dict) else None
            return [("progress", f"失败：{message or 'codex 报错'}")]
        if kind == "error":
            message = obj.get("message")
            return [("progress", f"失败：{message or 'codex 报错'}")]
        return []

    def _feed_stream_event(self, event: dict) -> list[tuple[str, object]]:
        etype = event.get("type")
        if etype == "message_start":
            # 一次 API 调用开始：把上一次调用的量结算进本轮，再开新的一次。
            # 单次调用内的 usage 是累计快照（取大），跨调用才是相加。
            self.token_usage = self.token_usage.plus(self._call_usage)
            message = event.get("message") or {}
            usage = message.get("usage") if isinstance(message, dict) else None
            self._call_usage = TokenUsage.from_raw(
                CLI_CLAUDE, usage if isinstance(usage, dict) else None, source="claude-stream"
            )
            return []
        if etype == "message_delta":
            usage = event.get("usage")
            if isinstance(usage, dict):
                self._call_usage = self._call_usage.grown(
                    TokenUsage.from_raw(CLI_CLAUDE, usage, source="claude-stream")
                )
            return []
        if etype == "content_block_delta":
            delta = event.get("delta") or {}
            dtype = delta.get("type")
            if dtype == "text_delta":
                piece = str(delta.get("text") or "")
                if not piece:
                    return []
                self._partial_seen = True
                return [("delta", piece)]
            if dtype == "thinking_delta":
                piece = str(delta.get("thinking") or "")
                return [("thinking", piece)] if piece else []
            return []
        if etype == "content_block_start":
            block = event.get("content_block") or {}
            if block.get("type") == "tool_use":
                self._remember_tool_use(block)
                return [("progress", f"调用 {block.get('name') or '工具'}")]
            return []
        return []

    def _feed_assistant(self, message: dict) -> list[tuple[str, object]]:
        """整段 assistant 消息：补全 tool_use 入参；无 partial 时兜底正文。"""
        out: list[tuple[str, object]] = []
        for block in message.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                # partial 模式下 content_block_start 只有空 input，这里补全
                self._remember_tool_use(block)
            elif block.get("type") == "text" and not self._partial_seen:
                value = block.get("text")
                if isinstance(value, str) and value:
                    out.append(("delta", value))
        return out

    def _feed_user(self, message: dict) -> list[tuple[str, object]]:
        """工具结果：把 MCP 的 `{fact,gap,evidence,as_of}` 映射成消息块。"""
        out: list[tuple[str, object]] = []
        for block in message.get("content") or []:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            tool_id = str(block.get("tool_use_id") or "")
            call = self._tool_calls.get(tool_id)
            if call is None or tool_id in self._blocked_tools:
                continue
            card = block_from_tool_result(
                str(call.get("name") or ""),
                _tool_result_text(block.get("content")),
                tool_use_id=tool_id,
            )
            if card is not None:
                self._blocked_tools.add(tool_id)
                out.append(("block", card))
        return out

    def _remember_tool_use(self, block: dict) -> None:
        tool_id = str(block.get("id") or "")
        if not tool_id:
            return
        call = self._tool_calls.setdefault(tool_id, {})
        if block.get("name"):
            call["name"] = str(block["name"])
        if isinstance(block.get("input"), dict) and block["input"]:
            call["input"] = block["input"]


#: 工具名可能带 MCP 前缀（`mcp__ashare-arena__quote_get`）或点号（`quote.get`）
def normalize_tool_name(name: str) -> str:
    tail = name.rsplit("__", 1)[-1].strip()
    return tail.replace(".", "_")


def _tool_result_text(content: object) -> str:
    """tool_result.content 可能是字符串或 `[{type:text,text}]` 列表。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            str(item.get("text") or "")
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        return "\n".join(part for part in parts if part)
    return ""


#: 出卡工具：行情 / 委托（其余工具调用只显示进度，不生成块）
QUOTE_TOOLS = frozenset({"quote_get"})
TRADE_TOOLS = frozenset({"order_place", "order_cancel"})

#: 同码消歧 gap 前缀：命中说明这条 `fact` 不是调用方要的那个标的（index.code = 纯指数
#: 代码、code.ambiguous = 与指数撞码的个股）。卡片上只有一个名字，写不下提示，宁可不
#: 出卡——item 263 里 000001 被查成平安银行，卡片就挂在「上证」那一行下面。
AMBIGUOUS_INDEX_GAP_PREFIXES: tuple[str, ...] = ("code.ambiguous:", "index.code:")


def block_from_tool_result(
    tool_name: str, text: str, *, tool_use_id: str = ""
) -> dict | None:
    """MCP 工具结果 → 消息块（`trade` / `quote`）；不是这两类或数据不全返回 None。

    统一信封是 `{fact, gap, evidence, as_of}`，取 `fact`；`kline_get` / `order_query`
    这类列表结果暂不出卡（口径不统一，先不做），只保留单条行情与单笔委托。
    信封 gap 带同码消歧提示时不出行情卡：那张卡会把「平安银行」挂到问指数的人眼前。
    """
    tool = normalize_tool_name(tool_name)
    if tool not in QUOTE_TOOLS and tool not in TRADE_TOOLS:
        return None
    envelope = _parse_envelope(text)
    if envelope is None:
        return None
    payload = envelope["fact"]
    if tool in QUOTE_TOOLS and (envelope["gap"] or "").startswith(AMBIGUOUS_INDEX_GAP_PREFIXES):
        return None
    if tool in QUOTE_TOOLS:
        code = str(payload.get("code") or "")
        if not code:
            return None
        return {
            "type": "quote",
            "tool_use_id": tool_use_id,
            "code": code,
            "name": payload.get("name") or "",
            "price": payload.get("price"),
            "change_pct": payload.get("change_pct"),
            "prev_close": payload.get("prev_close"),
            "limit_up": payload.get("limit_up"),
            "limit_down": payload.get("limit_down"),
            "as_of": _iso(payload.get("as_of")),
            "source": payload.get("source") or "",
        }
    order_id = payload.get("id")
    if order_id is None:
        return None
    return {
        "type": "trade",
        "tool_use_id": tool_use_id,
        "order_id": order_id,
        "code": payload.get("code") or "",
        "name": payload.get("name") or "",
        "side": payload.get("side") or "",
        "price": payload.get("price"),
        "qty": payload.get("qty"),
        "filled_qty": payload.get("filled_qty"),
        "avg_fill_price": payload.get("avg_fill_price"),
        "status": payload.get("status") or "",
        "reason": payload.get("reason") or "",
        "as_of": _iso(payload.get("filled_at") or payload.get("submitted_at")),
    }


def _parse_envelope(text: str) -> dict | None:
    """解析 MCP 返回的统一信封，返回 `{"fact": dict, "gap": str | None}`。

    没有 fact（拒单/缺数据）返回 None。裸对象（没有 `fact` 键）当作 fact 本身、gap 为空，
    兼容老工具。gap 要给调用方看：同码消歧提示就写在里面（item 263）。
    """
    text = text.strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    if "fact" in obj:
        fact = obj.get("fact")
        gap = obj.get("gap")
    else:
        fact, gap = obj, None
    if fact is None:
        return None
    if isinstance(fact, list):
        fact = fact[0] if fact else None
    if not isinstance(fact, dict):
        return None
    return {"fact": fact, "gap": gap if isinstance(gap, str) else None}


def _iso(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


#: CLI stderr 里的工具/hook 行 → 人话进度（不同 CLI 前缀不同，认不出就丢）
_STDERR_HINTS: tuple[tuple[str, str], ...] = (
    ("hook: PreToolUse", "工具前置检查"),
    ("hook: PostToolUse", "工具执行完成"),
    ("mcp: ", "调用 MCP 工具"),
)


def stderr_progress(line: str) -> str:
    """把 stderr 的一行映射成进度提示；噪声行返回空串。"""
    text = line.strip()
    if not text:
        return ""
    for prefix, label in _STDERR_HINTS:
        if prefix in text:
            detail = text.split(prefix, 1)[1].strip(" :")
            return f"{label} {detail}".strip()[:200]
    return ""


def _delta_of(line: str) -> str:
    """从 CLI 的一行里抠出可显示的增量。"""
    text = line.strip()
    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except ValueError:
            return line
        for key in ("delta", "text", "content", "message"):
            value = obj.get(key)
            if isinstance(value, str) and value:
                return value
        return ""
    return line


# -- ACP 噪音过滤（外部上下文插件的运维告警，不属于 agent 正文）-------------------

#: 整行丢弃：ACP 插件把压缩/缓存告警当纯文本行打到 stdout
_ACP_LINE_PREFIXES = ("📦 [ACP]", "❌ [ACP]", "[ACP]", "[ACP ")

#: `<acp …>` / `</acp>` / 裸 `<acp`：属性里可能含 `>` 以外任意字符；
#: 不跨行匹配，避免半截标签吃掉后面的正文
_ACP_TAG_RE = re.compile(r"</?acp(?![A-Za-z0-9_-])(?:[ \t][^<>\n]*)?>?")

#: 信封开标签被流式截断后留在行首的残片：`tokens="95" type="text" time="…">`
#: （时间可能被截断，`[^"]*` 宽松匹配；不匹配就原样保留）
_ACP_ENVELOPE_RE = re.compile(
    r'^[ \t]*tokens="\d+"[ \t]+type="[^"]*"[ \t]+time="[^"]*">', re.MULTILINE
)


def _is_acp_notice(line: str) -> bool:
    """整行是否 ACP 插件的运维告警行（这类行不产生任何 delta）。"""
    return line.strip().startswith(_ACP_LINE_PREFIXES)


def _strip_acp_noise(text: str) -> str:
    """剥掉 delta 文本里的 ACP 信封标签与行首残片；没命中就原样返回。

    只动明确的 ACP 标记，正文中的表格 `|`、代码块、普通 `<` 符号一概不碰——
    宁可漏剥也不吃真实内容。
    """
    if not text:
        return text
    # `</acp>` 连同它后面的空白一起去掉，避免正文里留空行
    cleaned = re.sub(r"</acp\s*>\s*", "", text)
    cleaned = _ACP_TAG_RE.sub("", cleaned)
    cleaned = _ACP_ENVELOPE_RE.sub("", cleaned)
    if cleaned == text:
        return text
    return cleaned.strip()


def _clean_deltas(
    events: list[tuple[str, object]], banner: CliBannerFilter | None = None
) -> list[tuple[str, object]]:
    """所有 delta 的统一出口：剥 ACP 噪音与 CLI 自带公告，剥完为空则丢弃该条事件。

    `banner` 是按 run 复用的流式过滤器（`listener/banner.py`）：CLI 的 delta 可能逐
    token 到，公告会被拆开，所以状态要跨行保持。命中公告时产出一条 `progress`
    （「已忽略 CLI 公告」），不合流成正文，也不静默消失。
    """
    out: list[tuple[str, object]] = []
    for kind, value in events:
        if kind == "delta":
            text = _strip_acp_noise(str(value))
            if not text:
                continue
            if banner is None:
                out.append((kind, text))
                continue
            for piece_kind, piece in banner.feed(text):
                out.append(("delta" if piece_kind == "text" else "progress", piece))
            continue
        out.append((kind, value))
    return out
