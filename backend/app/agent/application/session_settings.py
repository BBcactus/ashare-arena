"""会话策略的读写用例（服务端）。

策略本身由 listener 执行（`app/agent/listener/session_policy.py`），服务端只负责：

- 用户端读「有效策略 + 最近一次换会话原因」；
- 用户端写策略（只影响下一轮，不打断当前轮，不清已存会话）；
- listener 上报最近一次换会话原因，供用户端/Admin 解释。

复用开关仍走 `acp_reuse_enabled`（老接口 `/chat/acp-reuse` 不变），本模块不重复存一份。
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from app.agent.domain.native_memory import normalize_native_memory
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
    settings: dict[str, Any],
    *,
    cli: str | None,
    reuse_enabled: bool,
    observed: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """能力三态：支持 / 实际启用 / 未知，**不按执行端名字推断恢复能力**。

    - `session_recovery`：`supported` 只来自最近一次运行时上报的事实——
      ACP 是 `initialize` 的 `agentCapabilities.sessionCapabilities.resume`（空对象
      `{}` 也算声明，布尔值不算），CLI 是实际 preset 是否提供 `--resume`；`resume_method`
      是实际握手/调用方式（`session/resume` / `session/load` / `cli --resume`）。
      没有上报事实＝unknown，不因为 cli 叫 dsh / claude 就宣称支持或不支持。
      `observed_transport` 优先取最近一轮的 `transport`，没有再看最近一次换会话上报。
      是否启用看账户复用开关。
    - `native_memory`：只采用适配器只读探测上报的 `observed.native_memory`（由 listener
      探测 Claude 设置 / Codex features 等可验证信号）；没上报或格式不合法时保持 unknown，
      不因为 cli 叫 claude / codex 就宣称它开了或关了。
    """
    last_switch = settings.get("last_switch")
    observed_transport = ""
    if isinstance(last_switch, Mapping):
        observed_transport = str(last_switch.get("transport") or "").strip()[:16]

    reported: bool | None = None
    resume_method = ""
    if isinstance(observed, Mapping):
        transport = str(observed.get("transport") or "").strip()[:16]
        if transport:
            observed_transport = transport
        candidate = observed.get("resume_supported")
        if isinstance(candidate, bool):
            reported = candidate
        raw_method = observed.get("resume_method")
        if isinstance(raw_method, str):
            resume_method = raw_method.strip()[:64]

    if reported is True:
        status = "supported"
        reason = ""
    elif reported is False:
        status = "unsupported"
        reason = "最近一次传输层握手未声明会话恢复能力"
    else:
        status = "unknown"
        reason = (
            "尚无执行端能力上报，不能按执行端名称推断恢复能力"
            if cli
            else "agent 未绑定执行端，无法判断"
        )
    return {
        "session_recovery": {
            "supported": status,
            "enabled": "enabled" if reuse_enabled else "disabled",
            "observed_transport": observed_transport or "unknown",
            "resume_method": resume_method,
            "reason": reason,
        },
        "native_memory": normalize_native_memory(
            observed.get("native_memory") if isinstance(observed, Mapping) else None
        ),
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

    async def execute(
        self,
        *,
        agent_id: UUID,
        cli: str | None = None,
        observed: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        settings = await self.conversations.get_session_settings(agent_id=agent_id)
        capabilities = _capabilities(
            settings,
            cli=cli,
            reuse_enabled=bool(settings.get("reuse_enabled", True)),
            observed=observed,
        )
        recovery = capabilities["session_recovery"]
        supported = recovery["supported"] == "supported"
        if supported:
            supported_reason = ""
        elif not cli:
            supported_reason = "agent 未绑定执行端，会话策略暂不生效"
        elif recovery["supported"] == "unknown":
            supported_reason = "尚无执行端能力上报，会话策略是否生效暂无法判断"
        else:
            supported_reason = f"最近一次传输层握手不支持会话恢复：{recovery['reason']}"
        return {
            "policy": normalize_policy(settings.get("policy")),
            "effective": _effective(
                settings.get("policy") or {},
                reuse_enabled=bool(settings.get("reuse_enabled", True)),
            ),
            "supported": supported,
            "cli": cli or "",
            "supported_reason": supported_reason,
            "last_switch": settings.get("last_switch"),
            "capabilities": capabilities,
            "modes": [{"value": mode, "label": MODE_LABELS[mode]} for mode in SESSION_MODES],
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
