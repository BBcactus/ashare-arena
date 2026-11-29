"""孤儿账户归档：给 `capital_account` 置 `archived_at`，只归档、绝不删行。

为什么单开一个用例：看板是只读诊断，「能修」的那部分走 `data_repair`（重新采集/重算），
而孤儿账户不是数据缺口，是**一笔资产归属不明的账**——只能由人确认后归档。所以这里
强制两步：`dry_run` 先回预览（哪条账户、名下现金/持仓、归档后有效账户数变化），
`apply` 才真写，并且写前再跑一遍同一套守卫（防止预览后账户又有了持仓）。

守卫在 `system/domain/data_health.py:plan_orphan_archive`，这里只做编排与审计。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as _audit_record
from app.shared.kernel.errors import NotFound
from app.shared.kernel.time import now_cn
from app.system.domain.data_health import (
    AccountArchiveFacts,
    plan_orphan_archive,
)

AUDIT_ACTION = "admin.data_health.orphan-archive"
AUDIT_SUBJECT_TYPE = "capital_account"


class ArchiveStorePort(Protocol):
    async def account_facts(self, account_id: UUID) -> AccountArchiveFacts | None: ...

    async def archive_account(self, account_id: UUID, at: datetime) -> int: ...


class AuditStorePort(Protocol):
    async def audit(self, entry: AuditRecord) -> None: ...


@dataclass(frozen=True, slots=True)
class ArchiveOutcome:
    """归档结果：`applied=False` 时要么是 dry_run，要么被守卫拒了（看 `refusal`）。"""

    applied: bool
    dry_run: bool
    allowed: bool
    refusal: str | None
    preview: dict[str, Any]

    def to_payload(self) -> dict[str, Any]:
        return {
            "applied": self.applied,
            "dry_run": self.dry_run,
            "allowed": self.allowed,
            "refusal": self.refusal,
            "preview": self.preview,
        }


class ArchiveOrphanAccount:
    """`dry_run=True` 只回预览；`apply` 才写，写前重跑守卫。"""

    def __init__(
        self, store: ArchiveStorePort, *, clock=now_cn
    ) -> None:
        self._store = store
        self._clock = clock

    async def execute(
        self,
        account_id: UUID,
        *,
        dry_run: bool,
        audit: Any = None,
        actor_id: str = "unknown",
        actor_name: str = "",
    ) -> ArchiveOutcome:
        facts = await self._store.account_facts(account_id)
        if facts is None:
            raise NotFound(f"capital_account #{account_id} 不存在")

        plan = plan_orphan_archive(facts)
        if dry_run or not plan.allowed:
            return ArchiveOutcome(
                applied=False,
                dry_run=dry_run,
                allowed=plan.allowed,
                refusal=plan.refusal,
                preview=plan.preview,
            )

        at = self._clock()
        changed = await self._store.archive_account(account_id, at)
        if audit is not None:
            await audit(
                AuditRecord(
                    actor_type="admin",
                    actor_id=actor_id,
                    action=AUDIT_ACTION,
                    subject_type=AUDIT_SUBJECT_TYPE,
                    subject_id=str(account_id),
                    result="success" if changed else "rejected",
                    detail={
                        "account_id": account_id,
                        "principal_id": facts.principal_id,
                        "cash": plan.preview["cash"],
                        "frozen_cash": plan.preview["frozen_cash"],
                        "open_positions": len(facts.open_positions),
                        "archived_at": at.isoformat(),
                        "rows_changed": changed,
                        "by": actor_name,
                    },
                )
            )
        return ArchiveOutcome(
            applied=bool(changed),
            dry_run=False,
            allowed=True,
            refusal=None,
            preview=plan.preview,
        )


def audit_with(session: Any):
    """绑定到请求会话的审计写入器（随路由事务一起提交）。"""

    async def _write(entry: AuditRecord) -> None:
        await _audit_record(session, entry)

    return _write


__all__ = ["AUDIT_ACTION", "ArchiveOrphanAccount", "ArchiveOutcome", "audit_with"]
