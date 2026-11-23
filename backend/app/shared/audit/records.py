"""审计记录（append-only）。`audit_log.result` 口径：success / rejected / failed。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: 下单审计 `detail` 里的会话授权标记键：「这单是谁的指令」。
#: `held` = 平台唤醒后 agent 自主下的（计入每日自主笔数）；`full` = owner 显式指令。
#: 订单表没有 origin/access 列，所以配额统计（见 `shared.audit.store.count_held_orders`）
#: 与事后复盘都以这条标记为口径。
ORDER_ACCESS_KEY = "access"
HELD_ACCESS = "held"
FULL_ACCESS = "full"


@dataclass(frozen=True, slots=True)
class AuditRecord:
    actor_type: str                    # owner / agent / system / admin
    actor_id: str
    action: str                        # place_order / cancel_order / match.fill
    result: str                        # success / rejected / failed
    subject_type: str | None = None
    subject_id: str | None = None
    trace_id: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    # 调用方没传就从请求上下文兜底（`shared.audit.context`），内部任务则为 None
    client_ip: str | None = None
    user_agent: str | None = None
