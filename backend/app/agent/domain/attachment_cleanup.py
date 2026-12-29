"""孤儿附件清理的领域规则（两步式上传的失败残留）。

上传先落盘、发消息时才把 `storage_key` 关联进 `chat_room_attachment` /
`dm_attachment`；中间失败（用户改主意、消息校验失败、进程重启）会留下没人引用的
文件。判定是两条与语言无关的规则：

1. **超期**：文件 mtime 早于 `now - retention_hours`（mtime 是落盘时刻的代理值）；
2. **孤儿**：`storage_key` 不在两张附件表的引用集合里。

纯数据 + port，不碰文件系统 / 数据库（用例与 adapter 各自实现）。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol


class AttachmentCleanupPort(Protocol):
    """清理用例依赖的仓储端口（infrastructure 用 Postgres 实现）。"""

    async def referenced_storage_keys(self) -> set[str]:
        """两张附件表里出现过的 `storage_key`（房间 + 单聊）。"""
        ...

    async def lock_storage_keys(self, keys: list[str]) -> None:
        """锁住这些 key 到本事务 commit（与发消息侧同一组 advisory lock，见 infra）。"""
        ...

    async def record_audit(self, *, action: str, detail: dict[str, Any]) -> None:
        """append-only 审计（与其它清理任务同一口径）。"""
        ...

    async def commit(self) -> None:
        ...


@dataclass(frozen=True, slots=True)
class StoredAttachmentFile:
    """附件目录里的一个落盘文件（key 是相对根目录的 `scope/hex.ext`）。"""

    storage_key: str
    modified_at: datetime


@dataclass(frozen=True, slots=True)
class OrphanCleanupReport:
    """一次清理的可审计事实：扫了多少、过期多少、删了多少。"""

    retention_hours: int
    cutoff: datetime
    dry_run: bool
    batch_size: int = 200
    scanned: int = 0
    expired: int = 0
    would_delete: int = 0
    skipped_referenced: int = 0
    batches: int = 0
    deleted: int = 0

    def as_fact(self) -> dict[str, Any]:
        return {
            "retention_hours": self.retention_hours,
            "cutoff": self.cutoff.isoformat(),
            "dry_run": self.dry_run,
            "batch_size": self.batch_size,
            "scanned": self.scanned,
            "expired": self.expired,
            "would_delete": self.would_delete,
            "skipped_referenced": self.skipped_referenced,
            "batches": self.batches,
            "deleted": self.deleted,
        }