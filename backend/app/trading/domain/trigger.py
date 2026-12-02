"""触发单实体（保护单 / 条件单的意图，`docs/design/execution-chain.md` §4.1）。

> 触发单是**独立生命周期**：未触发的意图不塞进 `oms_order`，只有真正下出的子单才是委托。
> 本模块只放实体与枚举；触发判定、认领、状态流转属于 PR-3 的引擎（S1 核心）。

字段口径：
- `qty` 是计划量，`reserved_qty` 是当前有效量（OCO 两腿共享，查询时按组去重不叠加）；
- `status` 是触发单自己的状态，不是 `OrderStatus`；子单状态看 `child_order_id`；
- `trigger_spec` / `action_spec` 是条件与动作 DSL，本片只做 JSONB 落库，不解释。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID

from app.shared.kernel.trading_rules import Side

#: 条件 DSL（价格/封单量/时间等，PR-3 解析）
TriggerSpec = dict[str, Any]
#: 动作 DSL（下子单的方向/价格形式/数量，PR-3 解析）
ActionSpec = dict[str, Any]


class TriggerKind(StrEnum):
    """触发单种类。OCO 两腿分别用 `oco_stop` / `oco_profit`。"""

    STOP_LOSS = "stop_loss"
    TAKE_PROFIT = "take_profit"
    OCO_STOP = "oco_stop"
    OCO_PROFIT = "oco_profit"
    CONDITIONAL = "conditional"


class TriggerStatus(StrEnum):
    """触发单状态。`rejected` 是触发单终态，与订单状态无关（订单没有 rejected）。"""

    PENDING_FILL = "pending_fill"
    ARMED = "armed"
    PAUSED = "paused"
    FIRING = "firing"
    CHILD_LIVE = "child_live"
    FILLED = "filled"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    REJECTED = "rejected"


class OcoRole(StrEnum):
    """OCO 组内的腿。"""

    STOP = "stop"
    PROFIT = "profit"


@dataclass(slots=True)
class OrderTrigger:
    """一条触发单（`oms_order_trigger` 的领域形态）。

    只做数据载体：仓储负责读写映射，业务状态流转由 PR-3 的引擎驱动。
    """

    account_id: UUID
    code: str
    side: Side
    kind: TriggerKind
    status: TriggerStatus
    qty: int
    trigger_spec: TriggerSpec
    action_spec: ActionSpec
    id: int | None = None
    agent_id: UUID | None = None
    reserved_qty: int = 0
    oco_group: UUID | None = None
    oco_role: OcoRole | None = None
    parent_order_id: int | None = None
    child_order_id: int | None = None
    child_idempotency_key: str | None = None
    fire_seq: int = 0
    last_observed_price: Decimal | None = None
    last_seal_volume: int | None = None
    last_quote_as_of: datetime | None = None
    armed_at: datetime | None = None
    triggered_at: datetime | None = None
    firing_since: datetime | None = None
    valid_until: datetime | None = None
    expires_reason: str | None = None
    last_block_reason: str | None = None
    last_block_at: datetime | None = None
    retry_count: int = 0
    reason: str = ""
    trace_id: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
