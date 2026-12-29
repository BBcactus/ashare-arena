"""自动执行总开关（item 136，`agent.autoexec_enabled`）。

owner 的裁决（2026-11-24）：`autoexec_enabled=false`（建表默认值）时，
**一切「平台触发」的下单请求一律拒绝**；撤单永远放行，owner 本人会话（access=full）不拦。

这是 held 会话唯一的前置总开关（item 480 起没有 auto_level 档位与每日笔数额度）：

    autoexec_enabled（总开关）→ access（held/full）→ 交易时段 → 账户 mandate

- `held` = 平台唤醒后自主（event/schedule/agenda/风控告警）；
- `full` = owner 显式指令（用户 JWT、本地 dev），不受本闸限制——
  「关掉自动执行」不等于「owner 不能让 agent 动手」。

读开关的值由调用方从仓储取（`TradingRepository.agent_autoexec_enabled`），
本模块只做纯判断，方便单测覆盖闸门先后关系。
"""
from __future__ import annotations

from uuid import UUID

from app.shared.events.domain.models import AccessLevel
from app.shared.kernel.errors import Forbidden

#: agent 未开启自动执行，平台不代其下单
CODE_AUTOEXEC_DISABLED = "risk.autoexec_disabled"


def ensure_autoexec_allowed(
    *,
    enabled: bool | None,
    agent_id: UUID,
    session_access: str,
    session_id: str | None = None,
) -> None:
    """平台触发的下单先过总开关；不通过抛 `risk.autoexec_disabled`。

    `enabled=None` 表示仓储里查不到该 agent（并发删除等）——后续的账户绑定校验
    会把它拦成 `account.not_bound`，这里不重复抛错。撤单路径不调用本函数。
    """
    if enabled is None or enabled:
        return
    if session_access.strip().lower() != AccessLevel.HELD.value:
        return
    raise Forbidden(
        "该 agent 未开启自动执行，平台不会代其下单；"
        "owner 直接指令仍可执行，或到 agent 详情打开「自动执行」",
        code=CODE_AUTOEXEC_DISABLED,
        detail={
            "agent_id": agent_id,
            "session_id": session_id,
            "switch": "agent.autoexec_enabled",
        },
    )
