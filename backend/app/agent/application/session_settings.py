"""会话策略的读写用例（服务端）。

策略本身由 listener 执行（`app/agent/listener/session_policy.py`），服务端只负责：

- 用户端读「有效策略 + 最近一次换会话原因」；
- 用户端写策略（只影响下一轮，不打断当前轮，不清已存会话）；
- listener 上报最近一次换会话原因，供用户端/Admin 解释。

复用开关仍走 `acp_reuse_enabled`（老接口 `/chat/acp-reuse` 不变），本模块不重复存一份。
"""

from __future__ import annotations

import time
from typing import Any
from uuid import UUID

from app.agent.domain.ports import ConversationRepositoryPort
from app.agent.listener.acp.session_reuse import (
    DEFAULT_HANDOFF_TURNS,
    DEFAULT_ROTATE_TOKENS,
)

SESSION_MODES = ("continuous", "daily", "idle")
MODE_LABELS = {
    "continuous": "持续复用",
    "daily": "每日重建",
    "idle": "空闲后重建",
}
DEFAULT_SESSION_MODE = "continuous"
MAX_IDLE_MINUTES = 7 * 24 * 60
MAX_SWITCH_REASON_CHARS = 120
#: `/new` 是用户显式换会话：落一条一次性标记，下一轮 prompt 消费它登记摘要。
#: 不能靠 listener 的 rotation_reason——`/new` 已把记录清空，下一轮拿不到候选记录。
NEW_SESSION_REASON = "用户 /new 切换会话"


def normalize_policy(payload: dict[str, Any] | None) -> dict[str, Any]:
    """把任意输入收口成可落库的策略；未知/越界值按安全默认处理。

    这里不抛错：用户端可能提交旧版本前端没带的字段，静默丢掉比 422 更稳。但
    `mode` 非法会退回 `continuous`，不会因为拼错就悄悄变成「每轮重建」。
    """
    data = payload if isinstance(payload, dict) else {}
    mode = str(data.get("mode") or DEFAULT_SESSION_MODE).strip().lower()
    if mode not in SESSION_MODES:
        mode = DEFAULT_SESSION_MODE

    def _int(name: str, *, minimum: int, maximum: int, default: int = 0) -> int:
        raw = data.get(name)
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            return default
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return default
        if value < minimum:
            return default
        return min(value, maximum)

    idle = _int("idle_minutes", minimum=0, maximum=MAX_IDLE_MINUTES)
    if mode == "idle" and idle <= 0:
        # 没有窗口的空闲模式不可执行，退回复用，避免变成「每轮重建」
        mode = DEFAULT_SESSION_MODE
    return {
        "mode": mode,
        "idle_minutes": idle,
        # 缺省/脏值落到服务端默认，与 listener 的 env 默认值一致；显式 0 仍表示关闭。
        "rotate_tokens": _int(
            "rotate_tokens",
            minimum=0,
            maximum=1_000_000_000,
            default=DEFAULT_ROTATE_TOKENS,
        ),
        "handoff_turns": _int(
            "handoff_turns", minimum=0, maximum=50, default=DEFAULT_HANDOFF_TURNS
        ),
    }


def _capabilities(
    settings: dict[str, Any], *, cli: str | None, reuse_enabled: bool
) -> dict[str, Any]:
    """能力三态：支持 / 实际启用 / 未知，不从客户端名字推断原生记忆。

    - `session_recovery`：agent 绑定了受支持执行端＝supported，绑定了别的执行端＝
      unsupported，没绑定＝unknown；是否启用看账户复用开关，`observed_transport`
      只来自 listener 最近一次真正换会话的上报，没上报就是 unknown。
    - `native_memory`：仓库没有适配器上报的「原生记忆开关」事实，因此**一律 unknown**，
      不因为 cli 叫 claude / codex 就宣称它开了或关了。
    """
    status = "unknown"
    reason = "agent 未绑定执行端，无法判断"
    if cli and cli in ("claude", "codex"):
        status = "supported"
        reason = ""
    elif cli:
        status = "unsupported"
        reason = f"当前执行端 {cli} 未实现跨轮恢复"
    last_switch = settings.get("last_switch")
    observed = ""
    if isinstance(last_switch, dict):
        observed = str(last_switch.get("transport") or "")
    return {
        "session_recovery": {
            "supported": status,
            "enabled": "enabled" if reuse_enabled else "disabled",
            "observed_transport": observed or "unknown",
            "reason": reason,
        },
        "native_memory": {
            "supported": "unknown",
            "enabled": "unknown",
            "reason": "客户端原生记忆没有适配器上报的事实，不能从客户端名称推断",
        },
    }


