"""ACP 传输层：把 `claude-agent-acp` / `codex-acp` 接成和 CLI 一样的一轮唤醒。

为什么手写 JSON-RPC 而不引入 `agent-client-protocol` SDK：listener 分发包只带 httpx
（`bundle.REQUIREMENTS`），多一个运行依赖就多一处「用户机器上装不上」的风险；ACP v1
的 client 侧只有 initialize / session/new / session/load / session/prompt 四个请求和两类通知，
一百多行就够，且能精确控制超时、取消、权限应答（`docs/agent-bridge.md`）。

**怎么启用**：transport 默认 `auto`（`detect.resolve_transport`）——探测到 adapter 就走
本模块，探测不到/起不来由 daemon 降级 cli 并把原因写进该轮 progress；显式
`--transport acp` 时 adapter 缺失是**该轮错误**（不降级），`--transport cli` 则永不尝试 ACP。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.agent.domain.local_tools import LOCAL_TOOLS_DISABLED_HINT
from app.agent.domain.web_gate import (
    WEB_DISABLED_HINT,
    is_web_tool_name,
)
from app.agent.listener import __version__
from app.agent.listener.acp.codex_mcp import avoid_mcp_name_conflict
from app.agent.listener.banner import CliBannerFilter
from app.agent.listener.prompt import (
    SYSTEM_CHANNEL_ACP_NEW,
    SYSTEM_CHANNEL_INLINE,
    SYSTEM_CHANNEL_REUSED,
    PromptSystemUnavailable,
    SystemPromptState,
    system_prompt_channel,
)
from app.agent.listener.runner import (
    CANCEL_POLL_SECONDS,
    CHAT_DISALLOWED_TOOLS,
    DEFAULT_RUN_TIMEOUT_SECONDS,
    SOFT_WRAPUP_GRACE_SECONDS,
    STREAM_LIMIT_BYTES,
    RunResult,
    _kill_tree,
    block_from_tool_result,
    normalize_tool_name,
    stderr_progress,
)
from app.agent.listener.usage import TokenUsage
from app.agent.listener.windowless import no_window_kwargs
from app.shared.net.ssrf import resolve_block_reason

logger = logging.getLogger(__name__)

#: ACP 协议版本：只实现 v1（v2 仍是 Preview，不声明即不会被协商）
ACP_PROTOCOL_VERSION = 1
#: 握手（initialize / session/new）阈值：adapter 起不来不该让用户等满整轮 run_timeout。
#: 这一段包含进程启动，慢机器上偶尔要几秒，所以只覆盖「第一次说话」。
HANDSHAKE_TIMEOUT_SECONDS = 60.0
#: `session/load` 阈值：每个 RPC 各自 `wait_for` 一次、各拿一份完整预算，与握手互不扣减；
#: 拆成独立常量是为了能单独调/单独测，默认值仍与握手阈值相同。
SESSION_LOAD_TIMEOUT_SECONDS = 60.0
#: 已发 session/cancel 后等 adapter 自己收尾的宽限期
CANCEL_GRACE_SECONDS = 5.0
#: stderr 只留这么多（写日志/事件用），避免 adapter 刷屏吃内存
MAX_STDERR_CHARS = 64_000
#: 单条工具结果正文上限（事件 payload 是 JSONB，别把整篇文件塞进去）
MAX_TOOL_RESULT_CHARS = 6_000
#: `source_event_id` 列上限 200
MAX_SOURCE_ID_CHARS = 200

TextSink = Callable[[str], Awaitable[None]]
JsonSink = Callable[[dict[str, Any]], Awaitable[None]]
UsageSink = Callable[[TokenUsage], Awaitable[None]]
#: 通道决定后的回调（item 227/243）：通道 + 本轮实际用的会话 + load 是否失败。
#: 与 `listener.transport.SystemPromptSink` 同形——那条是边界层的定义，这里不能反向
#: 导入（`listener → acp` 单向），所以各自声明一份。
SystemPromptSink = Callable[[SystemPromptState], Awaitable[None]]


def supports_system_prompt_append(capabilities: object) -> bool:
    """adapter 是否声明支持把静态段追加进 system 提示词（item 227）。

    输入是 `initialize` 结果里的 `agentCapabilities.sessionCapabilities`。
    `claude-agent-acp` / `codex-acp` 都在这里广播 `systemPrompt` 能力，但形状不同：

    - `codex-acp` 2.11.0：`{"systemPrompt": {}}`——**空对象，没有 `mode`**。能力键
      存在即表示 adapter 认这个参数，且 codex-acp 的校验器只接受 `mode: "append"`。
    - `claude-agent-acp`：`{"systemPrompt": {"mode": {"override": {}}}}`——广播的是
      override 能力，但实测接受 append。我们**只用 append**：override 会顶掉 agent
      自带的 preset，绝不能用。

    判据（按 ACP 语义，不自己发明）：

    1. 没有 `sessionCapabilities` 或里面没有 `systemPrompt` 键 → 不支持。
    2. `systemPrompt` 是 `None` 或不是 Mapping → 不支持。
    3. `systemPrompt` 是 Mapping：
       - 没有 `mode` 键 → 支持 append（codex 的形状）。
       - `mode` 是 Mapping → 支持 append（含 `append` 最好；只含 `override` 也按
         append 试，理由同上；其它键同样尝试）。
       - `mode` 是别的类型（字符串、列表…）→ 支持 append，但记一条「形状未知」的
         warning：这是**尽力而为**，不是确定的协议承诺。

    **探测到「可能不支持」时不直接放弃**：照常发 append，只有 adapter 真的拒绝才
    降级（见 `run_acp_streaming` 里「pop 掉 systemPrompt 重试一次」）。可选通道永远
    不能把整轮对话弄失败。
    """
    if not isinstance(capabilities, Mapping):
        return False
    session_capabilities = capabilities.get("sessionCapabilities")
    if not isinstance(session_capabilities, Mapping):
        return False
    if "systemPrompt" not in session_capabilities:
        return False
    system_prompt = session_capabilities.get("systemPrompt")
    if not isinstance(system_prompt, Mapping):
        return False
    if "mode" not in system_prompt:
        # `{"systemPrompt": {}}`（codex 的真实形状）：键存在即认这个参数
        return True
    mode = system_prompt.get("mode")
    if isinstance(mode, Mapping):
        return True
    logger.warning(
        "ACP adapter 的 systemPrompt 能力形状未知（mode=%r），按 append 尝试",
        mode,
    )
    return True


def system_prompt_params(static_text: str) -> dict[str, Any]:
    """`session/new` 的 `systemPrompt` 参数（ACP v1 append 模式）。

    **只在新建会话时带一次**：会话里已经有的 system 段不在 `session/load` /
    `session/prompt` 里重复发——重复发会改写前缀，把服务端的 prefix cache 打断。
    配置变了靠 `rebuild_key` 换新会话（`acp/session_reuse.py`）。

    `content` 不能为空——空列表会被 adapter 判 `invalidParams`，所以调用方只在
    static 非空时才带这个字段。
    """
    return {
        "mode": "append",
        "content": [{"type": "text", "text": static_text}],
    }


class AcpProtocolError(RuntimeError):
    """adapter 不按协议回应（握手失败、session 建立失败等）。"""


class AcpAdapterExited(RuntimeError):
    """adapter 在响应前退出。"""


class AcpReuseTimeout(RuntimeError):
    """`session/load` 超时：adapter 可能已经卡住，本进程不再可信。

    由 daemon 换一个新进程、不带复用号重跑本轮（复用只是优化，不能把轮次拖死）。
    """


class _AcpHandshakeTimeout(TimeoutError):
    """握手（initialize / session/new）超时，带阶段与本次预算。

    每个握手 RPC 各自 `wait_for` 一次、各拿一份完整预算，不存在「扣掉前面用掉的
    剩余时间」。区分出这个类型只为一件事：收场日志能准确写清是哪一段超时，不会把
    `on_progress` / `on_system_prompt` 这类回调抛出的 TimeoutError 误标成握手。
    """

    def __init__(self, phase: str, budget: float) -> None:
        super().__init__(f"{phase} 未在 {budget:.1f}s 内返回")
        self.phase = phase
        self.budget = budget


async def _wait_handshake(awaitable: Awaitable[Any], *, phase: str, budget: float) -> Any:
    """等一个握手 RPC：超时转成带阶段的 `_AcpHandshakeTimeout`，时限本身不动。"""
    try:
        return await asyncio.wait_for(awaitable, timeout=budget)
    except TimeoutError as exc:
        raise _AcpHandshakeTimeout(phase, budget) from exc


class _AcpRpcError(RuntimeError):
    def __init__(self, method: str, error: Mapping[str, Any]) -> None:
        self.code = error.get("code")
        message = str(error.get("message") or error)
        super().__init__(f"{method} 失败：{message}")


# ---------------------------------------------------------------- MCP 挂载


def arena_mcp_servers(
    base_url: str, api_key: str = "", session_id: str = "", *, name: str | None = None
) -> list[dict[str, Any]]:
    """把竞技场的远程 MCP（streamable HTTP）转成 ACP 的 `mcpServers` 形状。

    ACP v1 的 HTTP/SSE MCP 声明是 `{type, name, url, headers:[{name,value}]}`；
    与 `claude_session_args` 里 `--mcp-config` 的 JSON 保持同一份端点/头。
    名字默认取 `mcp_names.BASE_MCP_NAME`（bootstrap 也读同一处，别另写字面量）。
    """
    from app.agent.listener.acp.mcp_names import BASE_MCP_NAME

    headers: list[dict[str, str]] = []
    if api_key:
        headers.append({"name": "Authorization", "value": f"Bearer {api_key}"})
    if session_id:
        headers.append({"name": "X-Arena-Session", "value": session_id})
    return [
        {
            "type": "http",
            "name": name or BASE_MCP_NAME,
            "url": base_url.rstrip("/") + "/mcp",
            "headers": headers,
        }
    ]


# ---------------------------------------------------------------- 密钥打码

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"sk-[A-Za-z0-9_\-]{6,}"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}"),
    re.compile(r"(?i)((?:api[_-]?key|apikey)[\"']?\s*[:=]\s*[\"']?)[^\s\"',}]{6,}"),
)


def redact_secrets(text: str) -> str:
    """日志/事件里一律打码 apikey（错误信息可能夹带命令行或配置片段）。"""
    out = text
    for pattern in _SECRET_PATTERNS:
        out = pattern.sub(
            lambda match: (match.group(1) if match.lastindex else "") + "***", out
        )
    return out


# ---------------------------------------------------------------- 工具与权限

_TOOL_KINDS: dict[str, str] = {
    "read": "read",
    "search": "other",
    "edit": "write",
    "delete": "write",
    "move": "write",
    "execute": "exec",
    "fetch": "other",
    "think": "other",
    "other": "other",
}
#: 默认放行（item 242，owner 2026-11-26）：不再按 ACP 工具 kind 拒绝本地能力。
#: 需要收紧时不要把这里改成非空——那是运行时策略，走 `local_tools_policy(False)`。
_DENY_ACP_KINDS: frozenset[str] = frozenset()

#: 收紧模式仍然拒绝的 ACP 工具类别（等价于旧的「全禁」）。
LOCKED_ACP_KINDS = frozenset(
    {"read", "edit", "delete", "move", "execute", "search", "fetch"}
)

#: ACP `ToolCallStatus` 里的终态：工具不会再有后续 update
_TERMINAL_TOOL_STATUS = frozenset({"completed", "failed"})

#: adapter 自己的生命周期步骤（不是 agent 调的工具），`call_id` / 名字的前缀：
#: codex-acp 报 MCP 启动用的就是 `mcp_startup.ashare-arena.<uuid>`（2026-11-25 实测）
_INTERNAL_STEP_PREFIXES = ("mcp_startup",)
#: 内部步骤 progress 文案里摘要的截断长度：进度行只值一行
_INTERNAL_STEP_SUMMARY_CHARS = 160


def _is_adapter_internal_step(call_id: str, name: str) -> bool:
    return any(
        value.startswith(prefix)
        for value in (call_id, name)
        for prefix in _INTERNAL_STEP_PREFIXES
    )


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _tool_status_of(status: str) -> str:
    """ACP 状态 → 前端卡片状态。

    `completed`/`failed` 必须映射成终态而不是 `pending`：codex-acp 2.11 对 MCP startup、
    图片查看、上下文压缩这类一次性工具只发一帧带终态的 `tool_call`，不再补
    `tool_call_update`；映射成 `pending` 会让卡片永远转圈（2026-11-24 真实故障）。
    """
    if status == "completed":
        return "ok"
    if status == "failed":
        return "error"
    return "running" if status in ("in_progress", "running") else "pending"


def tool_name_of(call: Mapping[str, Any]) -> str:
    """从 ACP 的 toolCall 里挖出**原始工具名**（title 只是人类可读描述）。"""
    meta = call.get("_meta")
    if isinstance(meta, Mapping):
        for provider in ("claudeCode", "codex"):
            inner = meta.get(provider)
            if not isinstance(inner, Mapping):
                continue
            for key in ("toolName", "tool_name", "name"):
                value = inner.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    for key in ("toolName", "tool_name", "name"):
        value = call.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    raw_input = call.get("rawInput")
    if isinstance(raw_input, Mapping):
        value = raw_input.get("toolName") or raw_input.get("name")
        if isinstance(value, str) and value.strip():
            return value.strip()
    title = call.get("title")
    return title.strip() if isinstance(title, str) else ""


def _mcp_ref(name: str) -> dict[str, str] | None:
    """`mcp__server__tool` → `{server, tool}`；不是 MCP 工具返回 None。"""
    if not name.startswith("mcp__"):
        return None
    parts = name.split("__")
    if len(parts) < 3 or not parts[1] or not parts[2]:
        return None
    return {"server": parts[1], "tool": "__".join(parts[2:])}


def _matches_disallowed(raw: str, disallowed: Sequence[str]) -> bool:
    low = raw.strip().lower()
    if not low:
        return False
    normalized = normalize_tool_name(low).lower()
    for bad in disallowed:
        want = bad.lower()
        if normalized == want or low == want:
            return True
        # ACP 的 title 常是「Bash: 执行 ...」「Read file」这种描述，按词首匹配
        if low.startswith((want + " ", want + ":", want + "(")):
            return True
    return False


def is_web_call(call: Mapping[str, Any]) -> bool:
    """这个工具调用是不是出网工具（WebSearch / WebFetch）。"""
    return is_web_tool_name(tool_name_of(call))


def is_web_fetch_call(call: Mapping[str, Any]) -> bool:
    return normalize_tool_name(tool_name_of(call)).lower() == "webfetch"


def web_url_of(call: Mapping[str, Any]) -> str:
    """WebFetch 的目标 URL（ACP `rawInput.url`）；没有就返回空串。"""
    raw_input = call.get("rawInput")
    if isinstance(raw_input, Mapping):
        for key in ("url", "href"):
            value = raw_input.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


#: WebFetch 没有可检查的 URL 时的拒因：SSRF 检查做不了就不放行（宁可不出网）。
MISSING_WEB_URL_REASON = (
    "WebFetch 请求里读不到目标 URL，无法做 SSRF 检查，已拒绝"
)


async def web_call_block_reason(
    call: Mapping[str, Any], *, allow_web: bool
) -> str:
    """web 调用该不该拒；返回空串表示放行。

    三层：这个 agent 的出网开关（`agent.allow_web`，缺行=开）→ 目标级 SSRF 检查
    （只对 WebFetch）→ 放行。开关是 owner 逐 agent 的下放，但**打开它不放宽下面
    两层**：内网 / 云元数据地址一律拒。与本地工具策略正交：本地工具关掉时 web 也关，
    但 web 关掉不影响本机读写。
    """
    if not is_web_call(call):
        return ""
    if tool_name_of(call).lower().startswith("mcp__"):
        # MCP 工具始终放行（权限在服务端按 apikey/mandate 判定）；只有内建的
        # WebFetch/WebSearch 走这道闸。
        return ""
    if not allow_web:
        return WEB_DISABLED_HINT
    if not is_web_fetch_call(call):
        return ""
    url = web_url_of(call)
    if not url:
        return MISSING_WEB_URL_REASON
    reason = await resolve_block_reason(url)
    return f"WebFetch 目标被拒绝：{reason}" if reason else ""


def local_tools_policy(
    local_tools_allowed: bool,
) -> tuple[tuple[str, ...], frozenset[str]]:
    """本轮工具闸口的 `(disallowed, deny_kinds)`。

    - 放行（默认）：两边都空，ACP 的 `session/request_permission` 一律选 `allow_once`；
    - 关闭：回到 item 242 之前的「全禁」——内置工具按名字拒、ACP 按 kind 拒。
    """
    if local_tools_allowed:
        return (), _DENY_ACP_KINDS
    return CHAT_DISALLOWED_TOOLS, LOCKED_ACP_KINDS


def tool_allowed(
    call: Mapping[str, Any],
    *,
    disallowed: Sequence[str] = (),
    deny_kinds: Collection[str] = _DENY_ACP_KINDS,
    allow_web: bool = False,
) -> bool:
    """这一个工具调用是否允许：MCP 工具始终放行，内置工具按本轮策略判定。

    web 是这个 agent 自己的开关（`agent.allow_web`，片 D 下放，缺行=开）：关闭时
    WebSearch / WebFetch 直接拒；打开时仍走目标级 SSRF 检查（见 `web_call_block_reason`），
    再叠加本地工具策略（本地工具关掉时 web 也一并关）。
    """
    name = tool_name_of(call)
    if name.lower().startswith("mcp__"):
        return True
    if is_web_tool_name(name) and not allow_web:
        return False
    if _matches_disallowed(name, disallowed):
        return False
    kind = str(call.get("kind") or "").lower()
    return kind not in deny_kinds


def permission_outcome(
    params: Mapping[str, Any],
    *,
    disallowed: Sequence[str] = (),
    deny_kinds: Collection[str] = _DENY_ACP_KINDS,
    allow_web: bool = False,
    web_reason: str = "",
) -> dict[str, Any]:
    """构造 `session/request_permission` 的 result（独立函数，便于单测）。

    允许的工具选 `allow_once`，禁的工具选 `reject_once`；adapter 没给一次性选项时
    允许退到 `allow`/`reject`，但**不允许**把「拒绝」降级成 `allow_always`。
    一个可用选项都没有时回 `cancelled`（等价于不授权）。

    `web_reason` 非空表示调用方已判定该 web 调用必须拒（SSRF / 出网关闭），
    即使 `allow_web=True` 也拒——SSRF 是目标级判定，不是开关级判定。
    """
    call = params.get("toolCall")
    if not isinstance(call, Mapping):
        call = {}
    allowed = (not web_reason) and tool_allowed(
        call, disallowed=disallowed, deny_kinds=deny_kinds, allow_web=allow_web
    )
    wanted = ("allow_once", "allow") if allowed else ("reject_once", "reject_always", "reject")
    options = params.get("options")
    if isinstance(options, Sequence):
        for kind in wanted:
            for option in options:
                if not isinstance(option, Mapping):
                    continue
                if str(option.get("kind") or "") != kind:
                    continue
                option_id = option.get("optionId")
                if isinstance(option_id, str) and option_id:
                    return {"outcome": {"outcome": "selected", "optionId": option_id}}
    return {"outcome": {"outcome": "cancelled"}}


# ---------------------------------------------------------------- 事件归一化

_STOP_REASON_ALIASES: dict[str, str] = {
    "end_turn": "end_turn",
    "max_tokens": "max_tokens",
    "max_token": "max_tokens",
    "refusal": "refusal",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "error": "error",
    "timeout": "timeout",
}


def map_stop_reason(
    raw: Any, *, timed_out: bool = False, cancelled: bool = False
) -> str:
    if timed_out:
        return "timeout"
    if cancelled:
        return "cancelled"
    return _STOP_REASON_ALIASES.get(str(raw or "").strip().lower(), "end_turn")


def classify_error(message: str) -> str:
    """把 adapter 的错误文本归到事件 schema 的 code 里。"""
    low = message.lower()
    if any(
        key in low
        for key in (
            "auth",
            "login",
            "log in",
            "logged",
            "credential",
            "unauthorized",
            "401",
            "api key",
            "not signed",
        )
    ):
        return "auth"
    if any(key in low for key in ("rate limit", "ratelimit", "429", "too many request")):
        return "rate_limit"
    if any(key in low for key in ("timeout", "timed out")):
        return "timeout"
    return "protocol"


def _int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _content_text(content: Any) -> str:
    """ACP ContentBlock（content / rawOutput）→ 纯文本。"""
    if isinstance(content, str):
        return content
    if isinstance(content, Mapping):
        if content.get("type") == "text":
            return str(content.get("text") or "")
        if "content" in content:
            return _content_text(content.get("content"))
        return ""
    if isinstance(content, (list, tuple)):
        return "".join(_content_text(item) for item in content)
    return ""


@dataclass(slots=True)
class AcpEvent:
    kind: str
    payload: dict[str, Any]
    native_id: str


class AcpMapper:
    """`session/update` → turn 事件（纯函数式，喂构造数据即可单测）。

    `agent_message_chunk` 里混进 CLI 自带公告是常态（claude-agent-acp 原样转发
    assistant 文本流，见 `listener/banner.py`），所以在**进入事件之前**剥掉：
    公告那段不产 `text`，只产一条 `progress` 留痕。CLI 传输走 `StreamParser` 的
    同一个过滤器，两条链路各一个入口、共用一套判定。
    """

    def __init__(self, provider: str) -> None:
        self.provider = provider
        self._counts: dict[str, int] = {}
        self._tool_names: dict[str, str] = {}
        self._tool_meta: dict[str, dict[str, Any]] = {}
        self._tool_updates: dict[str, int] = {}
        self._banner = CliBannerFilter()
        self._internal_steps: set[str] = set()
        self.cost_usd: float = 0.0

    def _next(self, kind: str) -> str:
        self._counts[kind] = self._counts.get(kind, 0) + 1
        return str(self._counts[kind])

    def _text_events(self, pieces: list[tuple[str, str]]) -> list[AcpEvent]:
        """过滤器片段 → 事件：正文给 `text`，剥公告的留痕给 `progress`。"""
        events: list[AcpEvent] = []
        for piece_kind, piece in pieces:
            if piece_kind == "text":
                events.append(AcpEvent("text", {"text": piece}, self._next("text")))
            else:
                events.append(
                    AcpEvent("progress", {"message": piece}, self._next("progress"))
                )
        return events

    def flush(self) -> list[AcpEvent]:
        """一轮收尾：倒出还压在过滤器里的候选段落（公告丢掉、正文照常给）。"""
        return self._text_events(self._banner.flush())

    def map_update(self, update: Mapping[str, Any]) -> list[AcpEvent]:
        if not isinstance(update, Mapping):
            return []
        kind = str(update.get("sessionUpdate") or "")
        if kind == "agent_message_chunk":
            text = _content_text(update.get("content"))
            if not text:
                return []
            return self._text_events(self._banner.feed(text))
        if kind == "agent_thought_chunk":
            text = _content_text(update.get("content"))
            if not text:
                return []
            # ACP 原生逐字增量：mode=delta（CLI 那条路是累计快照 mode=snapshot）
            return [AcpEvent("thinking", {"text": text, "mode": "delta"}, self._next("thinking"))]
        if kind == "tool_call":
            return self._tool_call(update)
        if kind == "tool_call_update":
            return self._tool_call_update(update)
        if kind == "usage_update":
            payload = self.usage_payload(update)
            if payload is None:
                return []
            # 只有上下文窗口百分比、既无分项也无花费时别发：前端对 usage 是「整体替换」，
            # 一条全 0 的 measured=false 事件会把已经显示的 token 数清零。
            tokens = (
                payload.get("input_tokens"),
                payload.get("output_tokens"),
                payload.get("cache_read_tokens"),
                payload.get("cache_write_tokens"),
            )
            if not payload.get("measured") and not payload.get("cost_usd") and not any(tokens):
                return []
            return [AcpEvent("usage", payload, self._next("usage"))]
        if kind == "plan":
            entries = update.get("entries")
            count = len(entries) if isinstance(entries, (list, tuple)) else 0
            message = f"计划已更新（{count} 步）" if count else "计划已更新"
            return [AcpEvent("progress", {"phase": "thinking", "message": message}, self._next("progress"))]
        return []

    # -- 工具调用 -------------------------------------------------------

    def _tool_call(self, update: Mapping[str, Any]) -> list[AcpEvent]:
        call_id = str(update.get("toolCallId") or update.get("tool_call_id") or "")
        if not call_id:
            call_id = f"tool-{self._next('tool_call')}"
        name = tool_name_of(update)
        self._tool_names[call_id] = name
        kind = str(update.get("kind") or "").lower()
        status = str(update.get("status") or "").lower()
        if _is_adapter_internal_step(call_id, name):
            return self._internal_step_events(call_id, status, update)
        payload: dict[str, Any] = {
            "call_id": call_id,
            "name": name or str(update.get("title") or "工具"),
            "provider": self.provider,
            "kind": "mcp" if name.startswith("mcp__") else _TOOL_KINDS.get(kind, "other"),
            "status": _tool_status_of(status),
        }
        title = str(update.get("title") or "")
        if title:
            payload["title"] = title
        mcp = _mcp_ref(name)
        if mcp is not None:
            payload["mcp"] = mcp
        raw_input = update.get("rawInput")
        if isinstance(raw_input, (Mapping, list)):
            payload["input"] = raw_input
        elif isinstance(raw_input, str) and raw_input:
            payload["input"] = raw_input[:2000]
        self._tool_meta[call_id] = dict(payload)
        events = [AcpEvent("tool_call", payload, call_id)]
        if status in _TERMINAL_TOOL_STATUS:
            # ACP 允许首帧 `tool_call` 就带终态（codex-acp 的 MCP startup 回报、图片/压缩等
            # 一次性工具都这么发，且不会再补 `tool_call_update`）。只建卡不补结果，前端
            # 这张卡就永远停在「运行中」——真实故障 2026-11-24 的根因。
            events.append(self._result_event(call_id, status, update, seq=1))
        return events

    def _internal_step_events(
        self, call_id: str, status: str, update: Mapping[str, Any]
    ) -> list[AcpEvent]:
        """adapter 内部步骤（MCP 启动等）→ 一行 progress，不建工具卡。

        这不是 agent 调的工具，是 adapter 自己的生命周期回报。建卡会让前端多一张
        红/绿卡：codex 配置里已有同名 MCP 时它会回 `failed`，看着像 agent 的工具挂了，
        其实 agent 什么都没做（撞名已在 `codex_mcp.py` 里改名避让）。状态一律按中性处理，
        用 progress 留痕即可——`tool_result` 的 schema 只有 ok/error 两态，硬塞第三态
        前端认不出来（`ToolCallStatus`），所以干脆不产卡。
        """
        if status not in _TERMINAL_TOOL_STATUS or call_id in self._internal_steps:
            return []
        self._internal_steps.add(call_id)
        # 标题是 adapter 给的人话，详情里才是原因（撞的是哪个名字 / 哪一步失败），都留
        parts = [
            _one_line(str(update.get("title") or "")),
            _one_line(
                _content_text(update.get("content")) or _content_text(update.get("rawOutput"))
            ),
        ]
        summary = "：".join(part for part in parts if part) or "MCP 启动"
        summary = summary[:_INTERNAL_STEP_SUMMARY_CHARS]
        if status == "failed":
            message = f"MCP 启动未完成（adapter 内部步骤，已忽略）：{summary}"
        else:
            message = f"MCP 已连接：{summary}"
        return [AcpEvent("progress", {"phase": "tool", "message": message}, self._next("progress"))]

    def _tool_call_update(self, update: Mapping[str, Any]) -> list[AcpEvent]:
        call_id = str(update.get("toolCallId") or update.get("tool_call_id") or "")
        if not call_id:
            return []
        if call_id in self._internal_steps or _is_adapter_internal_step(
            call_id, self._tool_names.get(call_id, "")
        ):
            return self._internal_step_events(
                call_id, str(update.get("status") or "").lower(), update
            )
        seq = self._tool_updates.get(call_id, 0) + 1
        self._tool_updates[call_id] = seq
        status = str(update.get("status") or "").lower()
        if status in _TERMINAL_TOOL_STATUS:
            return [self._result_event(call_id, status, update, seq=seq)]
        # 参数后到 / 状态推进：同一个 call_id 再发一次 tool_call，前端按 call_id 覆盖
        payload = dict(
            self._tool_meta.get(call_id)
            or {
                "call_id": call_id,
                "name": tool_name_of(update) or "工具",
                "provider": self.provider,
                "kind": "other",
                "status": "pending",
            }
        )
        if status in ("in_progress", "running"):
            payload["status"] = "running"
        raw_input = update.get("rawInput")
        if isinstance(raw_input, (Mapping, list)):
            payload["input"] = raw_input
        elif isinstance(raw_input, str) and raw_input:
            payload["input"] = raw_input[:2000]
        return [AcpEvent("tool_call", payload, f"{call_id}:{seq}")]

    def _result_event(
        self, call_id: str, status: str, update: Mapping[str, Any], *, seq: int
    ) -> AcpEvent:
        """终态 → `tool_result` 事件（`tool_call` 首帧即终态时也同样走这里）。"""
        text = _content_text(update.get("content")) or _content_text(update.get("rawOutput"))
        truncated = len(text) > MAX_TOOL_RESULT_CHARS
        text = text[:MAX_TOOL_RESULT_CHARS]
        payload: dict[str, Any] = {
            "call_id": call_id,
            "status": "ok" if status == "completed" else "error",
            "content": text,
            "truncated": truncated,
            "bytes": len(text.encode("utf-8")),
        }
        name = self._tool_names.get(call_id) or tool_name_of(update)
        block = block_from_tool_result(name, text, tool_use_id=call_id)
        if block is not None:
            payload["blocks"] = [block]
        return AcpEvent("tool_result", payload, f"{call_id}:{seq}")

    # -- 用量 -----------------------------------------------------------

    def usage_payload(self, update: Mapping[str, Any]) -> dict[str, Any] | None:
        """`usage_update` + `_meta.quota.token_count` → schema 的 usage payload。

        只有上下文窗口 `used/size`（没有分项）时 `measured=False`：不能把「不知道」
        当 0 报给服务端，否则预算闸永远不生效（`docs/cost-budget.md`）。
        """
        meta = update.get("_meta")
        quota = meta.get("quota") if isinstance(meta, Mapping) else None
        counts: Mapping[str, Any] = {}
        if isinstance(quota, Mapping):
            raw_counts = quota.get("token_count") or quota.get("tokenCount")
            if isinstance(raw_counts, Mapping):
                counts = raw_counts
        if not counts and isinstance(meta, Mapping):
            raw_counts = meta.get("token_count") or meta.get("tokenCount")
            if isinstance(raw_counts, Mapping):
                counts = raw_counts
        measured = bool(counts)
        payload: dict[str, Any] = {
            "input_tokens": _int(counts.get("inputTokens") or counts.get("input_tokens")),
            "output_tokens": _int(counts.get("outputTokens") or counts.get("output_tokens")),
            "cache_read_tokens": _int(
                counts.get("cachedInputTokens") or counts.get("cache_read_tokens")
            ),
            "cache_write_tokens": _int(
                counts.get("cachedWriteTokens") or counts.get("cache_write_tokens")
            ),
            "measured": measured,
            "source": "acp",
        }
        cost = update.get("cost")
        if isinstance(cost, Mapping) and str(cost.get("currency") or "").upper() in (
            "USD",
            "$",
        ):
            amount = cost.get("amount")
            if isinstance(amount, (int, float)):
                payload["cost_usd"] = float(amount)
                self.cost_usd = max(self.cost_usd, float(amount))
        model = None
        if isinstance(quota, Mapping):
            model = quota.get("model")
        if not model and isinstance(counts, Mapping):
            model = counts.get("model")
        if isinstance(model, str) and model:
            payload["model"] = model
        # 上下文窗口用量只进日志，不进 schema（表不动）
        used = update.get("used")
        size = update.get("size")
        if isinstance(used, int) and isinstance(size, int) and size > 0:
            logger.debug("ACP 上下文窗口 %d/%d (%.0f%%)", used, size, used / size * 100)
        return payload


def token_usage_of(payload: Mapping[str, Any]) -> TokenUsage:
    return TokenUsage(
        input=_int(payload.get("input_tokens")),
        output=_int(payload.get("output_tokens")),
        cache_read=_int(payload.get("cache_read_tokens")),
        cache_write=_int(payload.get("cache_write_tokens")),
        measured=bool(payload.get("measured")),
        source="acp",
    )


def usage_from_prompt_result(result: Mapping[str, Any]) -> dict[str, Any] | None:
    """`session/prompt` 响应里本轮的分项用量 → usage payload。

    claude-agent-acp 0.110.1 的 `usage_update` 通知只带上下文窗口 `used/size` 与
    `cost`，分项挂在**响应**上（`v1/acp-agent.ts` 的 `turnOutcome`：`usage` 与
    `_meta.quota.token_count`）。只认通知的话本轮 token 永远是 0，预算闸不生效。
    """
    counts: Mapping[str, Any] = {}
    meta = result.get("_meta")
    quota = meta.get("quota") if isinstance(meta, Mapping) else None
    if isinstance(quota, Mapping):
        raw = quota.get("token_count") or quota.get("tokenCount")
        if isinstance(raw, Mapping):
            counts = raw
    usage = result.get("usage")
    if not counts and isinstance(usage, Mapping):
        counts = usage
    payload: dict[str, Any] = {
        "input_tokens": _int(counts.get("inputTokens") or counts.get("input_tokens")),
        "output_tokens": _int(counts.get("outputTokens") or counts.get("output_tokens")),
        "cache_read_tokens": _int(
            counts.get("cachedInputTokens") or counts.get("cache_read_tokens")
        ),
        "cache_write_tokens": _int(
            counts.get("cachedWriteTokens") or counts.get("cache_write_tokens")
        ),
    }
    if not any(payload.values()):
        return None
    payload["measured"] = True
    payload["source"] = "acp"
    model = quota.get("model") if isinstance(quota, Mapping) else None
    if not model and isinstance(quota, Mapping):
        model_usage = quota.get("model_usage") or quota.get("modelUsage")
        if isinstance(model_usage, Sequence) and model_usage:
            first = model_usage[0]
            if isinstance(first, Mapping):
                model = first.get("model")
    if isinstance(model, str) and model:
        payload["model"] = model
    return payload


# ---------------------------------------------------------------- 运行一轮


def spawn_argv(command: str | Sequence[str]) -> tuple[str, ...]:
    """把 adapter 命令变成能直接 `create_subprocess_exec` 的 argv。

    Windows 上 npm 装出来的是 `claude-agent-acp.cmd` 垫片，直接起会 `[WinError 193]
    不是有效的 Win32 应用程序`——必须经 `cmd /c` 转一手。其它平台原样返回。
    """
    argv = (command,) if isinstance(command, str) else tuple(str(part) for part in command)
    if os.name == "nt" and argv and Path(argv[0]).suffix.lower() in (".cmd", ".bat"):
        return ("cmd", "/c", *argv)
    return argv


LOAD_FAILED_NOTICE = (
    "\n\n（上一轮会话恢复失败，本轮已新开会话；"
    "以上为本轮最新事实，旧会话未完成的步骤以本轮任务为准。）"
)


async def run_acp_streaming(
    *,
    cli: str,
    command: str | Sequence[str],
    prompt: str,
    cwd: Path,
    session_id: str = "",
    resume_session_id: str = "",
    resume_prompt: str = "",
    #: 上一轮复用的会话里是否真有 system 段（上一轮 channel != inline）。False 时
    #: 本轮即使 `session/load` 成功，用户消息也必须带全量 prompt，否则角色/权限契约丢失。
    resume_has_system: bool = True,
    system_prompt: str = "",
    prompt_dynamic: str = "",
    resume_prompt_dynamic: str = "",
    system_mode: str = "auto",
    on_system_prompt: SystemPromptSink | None = None,
    mcp_servers: Sequence[Mapping[str, Any]] = (),
    env: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_RUN_TIMEOUT_SECONDS,
    token_limit: int | None = None,
    on_text: TextSink | None = None,
    on_thinking: TextSink | None = None,
    on_tool_call: JsonSink | None = None,
    on_tool_result: JsonSink | None = None,
    on_usage_event: JsonSink | None = None,
    on_progress: TextSink | None = None,
    on_usage: UsageSink | None = None,
    cancel_check: Callable[[], Awaitable[bool]] | None = None,
    local_tools_allowed: bool = True,
    allow_web: bool = False,
    soft_timeout: float | None = None,
) -> RunResult:
    """起一个 ACP adapter 跑完一轮，回调形状与 `run_cli_streaming` 对齐。

    和 CLI 传输的差异只在这里：prompt 走 `session/prompt`，输出走 `session/update`
    通知；`result.stdout` 永远为空（ACP 没有 stdout 正文），正文由 `on_text` 流出。

    **跨轮复用**：`resume_session_id` 非空且 adapter 声明了 `loadSession` 时，先
    `session/load` 接上次的会话，成功后用 `resume_prompt`（增量）而不是 `prompt`
    （全量 prompt）。任何失败（不支持/会话不存在/协议错/超时）都降级：
    - 普通失败：同一个 adapter 进程里 `session/new` 新开，并给一条 progress；
    - 超时：adapter 可能卡住，杀进程后抛 `AcpReuseTimeout`，由 daemon 换新进程重跑
      （`error_code=reuse_timeout`），不让复用把整轮拖死。
    """
    started = time.monotonic()
    argv = spawn_argv(command)
    if not argv or not str(argv[0]).strip():
        return RunResult(
            exit_code=127,
            stdout="",
            stderr="ACP adapter 命令为空",
            duration_s=0.0,
            error_code="protocol",
        )
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            env=full_env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=STREAM_LIMIT_BYTES,
            # adapter 是 .cmd 垫片（再经 cmd /c）：不压控制台就会在屏幕上闪窗；
            # JSON-RPC 走的是上面这三根管道，与窗口分配无关
            **no_window_kwargs(),
        )
    except (FileNotFoundError, PermissionError, OSError) as exc:
        message = redact_secrets(f"ACP adapter 启动失败：{argv[0]}（{exc}）")
        return RunResult(
            exit_code=127,
            stdout="",
            stderr=message,
            duration_s=time.monotonic() - started,
            error_code="crash",
        )

    mapper = AcpMapper(cli)
    usage = TokenUsage(measured=False, source="acp")
    pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
    write_lock = asyncio.Lock()
    request_seq = 0
    stderr_chunks: list[str] = []
    status: dict[str, Any] = {
        "session_id": "",
        "stop_reason": "",
        "error": "",
        "error_code": "",
        "timed_out": False,
        "cancelled": False,
        "cutoff": False,
        # 非对话轮软超时（先礼后兵）：到点请求收尾，成功产出按 partial，失败回落硬杀
        "soft_timed_out": False,
        "soft_wrapup_failed": False,
        "first_output_s": None,
        "session_reused": False,
        # `session/prompt` 已发出：此后的失败是模型/agent 回合错误，不是 adapter 起不来
        "prompt_started": False,
        # `session/load` 的历史回放期：这段时间的 session/update 一律丢弃
        "suppress_updates": False,
    }
    prompt_future: asyncio.Future[dict[str, Any]] | None = None

    async def write_message(message: Mapping[str, Any]) -> None:
        if process.stdin is None or process.stdin.is_closing():
            return
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        async with write_lock:
            try:
                process.stdin.write(data)
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                logger.debug("ACP stdin 已关闭，忽略写入")

    def new_request_id() -> int:
        nonlocal request_seq
        request_seq += 1
        return request_seq

    async def request(method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        request_id = new_request_id()
        future: asyncio.Future[dict[str, Any]] = (
            asyncio.get_running_loop().create_future()
        )
        pending[request_id] = future
        await write_message(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )
        message = await future
        if "error" in message:
            error = message.get("error")
            raise _AcpRpcError(method, error if isinstance(error, Mapping) else {})
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    async def notify(method: str, params: Mapping[str, Any]) -> None:
        await write_message({"jsonrpc": "2.0", "method": method, "params": params})

    async def dispatch(event: AcpEvent) -> None:
        nonlocal usage
        if event.kind == "text":
            text_value = str(event.payload.get("text") or "")
            if not text_value:
                return
            if status["first_output_s"] is None:
                status["first_output_s"] = time.monotonic() - started
            if on_text is not None:
                await on_text(text_value)
        elif event.kind == "thinking":
            if on_thinking is not None:
                await on_thinking(str(event.payload.get("text") or ""))
        elif event.kind == "tool_call":
            if on_tool_call is not None:
                await on_tool_call(event.payload)
        elif event.kind == "tool_result":
            if on_tool_result is not None:
                await on_tool_result(event.payload)
        elif event.kind == "progress":
            if on_progress is not None:
                await on_progress(str(event.payload.get("message") or ""))
        elif event.kind == "usage":
            usage = usage.grown(token_usage_of(event.payload))
            if on_usage is not None:
                await on_usage(usage)
            if on_usage_event is not None:
                await on_usage_event(event.payload)
            if token_limit and usage.measured and usage.total > token_limit:
                status["cutoff"] = True
                status["cancelled"] = True
                await notify("session/cancel", {"sessionId": status["session_id"]})
                await _kill_tree(process)

    async def handle_request(message: Mapping[str, Any]) -> None:
        method = str(message.get("method") or "")
        request_id = message.get("id")
        if method == "session/request_permission":
            raw_params = message.get("params")
            params = raw_params if isinstance(raw_params, Mapping) else {}
            disallowed, deny_kinds = local_tools_policy(local_tools_allowed)
            raw_call = params.get("toolCall")
            call = raw_call if isinstance(raw_call, Mapping) else {}
            # web 与本地工具是两个闸：先算 web 的拒因（总闸 / SSRF），再看本地工具策略。
            web_reason = await web_call_block_reason(call, allow_web=allow_web)
            if web_reason or not tool_allowed(
                call, disallowed=disallowed, deny_kinds=deny_kinds, allow_web=allow_web
            ):
                # 拒绝路径不能再报 adapter 的 `input must be a string`：先落一条带
                # 类型摘要的日志（不落 rawInput 内容，可能有路径/密钥），再给前端一句
                # 能看懂的指路，owner 不用猜是「工具坏了」还是「被关了」。
                logger.debug(
                    "ACP 拒绝工具：name=%s kind=%s rawInput=%s options=%s",
                    tool_name_of(call),
                    call.get("kind"),
                    type(call.get("rawInput")).__name__,
                    [str(option.get("kind") or "") for option in params.get("options") or ()]
                    if isinstance(params.get("options"), Sequence)
                    else type(params.get("options")).__name__,
                )
                if on_progress is not None:
                    await on_progress(
                        f"{web_reason or LOCAL_TOOLS_DISABLED_HINT}（本次被拒："
                        f"{tool_name_of(call) or call.get('kind') or '未知工具'}）"
                    )
            result = permission_outcome(
                params,
                disallowed=disallowed,
                deny_kinds=deny_kinds,
                allow_web=allow_web,
                web_reason=web_reason,
            )
            await write_message({"jsonrpc": "2.0", "id": request_id, "result": result})
            return
        # fs/terminal 等能力我们没声明，adapter 正常不会调；真调了也回「不支持」
        logger.debug("ACP client 收到未实现的方法：%s", method)
        await write_message(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32601, "message": f"listener 不支持 {method}"},
            }
        )

    async def handle_notification(message: Mapping[str, Any]) -> None:
        if str(message.get("method") or "") != "session/update":
            logger.debug("ACP 通知：%s", message.get("method"))
            return
        if status["suppress_updates"]:
            # `session/load` 会把整段历史用 session/update 重放一遍（claude/codex 都这样）。
            # 那是上一轮的正文，不是本轮的新内容；放过去会让前端把旧回答再流一遍。
            # 抑制窗口从发起 load 到 session/prompt 之前（见下面的开闸点）。
            return
        params = message.get("params")
        if not isinstance(params, Mapping):
            return
        update = params.get("update")
        if not isinstance(update, Mapping):
            return
        try:
            events = mapper.map_update(update)
            for event in events:
                await dispatch(event)
        except Exception:
            logger.warning(
                "ACP update 处理失败：%s",
                redact_secrets(str(update.get("sessionUpdate") or "?")),
                exc_info=True,
            )

    async def read_loop() -> None:
        assert process.stdout is not None
        while True:
            try:
                line = await process.stdout.readline()
            except (asyncio.LimitOverrunError, ValueError):
                logger.warning("ACP 单行超过 %d 字节，已丢弃", STREAM_LIMIT_BYTES)
                continue
            if not line:
                break
            # adapter 理论上都是 UTF-8（Node）；不合法字节不该静默吞掉整条消息，
            # 用 replace 解码后记日志，至少能在本机日志里看到是什么
            text_line = line.decode("utf-8", "replace")
            try:
                message = json.loads(text_line)
            except ValueError:
                logger.debug("ACP 非 JSON 输出：%s", redact_secrets(text_line[:200]))
                continue
            if not isinstance(message, Mapping):
                continue
            if "method" in message:
                if "id" in message:
                    await handle_request(message)
                else:
                    await handle_notification(message)
                continue
            request_id = message.get("id")
            if not isinstance(request_id, int):
                continue
            future = pending.pop(request_id, None)
            if future is not None and not future.done():
                future.set_result(dict(message))
        for future in pending.values():
            if not future.done():
                future.set_exception(AcpAdapterExited("ACP adapter 已退出"))
        pending.clear()

    async def pump_stderr() -> None:
        assert process.stderr is not None
        kept = 0
        while True:
            try:
                line = await process.stderr.readline()
            except (asyncio.LimitOverrunError, ValueError):
                continue
            if not line:
                break
            text = line.decode("utf-8", "replace").rstrip()
            if kept < MAX_STDERR_CHARS:
                stderr_chunks.append(text)
                kept += len(text)
            hint = stderr_progress(text)
            if hint and on_progress is not None:
                await on_progress(hint)

    async def watch_cancel() -> None:
        if cancel_check is None:
            return
        while True:
            await asyncio.sleep(CANCEL_POLL_SECONDS)
            try:
                requested = await cancel_check()
            except Exception:
                logger.warning("ACP 取消检查失败", exc_info=True)
                return
            if not requested:
                continue
            status["cancelled"] = True
            status["stop_reason"] = "cancelled"
            await notify("session/cancel", {"sessionId": status["session_id"]})
            if prompt_future is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        asyncio.shield(prompt_future), CANCEL_GRACE_SECONDS
                    )
            await _kill_tree(process)
            return

    async def watch_soft_timeout() -> None:
        """非对话轮软超时：用协议的 `session/cancel` 先礼后兵，而不是直接杀。

        到点时 `session/prompt` 若已收尾，这不是软超时，直接返回。软收尾成功时
        adapter 会正常回包（`stopReason=cancelled`），宽限给完就结束、不 kill；
        超过宽限还不回包才回落硬杀（与硬超时同一套记账：`timed_out=True`）。
        """
        assert soft_timeout is not None
        await asyncio.sleep(soft_timeout)
        if prompt_future is None or prompt_future.done():
            return
        status["soft_timed_out"] = True
        logger.warning(
            "turn.soft_timeout ACP session=%s soft=%.0fs elapsed=%.1fs hard=%.0fs："
            "到点请求收尾（非对话轮）",
            status["session_id"] or "-",
            soft_timeout,
            time.monotonic() - started,
            timeout,
        )
        with contextlib.suppress(Exception):
            await notify("session/cancel", {"sessionId": status["session_id"]})
        try:
            await asyncio.wait_for(
                asyncio.shield(prompt_future), SOFT_WRAPUP_GRACE_SECONDS
            )
        except TimeoutError:
            # 软收尾失败：adapter 不响应，回落既有硬超时路径（杀进程树）
            status["soft_wrapup_failed"] = True
            status["timed_out"] = True
            logger.warning(
                "turn.soft_timeout ACP 收尾失败（%.0fs 内未回包），回落硬杀 session=%s",
                SOFT_WRAPUP_GRACE_SECONDS,
                status["session_id"] or "-",
            )
            await _kill_tree(process)

    reader = asyncio.create_task(read_loop())
    stderr_task = asyncio.create_task(pump_stderr())
    watcher: asyncio.Task[None] | None = None
    soft_watcher: asyncio.Task[None] | None = None
    # 初值必须在 `try` 之前：initialize 超时/RPC 错误时会在 `session/load` 那段代码之前
    # 就收场，若初值放在 try 里，收尾读到的就是未绑定局部变量（UnboundLocalError 会把
    # 真实的超时/崩溃原因整个盖掉，用户只看到「这轮失败」）。
    # item 243 S1b：`session/load` 失败、已退回 `session/new` 全量（回退率要能算）。
    load_failed = False
    try:
        init = await _wait_handshake(
            request(
                "initialize",
                {
                    "protocolVersion": ACP_PROTOCOL_VERSION,
                    "clientCapabilities": {
                        "fs": {"readTextFile": False, "writeTextFile": False},
                        "terminal": False,
                    },
                    "clientInfo": {"name": "ashare-arena-listener", "version": __version__},
                },
            ),
            phase="initialize",
            budget=min(timeout, HANDSHAKE_TIMEOUT_SECONDS),
        )
        protocol_version = init.get("protocolVersion")
        if protocol_version not in (None, ACP_PROTOCOL_VERSION):
            logger.warning("ACP adapter 协商到协议版本 %s（本端只实现 v1）", protocol_version)
        capabilities = init.get("agentCapabilities")
        # item 227：adapter 是否支持把静态段追加进 system 提示词。探测失败只降级 inline。
        system_capable = supports_system_prompt_append(capabilities)
        mcp_caps = (
            capabilities.get("mcpCapabilities") if isinstance(capabilities, Mapping) else None
        )
        supports_http_mcp = bool(
            isinstance(mcp_caps, Mapping) and mcp_caps.get("http")
        )
        servers = list(mcp_servers) if supports_http_mcp else []
        if servers:
            # codex 的配置里已有同名 MCP 时它会整轮丢掉我们这份：改名后照传（见 codex_mcp）
            servers, mcp_notice = avoid_mcp_name_conflict(servers, cli=cli)
            if mcp_notice and on_progress is not None:
                await on_progress(mcp_notice)
        elif mcp_servers:
            message = "ACP adapter 未声明 HTTP MCP 能力，本轮未挂竞技场工具"
            logger.warning("%s（cli=%s）", message, cli)
            if on_progress is not None:
                await on_progress(message)

        acp_session_id = ""
        # item 227：本轮 static 段实际走的通道（inline / acp_session_new / reused）。
        system_channel = SYSTEM_CHANNEL_INLINE
        # 跨轮复用：先 `session/load` 接上一轮的 adapter 会话（协议见 ACP v1
        # session-setup#loading-sessions，参数 {cwd, mcpServers, sessionId}）。
        # 复用只是省一次上下文重灌，失败必须降级而不是让本轮失败。
        if resume_session_id:
            if not (
                isinstance(capabilities, Mapping)
                and capabilities.get("loadSession") is True
            ):
                load_failed = True
                logger.info(
                    "ACP adapter 未声明 loadSession，本轮新开会话（cli=%s session=%s）",
                    cli,
                    resume_session_id,
                )
                if on_progress is not None:
                    await on_progress("adapter 不支持会话复用，已新开本轮会话")
            else:
                status["suppress_updates"] = True
                # 复用路径**不带 systemPrompt**：会话里上一轮 `session/new` 已经注入过，
                # 再发一遍会改写前缀，把服务端的 prefix cache 整段打断（item 227 追加）。
                # 配置变了不会走到这里——daemon 用 rebuild_key 直接换新会话。
                load_params: dict[str, Any] = {
                    "sessionId": resume_session_id,
                    "cwd": str(cwd),
                    "mcpServers": servers,
                }
                try:
                    await asyncio.wait_for(
                        request("session/load", load_params),
                        timeout=min(timeout, SESSION_LOAD_TIMEOUT_SECONDS),
                    )
                    acp_session_id = resume_session_id
                    status["session_reused"] = True
                    system_channel = SYSTEM_CHANNEL_REUSED
                    logger.info(
                        "ACP 会话复用成功：cli=%s adapter_session=%s origin_session=%s",
                        cli,
                        acp_session_id,
                        session_id or "-",
                    )
                    if on_progress is not None:
                        await on_progress("已复用上一轮会话")
                except TimeoutError:
                    # load 卡住 = 进程可能已卡死：继续在同一进程里 new 会再卡一次，
                    # 杀干净交给 daemon 换新进程、不带复用号重跑（error_code=reuse_timeout）
                    logger.warning(
                        "ACP 会话复用超时（session=%s），放弃本进程", resume_session_id
                    )
                    await _kill_tree(process)
                    raise AcpReuseTimeout("session/load 超时") from None
                except (
                    _AcpRpcError,
                    AcpProtocolError,
                    AcpAdapterExited,
                    OSError,
                    ValueError,
                ) as exc:
                    logger.warning(
                        "ACP 会话复用失败（session=%s）：%s；本轮新开会话",
                        resume_session_id,
                        redact_secrets(str(exc)) or exc.__class__.__name__,
                    )
                    # 复用过闸通过、但 `session/load` 真的失败了——这是「回退全量」的
                    # 唯一来源，记下来才能算回退率（超时那条路径直接换进程重跑，另算）。
                    load_failed = True
                    if on_progress is not None:
                        await on_progress("上一轮会话不可用，已新开本轮会话")
        if not acp_session_id:
            new_params: dict[str, Any] = {"cwd": str(cwd), "mcpServers": servers}
            try:
                new_channel = system_prompt_channel(
                    mode=system_mode,
                    capable=system_capable,
                    static_text=system_prompt,
                    channel_when_capable=SYSTEM_CHANNEL_ACP_NEW,
                )
            except PromptSystemUnavailable as exc:
                raise AcpProtocolError(str(exc)) from exc
            if new_channel != SYSTEM_CHANNEL_INLINE:
                new_params["systemPrompt"] = system_prompt_params(system_prompt)
            try:
                new_session = await _wait_handshake(
                    request("session/new", new_params),
                    phase="session/new",
                    budget=min(timeout, HANDSHAKE_TIMEOUT_SECONDS),
                )
            except (
                _AcpRpcError,
                AcpProtocolError,
                AcpAdapterExited,
                OSError,
                ValueError,
            ) as exc:
                if "systemPrompt" not in new_params:
                    raise
                # 宁可这一轮没有 system 段，也不能让它把会话建不起来
                logger.warning(
                    "session/new 拒收 systemPrompt（%s），本轮改 inline",
                    redact_secrets(str(exc)) or exc.__class__.__name__,
                )
                new_params.pop("systemPrompt")
                new_channel = SYSTEM_CHANNEL_INLINE
                new_session = await _wait_handshake(
                    request("session/new", new_params),
                    phase="session/new",
                    budget=min(timeout, HANDSHAKE_TIMEOUT_SECONDS),
                )
            acp_session_id = str(
                new_session.get("sessionId") or new_session.get("session_id") or ""
            )
            if not acp_session_id:
                raise AcpProtocolError("session/new 没有返回 sessionId")
            system_channel = new_channel
        status["session_id"] = acp_session_id
        logger.info(
            "ACP 会话%s：cli=%s session=%s adapter_session=%s mcp=%d origin_session=%s",
            "已复用" if status["session_reused"] else "已建立",
            cli,
            status["session_id"],
            acp_session_id,
            len(servers),
            session_id or "-",
        )
        # 回放窗口到此为止：历史已经在上面丢弃，之后 adapter 发的才是本轮新内容
        status["suppress_updates"] = False
        # item 227：通道已定（static 上 system / 动态段留用户消息），先回调给审计侧。
        # item 243 S1b：连「本轮实际用了哪个会话」一起回传——审计要按会话聚合，
        # 而会话号只有这里（`session/new` / `session/load` 的返回）才知道。
        used_resume = bool(status["session_reused"] and resume_prompt)
        # 上一轮是 inline（system 从没注入过）：会话可以续，但静态段必须整份补在
        # 用户消息里。否则续用轮只发增量的「新的一轮」，agent 整轮没有角色契约。
        resumed_without_system = used_resume and not resume_has_system
        if on_system_prompt is not None:
            await on_system_prompt(
                SystemPromptState(
                    # 上轮没有 system 的续用轮实际把静态段放进用户消息：通道记 inline，
                    # 不再假装是 reused（Admin 才能看懂「复用了会话但 system 不在会话里」）。
                    channel=(
                        SYSTEM_CHANNEL_INLINE
                        if resumed_without_system
                        else system_channel
                    ),
                    context_session_id=acp_session_id,
                    load_failed=load_failed,
                    session_reused=bool(status["session_reused"]),
                    resume_supported=bool(
                        isinstance(capabilities, Mapping)
                        and capabilities.get("loadSession") is True
                    ),
                )
            )
        prompt_text = prompt if resumed_without_system else (
            resume_prompt if used_resume else prompt
        )
        if system_channel != SYSTEM_CHANNEL_INLINE and not resumed_without_system:
            # 静态段已经在会话的 system 里（本轮新注入，或上一轮遗留），用户消息只发动态段；
            # 动态段为空时只发一个短触发语，绝不能把 system prompt 再塞进用户消息。
            dynamic_text = (
                resume_prompt_dynamic if used_resume else prompt_dynamic
            )
            prompt_text = dynamic_text or "请根据会话中的 system prompt 处理本轮唤醒。"
        if load_failed:
            # 复用判定通过但 load 真的失败：本轮按新会话全量跑，交接卡（只在计划换会话时
            # 生成）没有预置。补一行可读的降级说明，避免 agent 把旧会话的进度当仍然有效。
            # 必须放在动态段选择之后：否则 system 通道成功时会用 prompt_dynamic 覆盖掉它。
            prompt_text = f"{prompt_text}{LOAD_FAILED_NOTICE}"
        status["prompt_started"] = True
        prompt_future = asyncio.ensure_future(
            request(
                "session/prompt",
                {
                    "sessionId": acp_session_id,
                    "prompt": [{"type": "text", "text": prompt_text}],
                },
            )
        )
        watcher = asyncio.create_task(watch_cancel())
        soft_watcher = (
            asyncio.create_task(watch_soft_timeout())
            if soft_timeout is not None
            else None
        )
        try:
            response = await asyncio.wait_for(
                asyncio.shield(prompt_future), timeout=timeout
            )
            status["stop_reason"] = map_stop_reason(response.get("stopReason"))
            final_usage = usage_from_prompt_result(response)
            if final_usage is not None:
                usage = usage.grown(token_usage_of(final_usage))
                if on_usage is not None:
                    await on_usage(usage)
                if on_usage_event is not None:
                    await on_usage_event(final_usage)
        except TimeoutError:
            status["timed_out"] = True
            status["stop_reason"] = "timeout"
            with contextlib.suppress(Exception):
                await notify("session/cancel", {"sessionId": acp_session_id})
            await _kill_tree(process)
        except AcpAdapterExited as exc:
            status["error"] = redact_secrets(str(exc))
            status["error_code"] = "crash"
        except _AcpRpcError as exc:
            status["error"] = redact_secrets(str(exc))
            status["error_code"] = classify_error(str(exc))
    except _AcpRpcError as exc:
        status["error"] = redact_secrets(str(exc))
        status["error_code"] = classify_error(str(exc))
    except AcpAdapterExited as exc:
        status["error"] = redact_secrets(str(exc))
        status["error_code"] = "crash"
    except AcpProtocolError as exc:
        status["error"] = redact_secrets(str(exc))
        status["error_code"] = "protocol"
    except AcpReuseTimeout as exc:
        # 复用超时不是本轮失败：daemon 看到这个 code 会换新进程、不带复用号重跑
        status["error"] = redact_secrets(str(exc))
        status["error_code"] = "reuse_timeout"
    except TimeoutError as exc:
        # 握手超时（initialize / session/new）由 `_wait_handshake` 标好阶段；其余
        # TimeoutError 可能来自 `on_progress` / `on_system_prompt` 等回调，不能写成
        # 「握手超时」。`session/load` 与 prompt 超时在各自内层已处理，到不了这里。
        status["timed_out"] = True
        status["stop_reason"] = "timeout"
        if isinstance(exc, _AcpHandshakeTimeout):
            logger.warning(
                "ACP 握手超时（%s 未在 %.1fs 内返回，cli=%s），本轮按超时收场",
                exc.phase,
                exc.budget,
                cli,
            )
        else:
            logger.warning(
                "ACP 非握手阶段超时（cli=%s，%s），本轮按超时收场",
                cli,
                exc.__class__.__name__,
            )
        await _kill_tree(process)
    except (OSError, ValueError) as exc:
        status["error"] = redact_secrets(f"ACP 协议失败：{exc}")
        status["error_code"] = "protocol"
    finally:
        if watcher is not None:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        if soft_watcher is not None:
            soft_watcher.cancel()
            await asyncio.gather(soft_watcher, return_exceptions=True)
        await _shutdown(process, reader, stderr_task)

    # 收尾：把还压在公告过滤器里的候选段落倒出来（真公告丢掉、正文放行）
    try:
        for event in mapper.flush():
            await dispatch(event)
    except Exception:
        logger.warning("ACP 收尾倒出悬挂文本失败", exc_info=True)

    duration = time.monotonic() - started
    stderr_text = redact_secrets("\n".join(stderr_chunks))[-MAX_STDERR_CHARS:]
    if status["soft_wrapup_failed"]:
        # 软收尾失败已回落硬杀：adapter 是被我们杀掉的，不是它自己崩的，
        # 别让 daemon 当 crash 降级重跑——按既有硬超时路径（partial + 续跑）记账。
        status["timed_out"] = True
        status["error"] = ""
        status["error_code"] = ""
    # 软收尾成功时 stop_reason 也是 cancelled（我们发的 session/cancel），
    # 但那是预期内的收尾而非用户中断，别把它记成 cancelled。
    cancelled = bool(
        (status["cancelled"] or status["stop_reason"] == "cancelled")
        and not status["soft_timed_out"]
    )
    error = str(status["error"])
    exit_code = 0
    if error:
        exit_code = 1
    if status["timed_out"] or cancelled:
        exit_code = process.returncode if process.returncode is not None else -1
    if error:
        logger.warning("ACP 失败（%s）：%s", status["error_code"], error)
    return RunResult(
        exit_code=exit_code,
        stdout="",
        stderr=stderr_text or error,
        duration_s=duration,
        timed_out=bool(status["timed_out"]),
        cancelled=cancelled,
        soft_timed_out=bool(status["soft_timed_out"]),
        soft_wrapup_failed=bool(status["soft_wrapup_failed"]),
        first_output_s=status["first_output_s"],
        session_id=str(status["session_id"]) if not error else "",
        usage={"total_cost_usd": mapper.cost_usd} if mapper.cost_usd else {},
        token_usage=usage,
        token_cutoff=bool(status["cutoff"]),
        stop_reason=map_stop_reason(
            status["stop_reason"],
            timed_out=bool(status["timed_out"]),
            cancelled=cancelled,
        ),
        session_reused=bool(status["session_reused"]),
        load_failed=load_failed,
        error_code=str(status["error_code"]),
        prompt_started=bool(status["prompt_started"]),
    )


async def _shutdown(
    process: asyncio.subprocess.Process,
    reader: asyncio.Task[None],
    stderr_task: asyncio.Task[None],
) -> None:
    """收尾：关 stdin 让 adapter 自己退，不退就 terminate → kill 进程树。"""
    if process.stdin is not None and not process.stdin.is_closing():
        with contextlib.suppress(Exception):
            process.stdin.close()
    if process.returncode is None:
        try:
            await asyncio.wait_for(process.wait(), 3.0)
        except TimeoutError:
            with contextlib.suppress(Exception):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 3.0)
            except TimeoutError:
                await _kill_tree(process)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(process.wait(), 5.0)
    reader.cancel()
    # stderr 是排查协议失败的唯一线索：进程已退出时管道会立刻 EOF，给它一点时间读完，
    # 读不完再取消（不能像 reader 一样直接 cancel，否则 traceback 全丢）
    try:
        await asyncio.wait_for(asyncio.shield(stderr_task), 2.0)
    except (TimeoutError, asyncio.CancelledError):
        stderr_task.cancel()
    await asyncio.gather(reader, stderr_task, return_exceptions=True)
