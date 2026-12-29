"""ACP 会话生命周期的纯协议辅助（不启动进程、不落库、不读凭据）。

把「adapter 到底声明了哪些会话能力」从 ``transport`` / ``native_runtime`` 里拆出来，
两个 runner 和测试共用同一份判定，避免再出现「字段是空对象被 Python 当成 False」这类
本地布尔推断。官方 DSH ACP 0.3.0-rc.4 的 ``sessionCapabilities`` 形状是
``{"close": {}, "list": {}, "resume": {}}``——空 Mapping 表示「支持」，不是「没有」。

这里只实现协议侧的事实与参数/结果校验；「这一轮该不该复用」仍由
``session_reuse.py`` 的持久记录与策略决定，「恢复失败怎么告诉用户」由 daemon 决定。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: 恢复上一轮 ACP 会话失败的 error_code 全集：本轮明确失败，不新建、不重发、不删除旧记录。
ACP_RESUME_FAILURE_CODES = frozenset(
    {"reuse_unsupported", "reuse_not_found", "reuse_failed", "reuse_timeout"}
)
#: provider 明确证明会话已不存在/不可恢复的失败类别。只有这一类才允许清空 ACP 会话映射；
#: quota / rate_limit / auth / timeout 等通用 provider 错误必须保留映射，避免下一轮误开新会话。
ACP_SESSION_UNRECOVERABLE_CODES = frozenset({"session_gone"})


@dataclass(frozen=True, slots=True)
class AcpSessionCapabilities:
    """adapter 在 ``initialize`` 里声明的会话生命周期能力。"""

    load_session: bool = False
    resume: bool = False
    list_sessions: bool = False
    close: bool = False
    #: `sessionCapabilities.options`（item 551）：免建会话拉模型目录 `session/options`。
    options: bool = False

    @classmethod
    def from_agent_capabilities(cls, capabilities: object) -> AcpSessionCapabilities:
        """从 ``initialize.agentCapabilities`` 读能力；缺字段一律按不支持，不猜测。"""
        if not isinstance(capabilities, Mapping):
            return cls()
        session_caps = capabilities.get("sessionCapabilities")
        if not isinstance(session_caps, Mapping):
            session_caps = {}
        return cls(
            load_session=capabilities.get("loadSession") is True,
            # 官方 ACP/DSH 用**映射**广播能力（常为 `{}`），不能对值取 bool：
            # `bool({}) is False` 会把「支持 resume」误判成「不支持」。
            resume=isinstance(session_caps.get("resume"), Mapping),
            list_sessions=isinstance(session_caps.get("list"), Mapping),
            close=isinstance(session_caps.get("close"), Mapping),
            # claude-agent-acp 0.110.1 / codex-acp 2.11.0 实测均返回 `options: {}`。
            options=isinstance(session_caps.get("options"), Mapping),
        )

    @property
    def resume_method(self) -> str:
        """按 ACP 代际选择恢复 RPC；优先官方 loadSession（会重放历史），否则 resume。"""
        if self.load_session:
            return "session/load"
        if self.resume:
            return "session/resume"
        return ""

    @property
    def resume_supported(self) -> bool:
        return bool(self.resume_method)


def session_list_params(cwd: str | Path, cursor: str = "") -> dict[str, Any]:
    """``session/list`` 参数：官方 DSH 要求绝对路径并按物理目录精确过滤。"""
    params: dict[str, Any] = {"cwd": str(Path(cwd).expanduser().resolve())}
    if cursor:
        params["cursor"] = cursor
    return params


def session_options_params(cwd: str | Path) -> dict[str, Any]:
    """``session/options`` 参数（item 551）：免建会话读目录，不挂任何 MCP server。

    只传 ``cwd`` 与空 ``mcpServers``：预检不是一轮对话，不注入竞技场工具、
    不写会话落盘（Claude 侧 persist=false；Codex 侧不建 thread）。
    """
    return {"cwd": str(Path(cwd).expanduser().resolve()), "mcpServers": []}


#: Claude Agent SDK 会话级隔离选项（item 562）。``claude-agent-acp`` 默认把用户
#: ``settings.json`` 里的 ``SessionStart`` hooks / 全局 MCP 一起带进 Arena 会话：
#: hooks 在 CLI initialize 阶段串行执行，慢 hook 会把 ``q.initializationResult()``
#: 拖过 Arena 的 60s 复用超时（表现为 ``reuse_timeout`` + 同机 ``claude auth status``
#: 5s 探测超时）。这里只关掉「设置文件/插件定义的 hooks」与「用户全局 MCP」：
#: - ``disableAllHooks: true`` 来自 SDK ``Settings``，不禁用 adapter 自己通过
#:   ``options.hooks`` 注册的 programmatic hooks（实测 PreToolUse 仍生效）；
#: - ``strictMcpConfig: true`` 只保留 ``session/new|load`` 传入的 Arena MCP，
#:   与 claude CLI 传输的 ``--strict-mcp-config`` 对齐；
#: - 不改 ``settingSources``（默认仍加载 user/project/local），保留用户 ``env``
#:   （provider/baseUrl/model）与认证配置；不碰权限模式，认证错误仍 fail-closed。
def claude_acp_session_meta(cli: str) -> dict[str, Any]:
    """返回该 cli 的 ACP 会话请求 ``_meta``；非 Claude 返回空 dict（不污染其它 adapter）。

    只给 ``session/new`` / ``session/load`` / ``session/resume`` / ``session/options``
    这类会创建/恢复 Claude 会话的请求使用；每次返回新 dict，调用方可以安全改写。
    """
    if cli != "claude":
        return {}
    return {"claudeCode": {"options": {"settings": {"disableAllHooks": True}, "strictMcpConfig": True}}}


def parse_session_list(result: object) -> tuple[list[dict[str, str]], str]:
    """校验收到的 ``session/list`` 结果，返回 ``(sessions, nextCursor)``。

    畸形结果抛 ``TypeError``：调用方必须显式失败，不能把畸形响应当「空列表」再悄悄
    新开会话。
    """
    if not isinstance(result, Mapping):
        raise TypeError("session/list 返回不是对象")
    raw_sessions = result.get("sessions")
    if not isinstance(raw_sessions, (list, tuple)):
        raise TypeError("session/list 没有返回 sessions 列表")
    sessions: list[dict[str, str]] = []
    for item in raw_sessions:
        if not isinstance(item, Mapping):
            raise TypeError("session/list 的 session 项不是对象")
        session_id = item.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            raise TypeError("session/list 的 session 项缺少 sessionId")
        raw_cwd = item.get("cwd")
        sessions.append(
            {
                "sessionId": session_id,
                "cwd": str(raw_cwd) if isinstance(raw_cwd, str) else "",
            }
        )
    raw_cursor = result.get("nextCursor")
    cursor = raw_cursor if isinstance(raw_cursor, str) and raw_cursor else ""
    return sessions, cursor


def _norm_dir(path: str) -> str:
    # DSH 用物理目录身份（symlink 归一）判断 cwd；这里保持同一口径。
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def find_listed_session(
    sessions: list[dict[str, str]], session_id: str, *, cwd: str | Path | None = None
) -> bool:
    """精确匹配 ``sessionId``（且 cwd 同目录），绝不按时间/最近挑替代会话。"""
    expected_id = str(session_id or "")
    if not expected_id:
        return False
    wanted_dir = _norm_dir(str(cwd)) if cwd is not None else ""
    for item in sessions:
        if item.get("sessionId") != expected_id:
            continue
        listed_cwd = item.get("cwd") or ""
        # 查询带了 cwd 就必须有逐项同目录的证据：缺 cwd 的条目不能当作匹配。
        return not (wanted_dir and (not listed_cwd or _norm_dir(listed_cwd) != wanted_dir))
    return False


def session_list_has_exact(
    result: object, session_id: str, *, cwd: str | Path | None = None
) -> tuple[bool, str]:
    sessions, cursor = parse_session_list(result)
    return find_listed_session(sessions, session_id, cwd=cwd), cursor


def session_resume_params(cwd: str | Path, mcp_servers: list[dict[str, Any]]) -> dict[str, Any]:
    """``session/resume`` / ``session/load`` 请求参数。"""
    return {
        "cwd": str(Path(cwd).expanduser().resolve()),
        "mcpServers": mcp_servers,
    }


def same_directory(left: str | Path, right: str | Path) -> bool:
    return _norm_dir(str(left)) == _norm_dir(str(right))
