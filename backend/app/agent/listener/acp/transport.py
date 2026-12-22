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
from app.agent.domain.model_selection import (
    MODEL_CONFIG_ID,
    MODEL_OVERRIDE_INVALID_CODE,
    MODEL_RESET_FAILED_CODE,
    invalid_override_message,
)
from app.agent.domain.web_gate import (
    WEB_DISABLED_HINT,
    is_web_tool_name,
)
from app.agent.listener import __version__
from app.agent.listener.acp.codex_mcp import avoid_mcp_name_conflict
from app.agent.listener.acp.dsh_config import resolve_dsh_home
from app.agent.listener.acp.dsh_usage import (
    DSH_USAGE_WAIT_SECONDS,
    DshTurnBaseline,
    read_dsh_turn_baseline,
    wait_dsh_turn_usage,
)
from app.agent.listener.acp.session_protocol import (
    AcpSessionCapabilities,
    claude_acp_session_meta,
    find_listed_session,
    parse_session_list,
    session_list_params,
    session_resume_params,
)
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


class ModelOverrideInvalid(AcpProtocolError):
    """owner 的显式模型覆盖已失效（本地模型改名/移除或 adapter 不再广告该值）。

    fail-closed：本轮不发送新模型、不静默回退到本地默认；错误文案直接告诉人下一步
    （重选或恢复跟随本地默认），daemon/前端据 `code` 提供一键重置入口。
    """

    code = MODEL_OVERRIDE_INVALID_CODE


class ModelResetFailed(AcpProtocolError):
    """清除覆盖恢复本地默认时，在线重置 `session/set_config_option` 被拒或未生效。

    ACP 没有 unset config：复用旧会话只能显式写回本地默认并核对 `currentValue`。
    失败时本轮不在被污染的会话里继续跑，daemon 据此安全换新 `session/new`；
    错误码独立于 `model_override_invalid`，不触发 CLI 降级。
    """

    code = MODEL_RESET_FAILED_CODE


#: 本轮有本地工具/出网限制、但 adapter 没有可用受限模式时 fail-closed 的错误码。
PERMISSION_GATE_UNAVAILABLE_CODE = "permission_gate_unavailable"


class PermissionGateUnavailable(AcpProtocolError):
    """工具闸无法执行时不静默以 full 启动本轮（fail-closed）。

    full 模式（Claude `bypassPermissions` / Codex `agent-full-access`）不会触发
    `session/request_permission`，`local_tools_allowed=False` / `allow_web=False` 的闸
    因此永远得不到执行。adapter 一个会逐请求审批的受限模式都没广告时，宁可拒跑也不
    让限制被静默架空。
    """

    code = PERMISSION_GATE_UNAVAILABLE_CODE


class AcpAdapterExited(RuntimeError):
    """adapter 在响应前退出。"""


class AcpReuseTimeout(RuntimeError):
    """会话恢复超时：adapter 可能已经卡住，本进程不再可信。

    这是**明确失败**：本轮不再悄悄 `session/new`，由用户显式「开始新会话」。
    """