def _effective(policy: dict[str, Any], *, reuse_enabled: bool) -> dict[str, Any]:
    normalized = normalize_policy(policy)
    return {
        **normalized,
        "mode_label": MODE_LABELS[normalized["mode"]],
        "reuse_enabled": reuse_enabled,
    }


class GetSessionPolicy:
    def __init__(self, conversations: ConversationRepositoryPort) -> None:
        self.conversations = conversations

    async def execute(self, *, agent_id: UUID, cli: str | None = None) -> dict[str, Any]:
        settings = await self.conversations.get_session_settings(agent_id=agent_id)
        supported = bool(cli) and cli in ("claude", "codex")
        return {
            "policy": normalize_policy(settings.get("policy")),
            "effective": _effective(
                settings.get("policy") or {},
                reuse_enabled=bool(settings.get("reuse_enabled", True)),
            ),
            "supported": supported,
            "cli": cli or "",
            "supported_reason": (
                ""
                if supported
                else (
                    "agent 未绑定执行端，会话策略暂不生效"
                    if not cli
                    else f"当前执行端 {cli} 不支持跨轮续用/恢复（仅 claude / codex 支持）"
                )
            ),
            "last_switch": settings.get("last_switch"),
            "capabilities": _capabilities(
                settings, cli=cli, reuse_enabled=bool(settings.get("reuse_enabled", True))
            ),
            "modes": [
                {"value": mode, "label": MODE_LABELS[mode]} for mode in SESSION_MODES
            ],
        }


class SetSessionPolicy:
    def __init__(self, conversations: ConversationRepositoryPort) -> None:
        self.conversations = conversations

    async def execute(self, *, agent_id: UUID, payload: dict[str, Any]) -> dict[str, Any]:
        policy = normalize_policy(payload)
        await self.conversations.set_session_policy(agent_id=agent_id, policy=policy)
        settings = await self.conversations.get_session_settings(agent_id=agent_id)
        return {
            "policy": policy,
            "effective": _effective(
                policy, reuse_enabled=bool(settings.get("reuse_enabled", True))
            ),
            "last_switch": settings.get("last_switch"),
            "message": "已保存；下一轮按新策略决定是否重建会话，当前轮不中断",
        }


class ReportSessionSwitch:
    """listener 每次真正换会话（新开/轮换/跨日/配置重建）后上报一次。"""

    def __init__(self, conversations: ConversationRepositoryPort) -> None:
        self.conversations = conversations

    async def execute(
        self,
        *,
        agent_id: UUID,
        reason: str,
        mode: str = "",
        transport: str = "",
        session_id: str = "",
        line: str = "",
        at: float | None = None,
    ) -> dict[str, Any]:
        text = " ".join(str(reason or "").split())[:MAX_SWITCH_REASON_CHARS]
        stamp = time.time() if at is None else float(at)
        info = {
            "at": round(stamp, 3),
            "reason": text,
            "mode": str(mode or "")[:32],
            "transport": str(transport or "")[:16],
            # 只留会话号前缀：够用户/Admin 对上是哪条线，又不存完整 provider id
            "session_id": str(session_id or "")[:12],
            "line": str(line or "")[:32],
        }
        await self.conversations.set_session_last_switch(agent_id=agent_id, info=info)
        return info
