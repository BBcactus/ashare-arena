"""出站投递 dispatcher（设计 §4.5）：认领账本行 → 调外部通道 → 写回执。

三条边界（本模块的存在理由）：

1. **外部 HTTP I/O 只在这里**：事件 hook（`channels.py`）只写 DB，绝不在业务事务里
   发网络请求；dispatcher 反过来**只改 `event_delivery` 的回执列**，不碰业务表。
2. **事务分段**：认领一个短事务 → 提交 → 发 HTTP → 再开一个短事务写回执。
   飞书慢或挂掉时，业务事务早已提交，也不会长时间占着行锁。
3. **辅助通道不拖垮主流程**：单条发送失败只推进它自己的状态（退避 / 死信），
   下一条继续；认领失败才向上抛，让调度器把这一轮记成失败。

handler 按 `consumer_kind` 注册（`register_delivery_handler`）；飞书实现在
`infrastructure/feishu_outbound.py`，import 即注册。测试注入假 handler 即可，
不连真实飞书。
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from app.notification.domain.delivery import retry_delay_seconds
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.events.domain.models import DeliveryItem
from app.shared.events.domain.ports import EventStorePort
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_utc

logger = logging.getLogger(__name__)

__all__ = [
    "DeliveryHandler",
    "DeliveryResult",
    "DispatchDeliveries",
    "DispatchReport",
    "StoreFactory",
    "register_delivery_handler",
    "registered_kinds",
]


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    """一次外部发送的结果；`ok=False` 的 `error` 会进 `event_delivery.last_error`。"""

    ok: bool
    external_ref: str | None = None
    error: str | None = None
    #: 卡片被拒后降级成纯文本仍发成功（设计 §4.9）
    degraded: bool = False
    note: str = ""

    @classmethod
    def success(
        cls,
        external_ref: str | None = None,
        *,
        degraded: bool = False,
        note: str = "",
    ) -> DeliveryResult:
        return cls(ok=True, external_ref=external_ref, degraded=degraded, note=note)

    @classmethod
    def failure(cls, error: str) -> DeliveryResult:
        return cls(ok=False, error=error or "unknown error")


DeliveryHandler = Callable[[DeliveryItem], Awaitable[DeliveryResult]]
StoreFactory = Callable[[], AbstractAsyncContextManager[EventStorePort]]

_handlers: dict[str, DeliveryHandler] = {}


def register_delivery_handler(kind: str, handler: DeliveryHandler) -> None:
    """按 `consumer_kind` 注册外部通道 handler（重复注册以后者为准，便于测试替换）。"""
    _handlers[kind] = handler


def registered_kinds() -> tuple[str, ...]:
    return tuple(sorted(_handlers))


@dataclass(slots=True)
class DispatchReport:
    claimed: int = 0
    acked: int = 0
    retried: int = 0
    expired: int = 0
    lease_lost: int = 0
    finish_errors: int = 0

    def to_payload(self) -> dict[str, int]:
        return {
            "claimed": self.claimed,
            "acked": self.acked,
            "retried": self.retried,
            "expired": self.expired,
            "lease_lost": self.lease_lost,
            "finish_errors": self.finish_errors,
        }


@asynccontextmanager
async def _default_store() -> AsyncIterator[EventStorePort]:
    async with session_scope() as session:
        yield SqlEventStore(session)


class DispatchDeliveries:
    """一轮认领 + 发送 + 回写；由 `DataScheduler.add_interval_job` 周期驱动。"""

    def __init__(
        self,
        *,
        handlers: Mapping[str, DeliveryHandler] | None = None,
        store_factory: StoreFactory | None = None,
        clock: Callable[[], datetime] = now_utc,
        batch_size: int = 50,
        lease_seconds: int = 60,
    ) -> None:
        self._handlers = dict(handlers if handlers is not None else _handlers)
        self._store_factory: StoreFactory = store_factory or _default_store
        self._clock = clock
        self._batch_size = batch_size
        self._lease_seconds = lease_seconds

    async def execute(self) -> DispatchReport:
        report = DispatchReport()
        if not self._handlers:
            return report

        # 第一段事务：认领即提交，HTTP 在事务外做
        async with self._store_factory() as store:
            items = await store.claim_deliveries(
                kinds=tuple(self._handlers),
                now=self._clock(),
                limit=self._batch_size,
                lease_seconds=self._lease_seconds,
            )
        report.claimed = len(items)

        for item in items:
            handler = self._handlers.get(item.consumer_kind)
            if handler is None:
                # 认领按 kinds 过滤过，正常不会走到；多实例滚动发布时 handler 可能先下线。
                # 不能静默丢掉已认领的行（会卡在 claimed 到租约过期），落一次失败让它退避。
                result = DeliveryResult.failure(
                    f"未注册 {item.consumer_kind} 的投递 handler"
                )
            else:
                result = await self._send(handler, item)

            # 第二段事务：只写这一行的回执，逐条提交（一条坏行不连坐其它行）
            try:
                async with self._store_factory() as store:
                    outcome = await self._finish(store, item, result)
            except Exception:
                report.finish_errors += 1
                logger.exception(
                    "投递回执写入失败 delivery=%s event=%s（租约到期后会重发）",
                    item.id,
                    item.event_id,
                )
                continue
            setattr(report, outcome, getattr(report, outcome) + 1)
        return report

    async def _send(
        self, handler: DeliveryHandler, item: DeliveryItem
    ) -> DeliveryResult:
        try:
            return await handler(item)
        except Exception as exc:  # 外部通道任何异常都只能落成一次失败重试
            logger.warning(
                "通道发送抛异常 delivery=%s kind=%s consumer=%s",
                item.id,
                item.consumer_kind,
                item.consumer_id,
                exc_info=True,
            )
            return DeliveryResult.failure(f"{type(exc).__name__}: {exc}")

    async def _finish(
        self, store: EventStorePort, item: DeliveryItem, result: DeliveryResult
    ) -> str:
        now = self._clock()
        if result.ok:
            updated = await store.finish_delivery(
                item.id, status="acked", now=now, external_ref=result.external_ref
            )
            await self._audit(store, item, result, now=now, exhausted=False)
            return "acked" if updated else "lease_lost"

        exhausted = item.attempts >= item.max_attempts
        next_attempt_at = None
        if not exhausted:
            next_attempt_at = now + timedelta(
                seconds=retry_delay_seconds(item.attempts)
            )
        await store.finish_delivery(
            item.id,
            status="failed",
            now=now,
            last_error=result.error,
            next_attempt_at=next_attempt_at,
            outcome="expired" if exhausted else None,
        )
        await self._audit(store, item, result, now=now, exhausted=exhausted)
        return "expired" if exhausted else "retried"

    async def _audit(
        self,
        store: EventStorePort,
        item: DeliveryItem,
        result: DeliveryResult,
        *,
        now: datetime,
        exhausted: bool,
    ) -> None:
        """外部通道写操作落审计；测试用的假 store 没有 session 时跳过。"""
        session = getattr(store, "session", None)
        if session is None:
            return
        detail: dict[str, Any] = {
            "delivery_id": item.id,
            "event_id": item.event_id,
            "consumer_kind": item.consumer_kind,
            "consumer_id": item.consumer_id,
            "attempts": item.attempts,
            "max_attempts": item.max_attempts,
            "exhausted": exhausted,
            "degraded": result.degraded,
            "at": now.isoformat(),
        }
        if result.external_ref:
            detail["external_ref"] = result.external_ref
        if result.error:
            detail["error"] = result.error
        if result.note:
            detail["note"] = result.note
        await audit_record(
            session,
            AuditRecord(
                actor_type="system",
                actor_id=item.consumer_kind,
                action="channel.outbound",
                result="success" if result.ok else "failed",
                subject_type="event",
                subject_id=str(item.event_id),
                detail=detail,
            ),
        )
