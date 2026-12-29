"""唤醒队列 → 投递账本的 agent 镜像（item 425 · 设计 §5.1 Phase 2）。

`wake_queue` 是 agent 唤醒的**执行队列**，`event_delivery` 是所有消费者共用的
**投递事实与状态**。Phase 1 只写 user/room/notification/feishu 行（S1–S4），agent
路径以 `wake_queue` 为准；本模块把两者接起来：入队成功即在同一事务里镜像一行
`consumer_kind=agent / status=delivered`，认领、收尾、跳过时按唤醒状态同步推进。
`wake_id` 是两表现成的 join key（`docs/design/event-driven-channels-feishu.md` §5.1）。

两条硬约束：

1. **同事务**：镜像与唤醒写在同一个数据库事务里，事件详情才能立刻看到「投给了谁」；
2. **账本不能拖垮唤醒**：每次写入都包在 `SAVEPOINT` 里，失败只回滚这一小段并记
   warning（带 `exc_info`），唤醒本身照常提交——唤醒是主链路，账本是观测面。
"""
from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.events.domain.priority import HUMAN_DIRECTIVE
from app.shared.events.infrastructure.models import Event, EventDelivery

logger = logging.getLogger(__name__)

#: `event_delivery.consumer_kind` 里 agent 的取值（设计 §5.2 预留行，本片开始有数据）。
AGENT_CONSUMER_KIND = "agent"

#: 唤醒状态 → 投递状态（`docs/data-model.md` §event_delivery 的五态 + 旁路）。
#: - `queued` 只是排上队，对账本而言已经投递；
#: - `claimed` / `running` 都被 listener 取走了，账本同看「已认领」；
#: - `done` 是 agent 处理完并回执，落终态 `acked`；
#: - `dead` / `skipped` / `discarded` 是旁路终态；
#: - `coalesced` 表示这条唤醒被合进另一条，事件本身仍算消费过。
_WAKE_TO_DELIVERY = {
    "queued": "delivered",
    "claimed": "claimed",
    "running": "claimed",
    "done": "acked",
    "dead": "failed",
    "skipped": "skipped",
    "discarded": "skipped",
    "coalesced": "consumed",
}


def delivery_mode(event_type: str) -> str:
    """投递方式：人在对话里点名（`human.directive`）是定向，其余是订阅命中。

    口径见设计 §5.2：`subscription` 只给「订阅匹配」用，`targeted` 给「有人明确
    指定这个消费者」用。群聊 `@` 与单聊指令在事件层都是 `human.directive`。
    """
    return "targeted" if event_type == HUMAN_DIRECTIVE else "subscription"


def delivery_status(wake_status: str) -> str | None:
    """唤醒状态 → 账本状态；账本不认识的状态返回 None（不猜、不落库）。"""
    return _WAKE_TO_DELIVERY.get(wake_status)


async def record_wake_delivery(
    session: AsyncSession,
    *,
    event_id: int,
    agent_ids: Sequence[UUID],
    wake_id: int,
    now: datetime,
) -> None:
    """把「这些 agent 被这条事件唤醒」镜像成 `event_delivery` 行（同事务）。

    幂等靠唯一键 `(event_id, consumer_kind, consumer_id, mode)` 的
    `ON CONFLICT DO NOTHING`：重放 / 合并 / 重入都不会产生第二行。
    """
    if not agent_ids:
        return
    try:
        # 读事件类型也在 savepoint 里：任何一步失败都只回滚这一小段，别污染外层事务。
        async with session.begin_nested():
            event_type = await session.scalar(
                select(Event.type).where(Event.id == event_id)
            )
            if event_type is None:
                return
            mode = delivery_mode(event_type)
            values = [
                {
                    "event_id": event_id,
                    "consumer_kind": AGENT_CONSUMER_KIND,
                    "consumer_id": str(agent_id),
                    "mode": mode,
                    "status": "delivered",
                    "payload": {"wake_id": wake_id},
                    "wake_id": wake_id,
                    "delivered_at": now,
                }
                for agent_id in agent_ids
            ]
            await session.execute(
                pg_insert(EventDelivery)
                .values(values)
                .on_conflict_do_nothing(
                    index_elements=[
                        EventDelivery.event_id,
                        EventDelivery.consumer_kind,
                        EventDelivery.consumer_id,
                        EventDelivery.mode,
                    ]
                )
            )
    except Exception:
        logger.warning(
            "event_delivery.agent_mirror_failed event_id=%s wake_id=%s",
            event_id,
            wake_id,
            exc_info=True,
        )


async def sync_wake_status(
    session: AsyncSession,
    *,
    wake_ids: Sequence[int],
    status: str,
    now: datetime,
) -> None:
    """按唤醒状态推进账本行；账本里没有对应行时静默跳过（历史数据 / 已清理）。"""
    delivery_status_value = delivery_status(status)
    if not wake_ids or delivery_status_value is None:
        return
    values: dict[str, Any] = {"status": delivery_status_value, "updated_at": now}
    if delivery_status_value == "claimed":
        values["claimed_at"] = now
    elif delivery_status_value == "acked":
        # 终态回执：内部通道的 acked 口径与 `add_deliveries` 一致（两个时刻同时补）。
        values["consumed_at"] = now
        values["acked_at"] = now
    try:
        async with session.begin_nested():
            await session.execute(
                update(EventDelivery)
                .where(
                    EventDelivery.consumer_kind == AGENT_CONSUMER_KIND,
                    EventDelivery.wake_id.in_(list(wake_ids)),
                )
                .values(**values)
            )
    except Exception:
        logger.warning(
            "event_delivery.agent_status_sync_failed wake_ids=%s status=%s",
            list(wake_ids),
            status,
            exc_info=True,
        )


async def repoint_event_delivery(
    session: AsyncSession, *, event_ids: Sequence[int], wake_id: int
) -> None:
    """拆批时按**事件**把账本行的 join key 挪到续批的根唤醒。

    `repoint_wake_delivery` 是按唤醒整条挪（合并时旧唤醒行会被删掉）；拆批时两条
    唤醒都还在，只有一部分成员换了归属，所以必须按 `event_id` 精确挪——只按
    `wake_id` 挪会把留在原批的成员一起带走，本批收尾时它们就再也收不到 acked。
    """
    if not event_ids:
        return
    try:
        async with session.begin_nested():
            await session.execute(
                update(EventDelivery)
                .where(
                    EventDelivery.consumer_kind == AGENT_CONSUMER_KIND,
                    EventDelivery.event_id.in_(list(event_ids)),
                )
                .values(wake_id=wake_id)
            )
    except Exception:
        logger.warning(
            "event_delivery.agent_event_repoint_failed event_ids=%s wake_id=%s",
            list(event_ids),
            wake_id,
            exc_info=True,
        )


async def repoint_wake_delivery(
    session: AsyncSession, *, from_wake_ids: Sequence[int], wake_id: int
) -> None:
    """唤醒被合并进另一条时，把账本行的 join key 挪过去（不复制行、不丢历史）。

    合并只发生在 `wake_queue` 内部：被合并的唤醒行会被删除，但 `event_delivery`
    是事实账本，不能跟着消失——改 `wake_id` 指向新的根唤醒即可。
    """
    if not from_wake_ids:
        return
    try:
        async with session.begin_nested():
            await session.execute(
                update(EventDelivery)
                .where(EventDelivery.wake_id.in_(list(from_wake_ids)))
                .values(wake_id=wake_id)
            )
    except Exception:
        logger.warning(
            "event_delivery.agent_repoint_failed from=%s to=%s",
            list(from_wake_ids),
            wake_id,
            exc_info=True,
        )
