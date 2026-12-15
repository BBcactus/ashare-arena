"""孤儿附件清理用例（安全整改：上传后未挂消息的落盘文件）。

与其它清理任务同一套机制：注册成 `scheduler.add_daily_job`，用 `session_scope`
+ 审计留痕，不另起线程。判定规则在 `domain/attachment_cleanup.py`：

- 文件 mtime 超过 `retention_hours`；
- `storage_key` 不在 `chat_room_attachment` / `dm_attachment` 的引用集合里。

`dry_run` 默认开：只统计过期孤儿数并写审计，不动文件。首次部署把计数交给 owner
看过再关（`ATTACHMENT_ORPHAN_CLEANUP_DRY_RUN=false`）。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from app.agent.application.attachments import AttachmentStore
from app.agent.domain.attachment_cleanup import (
    AttachmentCleanupPort,
    OrphanCleanupReport,
)
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import now_cn

logger = logging.getLogger(__name__)

#: 默认保留小时数：两步式上传的正常发送窗口是分钟级，24h 给断线/跨天留足余量。
DEFAULT_RETENTION_HOURS = 24
#: 单批条数：每批取锁/复查/删除/提交。一次锁上万个 key 会 out of shared memory，
#: 积压超过阈值后每日清理会永久失败（评审 P2-3）。
DEFAULT_BATCH_SIZE = 200
#: 审计动作码（append-only）。
CLEANUP_ACTION = "system.attachment_orphan.cleanup"


class PurgeOrphanAttachments:
    """删除超期且没有任何消息引用的附件文件（分批锁/复查/删除，批间提交）。"""

    def __init__(
        self,
        store: AttachmentStore,
        repo: AttachmentCleanupPort,
        *,
        retention_hours: int = DEFAULT_RETENTION_HOURS,
        dry_run: bool = True,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ) -> None:
        if retention_hours < 1:
            raise ValueError("retention_hours 必须 >= 1（0 会删掉刚上传、还没发送的附件）")
        if batch_size < 1:
            raise ValueError("batch_size 必须 >= 1")
        self._store = store
        self._repo = repo
        self._retention_hours = retention_hours
        self._dry_run = dry_run
        self._batch_size = batch_size

    async def execute(self, *, now: datetime | None = None) -> ToolResult:
        moment = now or now_cn()
        cutoff = moment - timedelta(hours=self._retention_hours)
        referenced = await self._repo.referenced_storage_keys()
        files = self._store.iter_files()
        expired = [item for item in files if item.modified_at < cutoff]
        orphans = [item for item in expired if item.storage_key not in referenced]

        report = OrphanCleanupReport(
            retention_hours=self._retention_hours,
            cutoff=cutoff,
            dry_run=self._dry_run,
            batch_size=self._batch_size,
            scanned=len(files),
            expired=len(expired),
            would_delete=len(orphans),
        )
        if not self._dry_run:
            # 与发消息侧（`lock_upload_keys`）用同一组 key 锁互斥：每批先按排序拿锁，
            # 再在本事务内复查引用（READ COMMITTED 能看到拿锁前刚提交的引用行），
            # 删完提交释放锁。分批是为了不把上万个 key 一次锁进共享内存（P2-3）。
            deleted = 0
            skipped = 0
            batches = 0
            for start in range(0, len(orphans), self._batch_size):
                batch = orphans[start : start + self._batch_size]
                await self._repo.lock_storage_keys(
                    sorted({item.storage_key for item in batch})
                )
                referenced = await self._repo.referenced_storage_keys()
                for item in batch:
                    if item.storage_key in referenced:
                        skipped += 1
                        continue
                    if self._store.remove(item.storage_key):
                        deleted += 1
                await self._repo.commit()  # 释放本批 advisory lock
                batches += 1
            report = OrphanCleanupReport(
                retention_hours=report.retention_hours,
                cutoff=report.cutoff,
                dry_run=report.dry_run,
                batch_size=report.batch_size,
                scanned=report.scanned,
                expired=report.expired,
                would_delete=report.would_delete,
                skipped_referenced=skipped,
                batches=batches,
                deleted=deleted,
            )

        fact = report.as_fact()
        logger.info(
            "孤儿附件清理完成（dry_run=%s，保留 %d 小时，cutoff=%s）：%s",
            self._dry_run,
            self._retention_hours,
            cutoff.isoformat(),
            fact,
        )
        await self._repo.record_audit(action=CLEANUP_ACTION, detail=fact)
        await self._repo.commit()
        return ok(
            fact,
            evidence=(
                "attachment_dir 下 STORAGE_KEY 形状的文件：mtime < "
                f"'{cutoff.isoformat()}' 且在 chat_room_attachment / dm_attachment 的 "
                "storage_key 集合里都找不到 → 删文件（dry_run 只统计）"
            ),
            as_of=moment,
        )