class AcpResumeError(RuntimeError):
    """会话语义明确拒绝恢复（不支持/不存在/协议拒绝）：本轮失败，不静默新建。

    与「第一轮本来就没有上一会话」区分：只有显式传了 ``resume_session_id`` 才会抛。
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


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


def is_auth_required_error(exc: BaseException) -> bool:
    """该异常是否表示 protocol 层的认证要求（adapter 明确拒绝认证）。

    ACP `RequestError.authRequired()` 的文案是 `Authentication required`（code -32000），
    经 `classify_error` 归为 `auth`。**不要单凭 code==-32000 判 auth**：-32000 是 JSON-RPC
    通用 server error，DSH 等 adapter 也用它表示普通失败（`initialize failed`、
    `resume failed`、`no such session`），单看 code 会把它们误判成认证失败。
    `initialize` 回 `authMethods` 非空只是能力广告，也不算。
    """
    return isinstance(exc, _AcpRpcError) and classify_error(str(exc)) == "auth"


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
MISSING_WEB_URL_REASON = "WebFetch 请求里读不到目标 URL，无法做 SSRF 检查，已拒绝"


async def web_call_block_reason(call: Mapping[str, Any], *, allow_web: bool) -> str:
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


#: 各 provider 默认请求的 full 模式真实 id（与后端 domain/permission_mode.py 保持一致；
#: listener 分发包独立，不反向 import 服务端 domain）。
DEFAULT_FULL_PERMISSION_MODES: dict[str, str] = {
    "claude": "bypassPermissions",
    "codex": "agent-full-access",
}
#: 默认 full 未广告时，仅允许按 provider 公开模式优先级降级到最宽可用模式（partial）；
#: 显式选择绝不降级，必须 fail-closed。
PERMISSION_FALLBACK_ORDER: dict[str, tuple[str, ...]] = {
    "claude": ("bypassPermissions", "auto", "acceptEdits", "default", "plan"),
    "codex": ("agent-full-access", "agent", "workspace-write", "read-only"),
}


def resolve_permission_request(
    cli: str,
    permission_mode: str | None,
    permission_mode_source: str = "",
) -> tuple[str | None, bool]:
    """返回 `(请求模式, 是否默认请求)`。

    - 非空模式：`source == "default"` 是默认 full（未广告可降级 partial）；其余（显式
      `agent` 或老调用未标 source）按显式选择处理，未广告即 fail-closed。
    - 空模式：claude/codex 兜底默认 full；DSH/未知 provider 返回 `(None, True)`，不虚构。
    """
    mode = (permission_mode or "").strip()
    if mode:
        return mode, permission_mode_source == "default"
    full = DEFAULT_FULL_PERMISSION_MODES.get(str(cli or ""))
    return (full, True) if full else (None, True)


def fallback_permission_mode(cli: str, available: Sequence[str]) -> str:
    """默认 full 未广告时，从 adapter 实际广告的 id 里按 provider 顺序选最宽可用。"""
    have = set(available)
    for mode in PERMISSION_FALLBACK_ORDER.get(str(cli or ""), ()):
        if mode in have:
            return mode
    return ""


def permission_gate_required(*, local_tools_allowed: bool, allow_web: bool) -> bool:
    """本轮是否有限制必须先拿到 `session/request_permission` 才能执行。"""
    return (not local_tools_allowed) or (not allow_web)


#: 明确「没有 ACP 权限模式」的 provider：闸兼容表按模式说话，对它们不适用，
#: 由「adapter 是否广告该模式」那一步 fail-closed（见 `gated_permission_request`）。
MODELESS_PERMISSION_PROVIDERS: frozenset[str] = frozenset({"dsh"})


#: 闸兼容模式：只有这些模式会逐请求触发 `session/request_permission`，或被 provider
#: 明确约束在只读/工作区内，才能真正执行本轮的本地工具/出网限制。**逐项依据与实测状态**
#: （探针记录都在 `docs/design/agent-capabilities.md`，没有的一律标「未实测」）：
#: - claude `default`：纳入，但证据只到 CLI 配置一层。实测的是 `defaultMode=manual`
#:   配置下 Read/Write/WebFetch 会发 `session/request_permission`
#:   （`docs/design/agent-capabilities.md` §2.3 矩阵）。**三项未取证**：该 CLI 配置与
#:   ACP mode id `default` 的对应关系、同配置下的 WebSearch（矩阵里是「—」，未测）、
#:   safe-command exec（`whoami`/`echo` 被 Claude Code 自动批准，根本不发请求，
#:   ACP gate 看不到——§2.3 关键点 3）。
#: - claude `plan`：不纳入。是否/何时发 `session/request_permission` 未实测，
#:   待真实 adapter 探针验证后再考虑纳入。
#: - claude `acceptEdits` / `auto`：不纳入。自动接受文件编辑 / 由 Claude 自行决定
#:   权限，不逐请求审批，选它们等于把闸架空。
#: - codex `read-only`：纳入但**未实测**。依据是 provider 语义（只读沙箱不写文件、
#:   不出网）；该文档里没有 read-only 的探针记录。
#: - codex `workspace-write`：纳入，**部分实测**。探针 11 实测拦住工作区外写；
#:   「联网动作走 `request_permission`、沙箱拒绝出网」未实测，靠 codex-acp 自身沙箱兜底。
#: - codex `agent`：不纳入。只自动审查「可能不安全」的动作，可能静默放行本机工具或出网。
#: 空集按 fail-closed 处理，绝不把「不是 full」当成「闸能执行」；表里没有条目的
#: provider 在受限轮同样 fail-closed（`gated_permission_request`），不猜它的模式会不会发请求；
#: 只有 `MODELESS_PERMISSION_PROVIDERS`（DSH 这类压根没有模式概念的）例外，见该常量。
GATE_COMPATIBLE_PERMISSION_MODES: dict[str, dict[str, frozenset[str]]] = {
    "claude": {
        "local_tools": frozenset({"default"}),
        "web": frozenset({"default"}),
    },
    "codex": {
        "local_tools": frozenset({"read-only"}),
        "web": frozenset({"workspace-write", "read-only"}),
    },
}


#: 各 provider 模式下「工具闸为什么执行不了」的机制说明（降级 detail 用）。
#: 措辞只写有依据的部分：没做过真实 adapter 探针的写「未实测」，不替 provider 断言
#: 它会不会逐请求审批；也不把两家的机制混在一句话里（detail 只该出现本轮实际那个 cli）。
GATE_MODE_EXCLUSION_REASONS: dict[str, dict[str, str]] = {
    "claude": {
        "bypassPermissions": "full 模式不发 session/request_permission",
        "acceptEdits": (
            "acceptEdits 自动接受文件编辑、不发 session/request_permission（自动放行模式）"
        ),
        "auto": "auto 由 Claude 自行决定权限、不逐请求审批（自动放行模式）",
        "plan": "plan 是否/何时发 session/request_permission 未实测",
    },
    "codex": {
        "agent-full-access": "full 模式不发 session/request_permission",
        "agent": (
            "agent 只自动审查「可能不安全」的动作（自动放行模式），"
            "可能静默放行本机工具或出网"
        ),
        "workspace-write": "workspace-write 允许写工作区文件并在沙箱内执行本机工具",
    },
}

#: 闸兼容模式的依据与实测状态（降级 detail 里要写清，别把未实测的说成已验证）。
#: 后半句只承诺 listener 侧的行为：审批来了也只批 `allow_once`，provider 没发请求的
#: 那一类能力靠它自己的沙箱兜底，我们不用它当「闸已执行」的证据。
GATE_MODE_EVIDENCE: dict[str, dict[str, str]] = {
    "claude": {
        "default": "实测的是 CLI 配置 defaultMode=manual 下 Read/Write/WebFetch 会发"
        " session/request_permission；该配置与 ACP mode id default 的对应关系、WebSearch、"
        "safe-command exec 未取证（docs/design/agent-capabilities.md §2.3）；"
        "审批只批 allow_once",
    },
    "codex": {
        "read-only": "未实测是否逐请求；按 allow_once 逐请求裁决，"
        "provider 未发请求的类别由其沙箱兜底（只读：不写文件、不出网）",
        "workspace-write": "已实测拦住工作区外写，联网是否走 request_permission 未实测；"
        "按 allow_once 逐请求裁决，provider 未发请求的类别由其沙箱兜底",
    },
}


def _gate_mode_exclusion_reason(cli_key: str, mode: str, allowed: Collection[str]) -> str:
    """某个模式为什么执行不了工具闸：优先用该 provider 的机制说明，没有就按集合说话。"""
    return GATE_MODE_EXCLUSION_REASONS.get(cli_key, {}).get(
        mode, f"不在闸兼容集合（{','.join(sorted(allowed)) or '空'}）内"
    )


def _gate_restriction_kinds(*, local_tools_allowed: bool, allow_web: bool) -> tuple[str, ...]:
    kinds: list[str] = []
    if not local_tools_allowed:
        kinds.append("local_tools")
    if not allow_web:
        kinds.append("web")
    return tuple(kinds)


def _gate_allowed_modes(
    by_kind: Mapping[str, frozenset[str]], kinds: Sequence[str]
) -> set[str]:
    """按限制种类求交闸兼容模式。

    种类键缺失按**空集**处理，而不是 `by_kind[kind]` 抛 `KeyError`：`KeyError` 不在
    native/legacy 任何失败分支的接住范围内，会以未分类异常冲出整轮，绕过
    `permission_gate_unavailable` 这条 fail-closed 出口。缺键 = 不知道该种类的兼容模式，
    交集自然为空 → 调用方按 fail-closed 处理。
    """
    return set.intersection(*(set(by_kind.get(kind, frozenset())) for kind in kinds))


def restricted_permission_mode(
    cli: str,
    available: Sequence[str],
    *,
    local_tools_allowed: bool = True,
    allow_web: bool = True,
) -> str:
    """挑一个闸兼容、且已广告的模式；按 provider 优先级取最宽，没有返回空串。"""
    by_kind = GATE_COMPATIBLE_PERMISSION_MODES.get(str(cli or ""), {})
    kinds = _gate_restriction_kinds(
        local_tools_allowed=local_tools_allowed, allow_web=allow_web
    )
    if not by_kind or not kinds:
        return ""
    allowed = _gate_allowed_modes(by_kind, kinds)
    have = set(available)
    for mode in PERMISSION_FALLBACK_ORDER.get(str(cli or ""), ()):
        if mode in allowed and mode in have:
            return mode
    return ""


def gated_permission_request(
    cli: str,
    requested_mode: str,
    requested_default: bool,
    available: Sequence[str],
    *,
    local_tools_allowed: bool,
    allow_web: bool,
) -> tuple[str, bool, str]:
    """限制轮把请求模式裁决到闸兼容集合，返回 `(请求模式, 是否默认请求, 降级说明)`。

    - 无本地工具/出网限制 → 原样返回，说明为空；
    - 有限制时**任何**请求模式（full、自动放行模式、显式受限模式）都要落在
      `GATE_COMPATIBLE_PERMISSION_MODES` 对当前限制种类求交得到的兼容集合里：
      在集合内 → 原样返回（如显式 default / read-only），说明为空，不算降级；
      不在集合内 → 按 `PERMISSION_FALLBACK_ORDER` 选最宽的**闸兼容**已广告模式
      （`status=partial`，说明按该 provider 与该模式写明为什么排除、改用哪个模式及其
      实测状态）；一个都没有就抛 `PermissionGateUnavailable`（fail-closed），绝不静默用
      非闸兼容模式启动本轮。
    - 该 provider 在闸兼容表里**没有条目**（未来新增 engine、或 server 侧给它配了显式
      模式）→ 同样 fail-closed：没人能确认它的模式会不会发 `session/request_permission`，
      受限轮不启动。无限制轮不查表、原样应用（模式语义由 provider 自己决定）。

    降档后允许集自然落到 `allow_once`（`permission_allow_policy` 按受限模式判定），
    这是预期：单次审批仍能放行工具，但不把一次批准偷换成持久 grant。
    """
    if not permission_gate_required(
        local_tools_allowed=local_tools_allowed, allow_web=allow_web
    ):
        return requested_mode, requested_default, ""
    cli_key = str(cli or "")
    disabled = [
        label
        for label, is_allowed in (
            ("本地工具已禁用", local_tools_allowed),
            ("出网已关闭", allow_web),
        )
        if not is_allowed
    ]
    by_kind = GATE_COMPATIBLE_PERMISSION_MODES.get(cli_key, {})
    if not by_kind:
        if cli_key in MODELESS_PERMISSION_PROVIDERS and not available:
            # 「本来就没有权限模式」的 provider（DSH）：闸表对它没有意义，交给调用方的
            # 「adapter 是否广告该模式」判定——显式模式直接 AcpProtocolError 拒掉，默认请求
            # 记 unsupported，两种都不会带着模式静默启动。受限轮的工具拦截不靠这里的
            # 模式裁决：`local_tools_policy` 的 deny_kinds 与 `allow_web` 在
            # `session/request_permission` 处理处（`tool_allowed` / `web_call_block_reason`）
            # 直接拒掉不该放行的工具；`permission_allow_policy` 只决定批准宽度（无模式
            # DSH 返回最宽 allow，带模式 DSH 返回空允许集），不是兜底。
            return requested_mode, requested_default, ""
        raise PermissionGateUnavailable(
            f"本轮{'、'.join(disabled)}：provider {cli_key!r} 无闸兼容模式表条目"
            f"（GATE_COMPATIBLE_PERMISSION_MODES 未收录），无法确认请求模式"
            f" {requested_mode!r} 会触发 session/request_permission，按 fail-closed 处理"
            f"——受限轮不启动（要放开这个 provider，先补它的闸兼容模式探针）"
        )
    kinds = _gate_restriction_kinds(
        local_tools_allowed=local_tools_allowed, allow_web=allow_web
    )
    allowed = _gate_allowed_modes(by_kind, kinds)
    if requested_mode in allowed:
        return requested_mode, requested_default, ""
    why = (
        f"请求模式 {requested_mode!r} 被排除"
        f"（{_gate_mode_exclusion_reason(cli_key, requested_mode, allowed)}），工具闸无法执行"
    )
    restricted = restricted_permission_mode(
        cli,
        available,
        local_tools_allowed=local_tools_allowed,
        allow_web=allow_web,
    )
    if not restricted:
        raise PermissionGateUnavailable(
            f"本轮{'、'.join(disabled)}：{why}；adapter 广告的 availableModes"
            f"（{','.join(available) or '无'}）里没有闸兼容的受限模式，按 fail-closed "
            f"拒绝以 {requested_mode!r} 静默启动本轮"
        )
    skipped = [
        str(mode)
        for mode in available
        if str(mode) not in allowed and str(mode) not in (requested_mode, restricted)
    ]
    skipped_note = ""
    if skipped:
        skipped_note = "；广告里其余非兼容模式同样排除（" + "；".join(
            f"{mode}：{_gate_mode_exclusion_reason(cli_key, mode, allowed)}"
            for mode in skipped
        ) + "）"
    evidence = GATE_MODE_EVIDENCE.get(cli_key, {}).get(
        restricted,
        "依据 provider 语义纳入，未做真实 adapter 探针；按 allow_once 逐请求裁决，"
        "provider 未发请求的类别由其沙箱兜底",
    )
    detail = (
        f"本轮{'、'.join(disabled)}：{why}{skipped_note}；"
        f"改用闸兼容模式 {restricted!r}（{evidence}）"
    )
    return restricted, False, detail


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


_ALLOW_KINDS_WIDEST: tuple[str, ...] = ("allow_always", "allow_once", "allow")
_ALLOW_KINDS_ONCE: tuple[str, ...] = ("allow_once", "allow")
_REJECT_KINDS: tuple[str, ...] = ("reject_once", "reject_always", "reject")


def permission_allow_policy(cli: str, permission_mode: str) -> tuple[tuple[str, ...], str]:
    """按 provider + 当前生效的权限模式给出可选的 allow kind（fail-closed）。

    - Claude / Codex 只有真实处于 full 模式（`bypassPermissions` /
      `agent-full-access`）才允许持久授权 `allow_always`；
    - 其余受限模式（如 Claude `default` / `plan` / `acceptEdits` / `auto`、Codex
      `read-only` / `workspace-write` / `agent`）只允许 `allow_once`，绝不把一次批准
      偷换成持久 grant；
    - DSH 没有 modes，只有广告为无模式的逐请求策略才允许 `allow_always`；
    - provider 或 mode 不明、以及 DSH 带上了未知 mode，一律 fail-closed（空 allow 集合）。
    """
    provider = str(cli or "").strip().lower()
    mode = str(permission_mode or "").strip()
    if provider == "dsh":
        if not mode:
            return _ALLOW_KINDS_WIDEST, "dsh_explicit_allow"
        return (), "fail_closed_unknown_mode"
    full_mode = DEFAULT_FULL_PERMISSION_MODES.get(provider)
    if full_mode is None:
        return (), "fail_closed_unknown_provider"
    if not mode:
        return (), "fail_closed_unknown_mode"
    if mode == full_mode:
        return _ALLOW_KINDS_WIDEST, "mode_full"
    if mode in PERMISSION_FALLBACK_ORDER.get(provider, ()):
        return _ALLOW_KINDS_ONCE, "mode_restricted"
    return (), "fail_closed_unknown_mode"


def permission_decision(
    params: Mapping[str, Any],
    *,
    cli: str = "",
    permission_mode: str = "",
    disallowed: Sequence[str] = (),
    deny_kinds: Collection[str] = _DENY_ACP_KINDS,
    allow_web: bool = False,
    web_reason: str = "",
) -> tuple[dict[str, Any], str]:
    """`session/request_permission` 的 `(result, policy)`（策略名用于审计日志）。"""
    call = params.get("toolCall")
    if not isinstance(call, Mapping):
        call = {}
    allowed = (not web_reason) and tool_allowed(
        call, disallowed=disallowed, deny_kinds=deny_kinds, allow_web=allow_web
    )
    allow_kinds, policy = permission_allow_policy(cli, permission_mode)
    if not allowed:
        wanted = _REJECT_KINDS
    elif allow_kinds:
        wanted = allow_kinds
    else:
        # 策略不明或 provider/mode 不匹配：fail-closed，选明确拒绝；没有拒绝选项则取消。
        wanted = _REJECT_KINDS
    options = params.get("options")
    if isinstance(options, Sequence):
        for kind in wanted:
            for option in options:
                if not isinstance(option, Mapping):
                    continue
                actual = str(option.get("kind") or "").strip().lower().replace("-", "_")
                if actual != kind:
                    continue
                option_id = option.get("optionId")
                if isinstance(option_id, str) and option_id:
                    return (
                        {"outcome": {"outcome": "selected", "optionId": option_id}},
                        policy,
                    )
    return {"outcome": {"outcome": "cancelled"}}, policy


def permission_outcome(
    params: Mapping[str, Any],
    *,
    cli: str = "",
    permission_mode: str = "",
    disallowed: Sequence[str] = (),
    deny_kinds: Collection[str] = _DENY_ACP_KINDS,
    allow_web: bool = False,
    web_reason: str = "",
) -> dict[str, Any]:
    """构造 `session/request_permission` 的 result（独立函数，便于单测）。

    只选择 adapter **明确提供**的选项（不发明选项、不把拒绝降级成允许）；选项 kind
    归一 `-`/`_` 以兼容 DSH 与标准 v1。allow 宽度由 `permission_allow_policy` 决定：
    受限模式只选 `allow_once`，只有真实 full 模式或 DSH 无模式策略才考虑
    `allow_always`；provider/mode 不明时 fail-closed（选拒绝或 cancelled）。
    一个可用选项都没有时回 `cancelled`（等价于不授权），不伪造 full。

    `web_reason` 非空表示调用方已判定该 web 调用必须拒（SSRF / 出网关闭），
    即使 `allow_web=True` 也拒——SSRF 是目标级判定，不是开关级判定。
    """
    result, _ = permission_decision(
        params,
        cli=cli,
        permission_mode=permission_mode,
        disallowed=disallowed,
        deny_kinds=deny_kinds,
        allow_web=allow_web,
        web_reason=web_reason,
    )
    return result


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
    if "模型覆盖已失效" in message:
        # `ModelOverrideInvalid` 的固定文案（见 domain.model_selection）：
        # 覆盖失效是独立错误码，便于前端给「恢复跟随本地默认」入口。
        return MODEL_OVERRIDE_INVALID_CODE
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
            "认证",
        )
    ):
        return "auth"
    if any(
        key in low
        for key in ("insufficient balance", "insufficient_quota", "quota exceeded", "billing")
    ):
        return "quota"
    if any(key in low for key in ("rate limit", "ratelimit", "429", "too many request")):
        return "rate_limit"
    if any(key in low for key in ("timeout", "timed out")):
        return "timeout"
    # provider 明确证明会话不存在/不可恢复：仅这一类才允许清空会话映射；
    # quota / auth 等通用失败不能被误判成 session_gone 而触发自动 session/new。
    if any(
        key in low
        for key in (
            "session not found",
            "session_not_found",
            "unknown session",
            "invalid session",
            "session does not exist",
            "no such session",
            "会话不存在",
            "会话已失效",
        )
    ):
        return "session_gone"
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
        # -- 会话配置/模式/可用命令通知的只读状态（不启停本地工具/skills）--
        #: 最近一次 `config_option_update` 广告的完整选项列表；None = 本轮尚未收到。
        self.config_options: list[dict[str, Any]] | None = None
        #: 最近一次 `current_mode_update` 的 currentModeId（只记录，不改权限门控）。
        self.current_mode_id: str = ""
        #: 最近一次 `available_commands_update` 的命令名/描述（只读记录，不执行）。
        self.available_commands: list[dict[str, str]] = []
        #: 本次 `map_update` 是否更新了对应状态（通知处理器据此刷新会话观测）。
        self.last_config_updated = False
        self.last_mode_updated = False
        self.last_commands_updated = False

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
        self.last_config_updated = False
        self.last_mode_updated = False
        self.last_commands_updated = False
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
            has_context = (
                payload.get("context_used") is not None and payload.get("context_size") is not None
            )
            if (
                not payload.get("measured")
                and not payload.get("cost_usd")
                and not any(tokens)
                and not has_context
            ):
                return []
            return [AcpEvent("usage", payload, self._next("usage"))]
        if kind == "plan":
            entries = update.get("entries")
            count = len(entries) if isinstance(entries, (list, tuple)) else 0
            message = f"计划已更新（{count} 步）" if count else "计划已更新"
            return [
                AcpEvent(
                    "progress", {"phase": "thinking", "message": message}, self._next("progress")
                )
            ]
        if kind == "config_option_update":
            raw = update.get("configOptions")
            if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
                self.config_options = normalize_config_options(raw)
                self.last_config_updated = True
            return []
        if kind == "current_mode_update":
            mode_id = update.get("currentModeId")
            if isinstance(mode_id, str) and mode_id.strip():
                self.current_mode_id = mode_id.strip()
                self.last_mode_updated = True
            return []
        if kind == "available_commands_update":
            raw = update.get("availableCommands")
            if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
                commands: list[dict[str, str]] = []
                for item in raw:
                    if not isinstance(item, Mapping):
                        continue
                    name = item.get("name")
                    if not isinstance(name, str) or not name.strip():
                        continue
                    desc = item.get("description")
                    commands.append(
                        {
                            "name": name.strip()[:128],
                            "description": (desc.strip()[:256] if isinstance(desc, str) else ""),
                        }
                    )
                self.available_commands = commands
                self.last_commands_updated = True
            return []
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
        # 上下文窗口用量是独立事实（DSH 官方 adapter 只报 used/size、不报分项）：
        # 只要 adapter 真给了两个整数就原样透传，不估算、不补 0；未提供就保持缺省。
        raw_used, raw_size = update.get("used"), update.get("size")
        used = (
            int(raw_used)
            if isinstance(raw_used, (int, float))
            and not isinstance(raw_used, bool)
            and int(raw_used) >= 0
            else None
        )
        size = (
            int(raw_size)
            if isinstance(raw_size, (int, float))
            and not isinstance(raw_size, bool)
            and int(raw_size) > 0
            else None
        )
        if used is not None and size is not None:
            payload["context_used"] = used
            payload["context_size"] = size
            payload["context_source"] = "acp_usage_update"
            payload["context_updated_at"] = round(time.time(), 3)
            logger.debug("ACP 上下文窗口 %d/%d (%.0f%%)", used, size, used / size * 100)
        elif used is not None or size is not None:
            logger.warning("ACP usage_update 上下文窗口不完整，已忽略 used=%r size=%r", used, size)
        return payload


def token_usage_of(payload: Mapping[str, Any]) -> TokenUsage:
    used = payload.get("context_used")
    size = payload.get("context_size")
    context_used = (
        used
        if isinstance(used, int) and not isinstance(used, bool) and used >= 0
        else None
    )
    context_size = (
        size if isinstance(size, int) and not isinstance(size, bool) and size > 0 else None
    )
    if context_used is None or context_size is None:
        context_used = None
        context_size = None
    has_context = context_used is not None and context_size is not None
    at = payload.get("context_updated_at")
    return TokenUsage(
        input=_int(payload.get("input_tokens")),
        output=_int(payload.get("output_tokens")),
        cache_read=_int(payload.get("cache_read_tokens")),
        cache_write=_int(payload.get("cache_write_tokens")),
        measured=bool(payload.get("measured")),
        source="acp",
        context_used=context_used,
        context_size=context_size,
        context_source="acp_usage_update" if has_context else "",
        context_at=(
            float(at)
            if has_context and isinstance(at, (int, float)) and not isinstance(at, bool)
            else None
        ),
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


def initialize_params() -> dict[str, Any]:
    """`initialize` 请求参数：正式轮与模型目录预检（item 551）共用同一份，避免漂移。"""
    return {
        "protocolVersion": ACP_PROTOCOL_VERSION,
        "clientCapabilities": {
            "fs": {"readTextFile": False, "writeTextFile": False},
            "terminal": False,
        },
        "clientInfo": {"name": "ashare-arena-listener", "version": __version__},
    }


LOAD_FAILED_NOTICE = (
    "\n\n（上一轮会话恢复失败，本轮已新开会话；"
    "以上为本轮最新事实，旧会话未完成的步骤以本轮任务为准。）"
)


#: 允许由本产品按 Agent 配置主动设置的 ACP config option（只认 adapter 实际广告的）。
#: 权限档位不走 config option 的 `mode`（DSH 不广告；Claude/Codex 的 ACP 客户端模式
#: 由各自 adapter 暴露，未在此路径硬造）。model/reasoning_effort 是 DSH 官方广告的
#: 两个标准 select（`MODEL_CONFIG_ID` / `REASONING_CONFIG_ID`）。
ALLOWED_CONFIG_OPTION_IDS = frozenset({"model", "reasoning_effort"})


def _config_option_values(option: Mapping[str, Any]) -> set[str]:
    values: set[str] = set()
    raw = option.get("options")
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            if isinstance(item.get("options"), Sequence):
                for sub in item.get("options") or []:
                    if isinstance(sub, Mapping) and isinstance(sub.get("value"), str):
                        values.add(str(sub["value"]))
            elif isinstance(item.get("value"), str):
                values.add(str(item["value"]))
    return values


def _normalize_choice(item: Mapping[str, Any]) -> dict[str, Any] | None:
    """保留 adapter 广告的选项名/描述（UI 要显示真实模型名，不能只给 opaque value）。"""
    value = item.get("value")
    if not isinstance(value, str):
        return None
    desc = item.get("description")
    choice: dict[str, Any] = {
        "value": value,
        "name": str(item.get("name") or value),
    }
    if isinstance(desc, str) and desc:
        choice["description"] = desc
    return choice


def _normalize_option_choices(option: Mapping[str, Any]) -> list[dict[str, Any]]:
    """收口 select 的 `options`：兼容平铺与 provider 分组（DSH model 用分组）。"""
    raw = option.get("options")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    choices: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        nested = item.get("options")
        if isinstance(nested, Sequence) and not isinstance(nested, (str, bytes)):
            group: dict[str, Any] = {
                "group": str(item.get("group") or ""),
                "name": str(item.get("name") or item.get("group") or ""),
                "options": [
                    choice
                    for sub in nested
                    if isinstance(sub, Mapping)
                    for choice in (_normalize_choice(sub),)
                    if choice is not None
                ],
            }
            if group["options"]:
                choices.append(group)
        else:
            choice = _normalize_choice(item)
            if choice is not None:
                choices.append(choice)
    return choices


def normalize_config_options(raw: Any) -> list[dict[str, Any]]:
    """把 adapter 广告的 `configOptions` 收成纯 JSON 形状（不信任未知字段）。

    保留 adapter 的选项标签与分组（`options`），否则 UI 只能展示
    `["provider","model"]` 原始串；可设置的值集合仍由 `values` 严格校验。
    """
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    options: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        option_id = item.get("id")
        option_type = item.get("type")
        if not isinstance(option_id, str) or not option_id:
            continue
        if option_type not in ("select", "boolean"):
            continue
        current = item.get("currentValue")
        if option_type == "select" and not isinstance(current, str):
            continue
        if option_type == "boolean" and not isinstance(current, bool):
            continue
        desc = item.get("description")
        choices = _normalize_option_choices(item) if option_type == "select" else []
        options.append(
            {
                "id": option_id,
                "name": str(item.get("name") or option_id),
                "description": desc if isinstance(desc, str) else "",
                "type": option_type,
                "category": str(item.get("category") or ""),
                "currentValue": current,
                "values": sorted(_config_option_values(item)) if option_type == "select" else [],
                "options": choices,
            }
        )
    return options


def validate_config_value(
    advertised: Sequence[Mapping[str, Any]], config_id: str, value: Any
) -> Mapping[str, Any]:
    """只允许设置 adapter 实际广告的 `model` / `reasoning_effort` 且值在广告选项里。"""
    if config_id not in ALLOWED_CONFIG_OPTION_IDS:
        raise AcpProtocolError(
            f"不支持设置 config option {config_id!r}（仅允许 model / reasoning_effort）"
        )
    option = next((o for o in advertised if o.get("id") == config_id), None)
    if option is None:
        if config_id == MODEL_CONFIG_ID:
            raise ModelOverrideInvalid(
                invalid_override_message(f"adapter 未广告 config option {config_id!r}")
            )
        raise AcpProtocolError(f"adapter 未广告 config option {config_id!r}")
    if option.get("type") == "select":
        if not isinstance(value, str) or value not in (option.get("values") or ()):
            if config_id == MODEL_CONFIG_ID:
                raise ModelOverrideInvalid(
                    invalid_override_message(
                        f"config option {config_id!r} 的值 {value!r} 不在 adapter 广告的选项内"
                    )
                )
            raise AcpProtocolError(
                f"config option {config_id!r} 的值 {value!r} 不在 adapter 广告的选项内"
            )
    elif option.get("type") == "boolean" and not isinstance(value, bool):
        raise AcpProtocolError(f"config option {config_id!r} 需要布尔值")
    return option


def capture_config_defaults(
    advertised: Sequence[Mapping[str, Any]],
) -> dict[str, str | bool]:
    """捕获新建会话在应用任何覆盖之前的本地默认配置（目前仅 `model`）。

    这份值是清除覆盖后把同一会话重置回本地默认的唯一可信依据；只从
    `session/new` 的原始 `configOptions` 取，`set_config_option` 之后绝不回写。
    """
    defaults: dict[str, str | bool] = {}
    for option in advertised:
        if option.get("id") != MODEL_CONFIG_ID:
            continue
        current = option.get("currentValue")
        if isinstance(current, (str, bool)) and current != "":
            defaults[MODEL_CONFIG_ID] = current
    return defaults


def verify_config_applied(
    advertised: Sequence[Mapping[str, Any]],
    requested: Mapping[str, str | bool],
) -> None:
    """重置模式下严格核对 adapter 返回的 `currentValue` 等于请求值，不符即失败。"""
    for config_id, expected in requested.items():
        option = next((o for o in advertised if o.get("id") == config_id), None)
        current = option.get("currentValue") if option is not None else None
        if (
            option is None
            or type(current) is not type(expected)
            or current != expected
        ):
            raise ModelResetFailed(
                f"config option {config_id!r} 重置未生效：期望 {expected!r}，"
                f"adapter 实际 {current!r}"
            )


async def run_acp_streaming(
    *,
    cli: str,
    command: str | Sequence[str],
    prompt: str,
    cwd: Path,
    session_id: str = "",
    resume_session_id: str = "",
    resume_error: str = "",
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
    config_values: Mapping[str, str | bool] | None = None,
    config_reset: bool = False,
    permission_mode: str | None = None,
    permission_mode_default: bool = False,
) -> RunResult:
    """起一个 ACP adapter 跑完一轮，回调形状与 `run_cli_streaming` 对齐。

    和 CLI 传输的差异只在这里：prompt 走 `session/prompt`，输出走 `session/update`
    通知；`result.stdout` 永远为空（ACP 没有 stdout 正文），正文由 `on_text` 流出。

    **跨轮复用**：`resume_session_id` 非空时，先按 adapter `initialize` 的
    `agentCapabilities` 判定能力（`loadSession` → `session/load`；否则
    `sessionCapabilities.resume` 是 Mapping（即使空 `{}`）→ `session/resume`），并在
    adapter 声明 `sessionCapabilities.list` 时用 `session/list` 精确匹配同一个会话。
    成功后用 `resume_prompt`（增量）而不是 `prompt`（全量 prompt），并抑制
    `session/update` 历史回放。任何失败都是明确终态（`AcpResumeError` /
    `AcpReuseTimeout`）：绝不悄悄 `session/new`，也不由 daemon 自动重开新会话。

    `config_values` 只允许设置 adapter 会话实际广告的 `model` / `reasoning_effort`
    选项；未知 id、未广告或不在广告枚举内的值一律抛 `AcpProtocolError`（不降级、
    不把猜测值发给 adapter）。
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
    # 本轮是否新建了会话 / 新建时捕获的本地默认 / 是否在会话上写过显式覆盖
    session_created = False
    config_defaults: dict[str, str | bool] = {}
    config_override_applied = False
    # item 570：DSH 官方 ACP 不报逐轮分项，从本地会话日志按轮读取实测 token；
    # 只在 DSH 路径启用，基线在发 prompt 前记录（不可用/损坏 → 保持未计量）。
    dsh_home: Path | None = resolve_dsh_home(env=full_env) if cli == "dsh" else None
    dsh_baseline: DshTurnBaseline | None = None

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
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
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
            result, permission_policy = permission_decision(
                params,
                cli=cli,
                permission_mode=active_permission_mode,
                disallowed=disallowed,
                deny_kinds=deny_kinds,
                allow_web=allow_web,
                web_reason=web_reason,
            )
            outcome = result.get("outcome")
            outcome_kind = (
                str(outcome.get("outcome") or "")
                if isinstance(outcome, Mapping)
                else str(outcome or "")
            )
            option_id = str(outcome.get("optionId") or "") if isinstance(outcome, Mapping) else ""
            # 权限决定审计：只记工具名/类别/判定，不落 rawInput（可能含路径或密钥）。
            logger.info(
                "ACP 权限决定 cli=%s session=%s mode=%s policy=%s tool=%s kind=%s outcome=%s option=%s "
                "allow_web=%s web_block=%s local_tools_allowed=%s",
                cli,
                status["session_id"] or "-",
                active_permission_mode or "-",
                permission_policy,
                redact_secrets(str(call.get("title") or tool_name_of(call) or "-"))[:120],
                str(call.get("kind") or "-")[:32],
                outcome_kind or "cancelled",
                option_id or "-",
                bool(allow_web),
                bool(web_reason),
                bool(local_tools_allowed),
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

    # 观测缓存：在 `handle_notification` 之前绑定（nonlocal 需要外层已声明）；
    # 同时避免握手前超时/RPC 错误收尾时出现未绑定局部变量。
    advertised_configs: list[dict[str, Any]] = []
    #: adapter 本轮握手回包是否真的带了 `configOptions` 键（空列表也算已观测）。
    config_options_observed = False

    async def handle_notification(message: Mapping[str, Any]) -> None:
        nonlocal advertised_configs, config_options_observed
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
            if mapper.last_config_updated and mapper.config_options is not None:
                # adapter 主动推完整 configOptions（含 currentValue）：刷新本轮观测，
                # 轮末 report_model_options 随 `turn_session` 来源回填服务端观测缓存。
                advertised_configs = list(mapper.config_options)
                config_options_observed = True
                logger.info(
                    "ACP 会话配置选项已更新：cli=%s session=%s options=%s",
                    cli,
                    status["session_id"] or "-",
                    ",".join(str(item.get("id") or "") for item in advertised_configs) or "-",
                )
            if mapper.last_mode_updated:
                logger.info(
                    "ACP 当前模式已更新（只记录，不改权限门控）：cli=%s session=%s mode=%s",
                    cli,
                    status["session_id"] or "-",
                    mapper.current_mode_id,
                )
            if mapper.last_commands_updated:
                logger.info(
                    "ACP 可用命令已更新（只读记录，不启停本地工具/skills）：cli=%s count=%d",
                    cli,
                    len(mapper.available_commands),
                )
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
    # 旧字段（历史回退率口径）；现在恢复失败是明确终态，恒 False，保留给老读端兼容。
    load_failed = False
    active_permission_mode = ""
    available_permission_modes: list[str] = []
    permission_mode_status = ""
    permission_mode_detail = ""
    requested_mode, requested_default = resolve_permission_request(
        cli, permission_mode, "default" if permission_mode_default else ""
    )
    try:
        init = await _wait_handshake(
            request("initialize", initialize_params()),
            phase="initialize",
            budget=min(timeout, HANDSHAKE_TIMEOUT_SECONDS),
        )
        protocol_version = init.get("protocolVersion")
        if protocol_version not in (None, ACP_PROTOCOL_VERSION):
            logger.warning("ACP adapter 协商到协议版本 %s（本端只实现 v1）", protocol_version)
        # `initialize.authMethods` 只是 adapter 广告「支持哪些登录方式」，不是「当前未登录」：
        # codex-acp 2.11.0 无条件返回 ApiKey/ChatGPT 等方法（见 getCodexAuthMethods），
        # 因此这里绝不能因非空而拒绝本轮。真正要求认证由后续请求的 `authRequired`
        # 错误（文案 `Authentication required`，见 is_auth_required_error）表达，
        # 届时按 `auth` 明确失败（不读 CLI 凭据、不降级 CLI）。
        capabilities = init.get("agentCapabilities")
        # item 227：adapter 是否支持把静态段追加进 system 提示词。探测失败只降级 inline。
        system_capable = supports_system_prompt_append(capabilities)
        mcp_caps = (
            capabilities.get("mcpCapabilities") if isinstance(capabilities, Mapping) else None
        )
        supports_http_mcp = bool(isinstance(mcp_caps, Mapping) and mcp_caps.get("http"))
        servers: list[dict[str, Any]] = (
            [dict(server) for server in mcp_servers] if supports_http_mcp else []
        )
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
        # 跨轮复用：`session/list` 校验持久会话，再按能力走 `session/resume`（DSH
        # 官方，不重放旧 update）或 `session/load`。失败明确报错，绝不静默 `session/new`。
        session_caps = AcpSessionCapabilities.from_agent_capabilities(capabilities)
        resume_method = session_caps.resume_method
        session_result: Mapping[str, Any] = {}
        if resume_error:
            raise AcpResumeError("reuse_failed", resume_error)
        if resume_session_id:
            if not resume_method:
                raise AcpResumeError(
                    "reuse_unsupported",
                    "当前 ACP adapter 未声明会话恢复能力（session/resume 或 loadSession），"
                    f"无法续接上一轮会话 {resume_session_id}；本轮未启动新会话，"
                    "请显式开始新会话后再发消息",
                )
            # 官方 DSH `sessionCapabilities.list`：先按 cwd 精确查持久会话。
            # 不存在就明确失败——绝不按时间/最近挑一个同 cwd 的会话顶替，也不悄悄新建。
            if session_caps.list_sessions:
                seen_cursors: set[str] = set()
                cursor = ""
                matched = False
                while True:
                    try:
                        listed = await asyncio.wait_for(
                            request(
                                "session/list",
                                session_list_params(str(cwd), cursor=cursor),
                            ),
                            timeout=min(timeout, SESSION_LOAD_TIMEOUT_SECONDS),
                        )
                        page_sessions, next_cursor = parse_session_list(listed)
                        matched = find_listed_session(
                            page_sessions, resume_session_id, cwd=str(cwd)
                        )
                    except TimeoutError:
                        logger.warning(
                            "ACP session/list 超时（session=%s），本轮不新建会话",
                            resume_session_id,
                        )
                        await _kill_tree(process)
                        raise AcpReuseTimeout(
                            "session/list 超时；本轮未启动新会话，请显式开始新会话后再发消息"
                        ) from None
                    except (
                        _AcpRpcError,
                        AcpProtocolError,
                        AcpAdapterExited,
                        OSError,
                        TypeError,
                        ValueError,
                    ) as exc:
                        if is_auth_required_error(exc):
                            code = "auth"
                            detail = (
                                "上一轮 ACP 会话校验需要认证（session/list）："
                                f"{redact_secrets(str(exc))}；本轮未启动新会话，"
                                "请完成产品受控认证后再发消息"
                            )
                        else:
                            code = "reuse_failed"
                            detail = (
                                "上一轮 ACP 会话校验失败（session/list）："
                                f"{redact_secrets(str(exc)) or exc.__class__.__name__}；"
                                "本轮未启动新会话，请显式开始新会话后再发消息"
                            )
                        raise AcpResumeError(code, detail) from exc
                    if matched or not next_cursor or next_cursor in seen_cursors:
                        break
                    seen_cursors.add(cursor)
                    cursor = next_cursor
                if not matched:
                    raise AcpResumeError(
                        "reuse_not_found",
                        f"上一轮 ACP 会话 {resume_session_id} 在当前工作目录的持久会话中"
                        "不存在（session/list 未找到）；本轮未启动新会话，"
                        "请显式开始新会话后再发消息",
                    )
            status["suppress_updates"] = True
            # 复用路径**不带 systemPrompt**：会话里上一轮 `session/new` 已经注入过，
            # 再发一遍会改写前缀，把服务端的 prefix cache 整段打断（item 227 追加）。
            # 配置变了不会走到这里——daemon 用 rebuild_key 直接换新会话。
            load_params: dict[str, Any] = {
                "sessionId": resume_session_id,
                **session_resume_params(cwd, servers),
            }
            if meta := claude_acp_session_meta(cli):
                load_params["_meta"] = meta
            try:
                session_result = await asyncio.wait_for(
                    request(resume_method, load_params),
                    timeout=min(timeout, SESSION_LOAD_TIMEOUT_SECONDS),
                )
                if not isinstance(session_result, Mapping):
                    session_result = {}
                # DSH `session/resume` 合法回包可能只有 configOptions，不要求回显 sessionId。
                acp_session_id = resume_session_id
                status["session_reused"] = True
                system_channel = SYSTEM_CHANNEL_REUSED
                logger.info(
                    "ACP 会话复用成功：cli=%s method=%s adapter_session=%s origin_session=%s",
                    cli,
                    resume_method,
                    acp_session_id,
                    session_id or "-",
                )
                if on_progress is not None:
                    await on_progress("已复用上一轮会话")
            except TimeoutError:
                logger.warning("ACP 会话复用超时（session=%s），放弃本进程", resume_session_id)
                await _kill_tree(process)
                raise AcpReuseTimeout(
                    f"{resume_method} 超时；本轮未启动新会话，请显式开始新会话后再发消息"
                ) from None
            except (
                _AcpRpcError,
                AcpProtocolError,
                AcpAdapterExited,
                OSError,
                ValueError,
            ) as exc:
                logger.warning(
                    "ACP 会话复用失败（session=%s，method=%s）：%s；本轮不新建会话",
                    resume_session_id,
                    resume_method,
                    redact_secrets(str(exc)) or exc.__class__.__name__,
                )
                code = "auth" if is_auth_required_error(exc) else "reuse_failed"
                if code == "auth":
                    detail = (
                        f"上一轮 ACP 会话 {resume_session_id} 恢复需要认证（{resume_method}）："
                        f"{redact_secrets(str(exc))}；本轮未启动新会话，"
                        "请完成产品受控认证后再发消息"
                    )
                else:
                    detail = (
                        f"上一轮 ACP 会话 {resume_session_id} 恢复失败（{resume_method}）："
                        f"{redact_secrets(str(exc)) or exc.__class__.__name__}；"
                        "本轮未启动新会话，请显式开始新会话后再发消息"
                    )
                raise AcpResumeError(code, detail) from exc
        if not acp_session_id:
            new_params: dict[str, Any] = {"cwd": str(cwd), "mcpServers": servers}
            if meta := claude_acp_session_meta(cli):
                new_params["_meta"] = meta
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
                if "systemPrompt" not in new_params or is_auth_required_error(exc):
                    # 认证要求与 systemPrompt 无关：不换参数重试，直接按 auth 失败收场。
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
            session_result = new_session
            system_channel = new_channel
            session_created = True
        status["session_id"] = acp_session_id
        config_options_observed = isinstance(session_result, Mapping) and (
            "configOptions" in session_result
        )
        advertised_configs = normalize_config_options(
            session_result.get("configOptions") if isinstance(session_result, Mapping) else None
        )
        if session_created:
            # 本地默认只在 session/new 的原始 configOptions 里可信：必须先于任何覆盖捕获
            config_defaults = capture_config_defaults(advertised_configs)
        if config_values:
            try:
                for config_id, value in config_values.items():
                    validate_config_value(advertised_configs, config_id, value)
                if not config_reset:
                    # 非重置的 set_config_option 就是 owner 明确覆盖：从此会话可能残留该覆盖
                    config_override_applied = True
                for config_id, value in config_values.items():
                    config_params: dict[str, Any] = {
                        "sessionId": acp_session_id,
                        "configId": config_id,
                        "value": value,
                    }
                    option_type = next(
                        item.get("type")
                        for item in advertised_configs
                        if item.get("id") == config_id
                    )
                    if option_type == "boolean":
                        config_params["type"] = "boolean"
                    config_result = await _wait_handshake(
                        request("session/set_config_option", config_params),
                        phase="session/set_config_option",
                        budget=min(timeout, HANDSHAKE_TIMEOUT_SECONDS),
                    )
                    updated_configs = normalize_config_options(
                        config_result.get("configOptions")
                        if isinstance(config_result, Mapping)
                        else None
                    )
                    if isinstance(config_result, Mapping) and "configOptions" in config_result:
                        config_options_observed = True
                    if not updated_configs:
                        raise AcpProtocolError(
                            "session/set_config_option 没有返回 configOptions"
                        )
                    advertised_configs = updated_configs
                if config_reset:
                    # ACP 没有 unset：重置后必须核对 adapter 回包 currentValue 真是本地默认
                    verify_config_applied(advertised_configs, config_values)
            except _AcpRpcError as exc:
                if config_reset:
                    raise ModelResetFailed(redact_secrets(str(exc))) from exc
                raise
            except AcpProtocolError as exc:
                if config_reset:
                    raise ModelResetFailed(str(exc)) from exc
                raise
            logger.info(
                "ACP 会话配置已%s：cli=%s session=%s keys=%s",
                "重置" if config_reset else "设置",
                cli,
                acp_session_id,
                ",".join(sorted(config_values)),
            )
        # 权限档位（provider 原生 mode id）：默认 full（Claude bypassPermissions / Codex
        # agent-full-access）或 owner 显式选择。必须由该 adapter 在本次会话广告的
        # availableModes 校验，并调用 session/set_mode 后核对 currentModeId。
        # - 广告 full → 用真实 id 应用并核对，status=in_effect；
        # - 默认 full 未广告 → 仅按 provider 优先级降级到最宽可用 mode，status=partial；
        # - 显式模式未广告 / set_mode 未生效 → fail-closed（绝不写 prompt 冒充、不退回 CLI）。
        raw_modes = session_result.get("modes") if isinstance(session_result, Mapping) else None
        raw_available = raw_modes.get("availableModes") if isinstance(raw_modes, Mapping) else None
        if isinstance(raw_available, (list, tuple)):
            for entry in raw_available:
                if isinstance(entry, Mapping) and entry.get("id"):
                    available_permission_modes.append(str(entry["id"]))
        current_mode = (
            str(raw_modes.get("currentModeId") or "") if isinstance(raw_modes, Mapping) else ""
        )
        if not requested_mode:
            # 没有可请求模式（如 DSH）时，session/new 广告的 currentModeId 是观察到的当前模式。
            active_permission_mode = current_mode
        # 权限闸要按 session/new 回包里的 availableModes 判断，所以只能在建会话后执行。
        # fail-closed 时先 close/cancel 刚建的会话，避免 adapter 侧堆积空会话。
        gate_detail = ""
        status["permission_requested"] = requested_mode
        if requested_mode:
            try:
                requested_mode, requested_default, gate_detail = gated_permission_request(
                    cli,
                    requested_mode,
                    requested_default,
                    available_permission_modes,
                    local_tools_allowed=local_tools_allowed,
                    allow_web=allow_web,
                )
                status["permission_requested"] = requested_mode
            except PermissionGateUnavailable:
                await _discard_permission_failed_session(
                    request, notify, session_caps.close, acp_session_id, timeout
                )
                # N-3：会话已丢弃，本轮结果不得再上报为「本轮创建/活跃会话」。
                session_created = False
                status["session_id"] = ""
                raise
        if requested_mode:
            target_mode = requested_mode
            if not available_permission_modes:
                if requested_default:
                    permission_mode_status = "unsupported"
                    permission_mode_detail = (
                        f"默认 full 模式 {requested_mode!r} 不可用：adapter 未广告任何权限模式"
                    )
                    logger.info(
                        "ACP 默认权限档位未生效（adapter 无 modes）：cli=%s session=%s requested=%s",
                        cli,
                        acp_session_id,
                        requested_mode,
                    )
                else:
                    raise AcpProtocolError(
                        f"该 ACP adapter 不广告权限模式，拒绝请求的 mode={requested_mode}"
                    )
            else:
                if target_mode not in available_permission_modes:
                    if requested_default:
                        fallback = fallback_permission_mode(cli, available_permission_modes)
                        if not fallback:
                            permission_mode_status = "unsupported"
                            permission_mode_detail = (
                                f"默认 full 模式 {requested_mode!r} 与可用模式 "
                                f"{','.join(available_permission_modes)} 无匹配降级"
                            )
                            target_mode = ""
                        else:
                            target_mode = fallback
                    else:
                        raise AcpProtocolError(
                            f"请求的权限模式 {requested_mode!r} 不在 adapter 广告的 "
                            f"availableModes（{','.join(available_permission_modes)}）内"
                        )
                if target_mode:
                    mode_result = await _wait_handshake(
                        request(
                            "session/set_mode",
                            {"sessionId": acp_session_id, "modeId": target_mode},
                        ),
                        phase="session/set_mode",
                        budget=min(timeout, HANDSHAKE_TIMEOUT_SECONDS),
                    )
                    if isinstance(mode_result, Mapping) and isinstance(
                        mode_result.get("modes"), Mapping
                    ):
                        updated_modes = mode_result["modes"]
                        current_mode = str(updated_modes.get("currentModeId") or target_mode)
                    else:
                        current_mode = target_mode
                    if current_mode != target_mode:
                        raise AcpProtocolError(
                            f"session/set_mode 未生效：请求 {target_mode!r}，"
                            f"adapter 实际 {current_mode!r}"
                        )
                    active_permission_mode = current_mode
                    if gate_detail:
                        permission_mode_status = "partial"
                        permission_mode_detail = gate_detail
                    elif target_mode == requested_mode:
                        permission_mode_status = "in_effect"
                        permission_mode_detail = ""
                    else:
                        permission_mode_status = "partial"
                        permission_mode_detail = (
                            f"默认 full 模式 {requested_mode!r} 未被 adapter 广告；"
                            f"已应用最宽可用模式 {target_mode!r}"
                        )
                    logger.info(
                        "ACP 权限档位已设置：cli=%s session=%s requested=%s mode=%s status=%s",
                        cli,
                        acp_session_id,
                        requested_mode,
                        active_permission_mode,
                        permission_mode_status,
                    )
        elif cli == "dsh":
            # DSH 没有 modes：权限只能逐次 request_permission 选择 adapter 明确提供的
            # 最宽 allow；有 allow 才允许，没有就 cancelled，不可能冒充 full mode。
            permission_mode_status = "partial"
            permission_mode_detail = (
                "DSH 无权限模式；工具请求仅在 request_permission 明确提供 allow 时自动选最宽 allow"
            )
        if permission_mode_status == "partial" and permission_mode_detail:
            logger.info(
                "ACP 权限档位真实能力为 partial：cli=%s session=%s %s",
                cli,
                acp_session_id,
                permission_mode_detail,
            )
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
                    channel=(SYSTEM_CHANNEL_INLINE if resumed_without_system else system_channel),
                    context_session_id=acp_session_id,
                    load_failed=load_failed,
                    session_reused=bool(status["session_reused"]),
                    resume_supported=session_caps.resume_supported,
                    resume_method=session_caps.resume_method,
                )
            )
        prompt_text = (
            prompt if resumed_without_system else (resume_prompt if used_resume else prompt)
        )
        if system_channel != SYSTEM_CHANNEL_INLINE and not resumed_without_system:
            # 静态段已经在会话的 system 里（本轮新注入，或上一轮遗留），用户消息只发动态段；
            # 动态段为空时只发一个短触发语，绝不能把 system prompt 再塞进用户消息。
            dynamic_text = resume_prompt_dynamic if used_resume else prompt_dynamic
            prompt_text = dynamic_text or "请根据会话中的 system prompt 处理本轮唤醒。"
        if load_failed:
            # 复用判定通过但 load 真的失败：本轮按新会话全量跑，交接卡（只在计划换会话时
            # 生成）没有预置。补一行可读的降级说明，避免 agent 把旧会话的进度当仍然有效。
            # 必须放在动态段选择之后：否则 system 通道成功时会用 prompt_dynamic 覆盖掉它。
            prompt_text = f"{prompt_text}{LOAD_FAILED_NOTICE}"
        if dsh_home is not None and acp_session_id:
            dsh_baseline = await asyncio.to_thread(
                read_dsh_turn_baseline,
                sessions_root=dsh_home / "sessions",
                cwd=cwd,
                session_id=acp_session_id,
            )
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
            # 进程已被杀：prompt 已发出也照抹（与 native 内层超时同口径，只抹字段不发 RPC）。
            if session_created:
                session_created = False
                status["session_id"] = ""
        except AcpAdapterExited as exc:
            status["error"] = redact_secrets(str(exc))
            status["error_code"] = "crash"
            # adapter 进程已退出：本轮新建的会话号随进程失效，同样不再上报。
            if session_created:
                session_created = False
                status["session_id"] = ""
        except _AcpRpcError as exc:
            status["error"] = redact_secrets(str(exc))
            status["error_code"] = classify_error(str(exc))
        # 一轮正常收尾后按能力显式关会话：官方 DSH 的 session/close 会冲刷持久日志，
        # 下一个进程/Listener 重启后才能从 session/list + session/resume 接上。
        # 关闭失败不影响本轮已产出的回答（下一轮恢复失败会再明确报错）。
        if (
            session_caps.close
            and acp_session_id
            and not status["error"]
            and not status["timed_out"]
            and not status["cancelled"]
        ):
            try:
                await asyncio.wait_for(
                    request("session/close", {"sessionId": acp_session_id}),
                    timeout=min(timeout, SESSION_LOAD_TIMEOUT_SECONDS),
                )
            except (
                _AcpRpcError,
                AcpAdapterExited,
                TimeoutError,
                OSError,
                ValueError,
            ) as exc:
                logger.warning(
                    "ACP session/close 失败（session=%s）：%s",
                    acp_session_id,
                    redact_secrets(str(exc)) or exc.__class__.__name__,
                )
        # item 570：DSH 的逐轮真实分项只在本地会话日志里（session/close 已冲刷，
        # 正常路径直接可读）；失败/超时轮不强读，拿不到就保持未计量。
        if (
            dsh_home is not None
            and dsh_baseline is not None
            and acp_session_id
            and not usage.measured
            and not status["error"]
            and not status["timed_out"]
        ):
            local_usage = await wait_dsh_turn_usage(
                sessions_root=dsh_home / "sessions",
                cwd=cwd,
                session_id=acp_session_id,
                baseline=dsh_baseline,
                timeout=DSH_USAGE_WAIT_SECONDS,
            )
            if local_usage is not None:
                usage = usage.grown(local_usage.usage)
                if on_usage is not None:
                    await on_usage(usage)
                if on_usage_event is not None:
                    await on_usage_event(local_usage.event_payload(usage))
    except _AcpRpcError as exc:
        status["error"] = redact_secrets(str(exc))
        status["error_code"] = classify_error(str(exc))
        # 建会话后、发 prompt 前的 RPC 失败（如 session/set_mode 回错误、set_config 被拒）：
        # 本轮新建的会话不算本轮会话（与 native `_discard_created_session` 同口径；legacy
        # 进程在 finally 里 _shutdown，不需要再发 close/cancel）。
        if session_created and not status["prompt_started"]:
            session_created = False
            status["session_id"] = ""
    except AcpAdapterExited as exc:
        status["error"] = redact_secrets(str(exc))
        status["error_code"] = "crash"
        # 进程已经没了，本轮新建的会话号也随之失效：只抹上报字段，不再对一个
        # 不存在的目标发 close/cancel（权限闸失败那条分支进程还活着，才需要发 RPC 回收）。
        if session_created and not status["prompt_started"]:
            session_created = False
            status["session_id"] = ""
    except AcpProtocolError as exc:
        status["error"] = redact_secrets(str(exc))
        status["error_code"] = str(
            getattr(exc, "code", "") or classify_error(str(exc))
        )
        # 建会话后的协议裁决失败（模式未广告 / set_mode 未生效等）：同样不再上报本轮
        # 新建的会话（PermissionGateUnavailable 在异常点已自行清过，这里不重复）。
        if session_created and not status["prompt_started"]:
            session_created = False
            status["session_id"] = ""
    except AcpResumeError as exc:
        # 会话恢复失败是明确终态：绝不落到 session/new 静默新建，也不由 daemon 重试覆写原因。
        status["error"] = redact_secrets(str(exc))
        status["error_code"] = exc.code
    except AcpReuseTimeout as exc:
        # 会话恢复超时同样明确失败：不换新进程悄悄新建，用户需显式开始新会话。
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
        # 进程已被杀掉：本轮新建的会话号随进程失效，`prompt_started` 不再豁免（与内层
        # 超时同口径）；上面 `_AcpRpcError`/`AcpProtocolError`（进程可能还活着）仍只在
        # prompt 未发出时清。当前树内 prompt 之后的 await 均自行吞异常/有界超时，没有
        # prompt_started=True 落到此处的路径（R2 核实），这里只是把口径对齐。
        if session_created:
            session_created = False
            status["session_id"] = ""
    except (OSError, ValueError) as exc:
        status["error"] = redact_secrets(f"ACP 协议失败：{exc}")
        status["error_code"] = "protocol"
        # 与非协议失败同一口径：本轮新建但没发出 prompt 的会话不算本轮会话。
        if session_created and not status["prompt_started"]:
            session_created = False
            status["session_id"] = ""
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
        stderr=error,
        debug_stderr=stderr_text,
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
        config_options=advertised_configs,
        config_options_observed=config_options_observed,
        session_created=session_created,
        active_session_id=str(status["session_id"]),
        config_defaults=config_defaults,
        config_override_applied=config_override_applied,
        permission_mode=active_permission_mode,
        available_permission_modes=available_permission_modes,
        permission_mode_requested=str(status.get("permission_requested") or ""),
        permission_mode_status=permission_mode_status,
        permission_mode_detail=permission_mode_detail,
    )


async def _discard_permission_failed_session(
    request: Callable[[str, Mapping[str, Any]], Awaitable[dict[str, Any]]],
    notify: Callable[[str, Mapping[str, Any]], Awaitable[None]],
    close_capable: bool,
    session_id: str,
    timeout: float,
) -> None:
    """受限轮 fail-closed：尽最大努力关掉 `session/new` 刚建的会话并留日志。"""
    if not session_id:
        return
    try:
        if close_capable:
            await asyncio.wait_for(
                request("session/close", {"sessionId": session_id}),
                timeout=min(timeout, SESSION_LOAD_TIMEOUT_SECONDS),
            )
        else:
            await notify("session/cancel", {"sessionId": session_id})
        logger.warning("ACP 失败轮已清理本轮新建会话（session=%s）", session_id)
    except Exception as exc:  # noqa: BLE001 - 清理失败只记日志，不改变原轮失败结论
        logger.warning(
            "ACP 失败轮清理新建会话失败（session=%s）：%s",
            session_id,
            redact_secrets(str(exc)) or exc.__class__.__name__,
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
