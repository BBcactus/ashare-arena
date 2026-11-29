"""上下文保留期的领域规则（item 243 S5，`docs/prompt-management.md` §5.3）。

纯计算：只定义「什么算超期」「大字段保留到哪里」「清理后元数据成什么样」，
不碰数据库、不 import 框架。用例与测试共用同一份规则，避免 SQL 里再写一套口径。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID


class ContextCleanupPort(Protocol):
    """清理用例依赖的仓储端口（infrastructure 用 Postgres 实现）。

    所有方法都接受 `agent_ids`：生产传 `None`（全表），运维/测试可只清指定 agent，
    避免真库用例碰到别的 worktree 残留。`after_id` 是 keyset 游标，保证逐批向前、
    不会因为前一批被清掉而反复扫同一段。
    """

    async def scan_run_prompt_ids(
        self,
        cutoff: datetime,
        *,
        after_id: int,
        limit: int,
        agent_ids: list[UUID] | None,
    ) -> list[int]:
        """超期且正文非空的 `run_prompt.id`（按 id 升序，最多 `limit` 条）。"""
        ...

    async def purge_run_prompts(
        self, ids: list[int], *, cutoff: datetime, purged_at: datetime
    ) -> int:
        """正文置空、sections 去区间、写清理时间；返回实际更新行数。"""
        ...

    async def scan_tool_result_ids(
        self,
        cutoff: datetime,
        *,
        max_bytes: int,
        after_id: int,
        limit: int,
        agent_ids: list[UUID] | None,
    ) -> list[int]:
        """超期且 `payload.content` 超过 `max_bytes` 的 tool_result 事件 id。"""
        ...

    async def truncate_tool_results(
        self,
        ids: list[int],
        *,
        cutoff: datetime,
        max_bytes: int,
        purged_at: datetime,
    ) -> int:
        """把 `payload.content` 截到 `max_bytes`，其余 payload 字段原样；返回更新行数。"""
        ...

    async def record_audit(self, *, action: str, detail: dict[str, Any]) -> None:
        """落一条审计（不 commit，随本轮事务提交）。"""
        ...

    async def commit(self) -> None:
        ...

#: tool_result 保留的正文上限（UTF-8 字节）。设计稿 §5.4 给的是「置空或截到 8KB」，
#: 这里选**截断**：`agent_conversation_events` 是 SSE 回放的唯一来源，置空后连
#: 「调了什么、返回了什么形状、报错头是什么」都看不到；前 8KB 足够保留常见的
#: 行情/订单 JSON 与错误摘要，完整内容仍在本机 listener 的日志里。
DEFAULT_TOOL_RESULT_KEEP_BYTES = 8 * 1024

#: run_prompt 清理时间写在 `session` JSONB 的保留键。**不新加列**：共享开发库尚未
#: 应用迁移，给 ORM 加列会让本地所有读 `run_prompt` 的查询报 undefined column；
#: 读侧（`prompt_audit._prompt_brief`）把它提成顶层 `purged_at`，不再混进 session 快照。
PURGED_AT_KEY = "purged_at"


@dataclass(slots=True)
class TableCleanup:
    """单表的清理计数。`scanned`/`hit` 相等是口径决定：扫描谓词已经排除
    「无需清理」的行（正文已空 / 已截断），否则重跑会永远全表扫一遍。"""

    table: str
    scanned: int = 0
    hit: int = 0
    processed: int = 0
    batches: int = 0
    skipped_batches: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "scanned": self.scanned,
            "hit": self.hit,
            "processed": self.processed,
            "batches": self.batches,
            "skipped_batches": self.skipped_batches,
        }


@dataclass(slots=True)
class CleanupReport:
    retention_days: int
    cutoff: datetime
    dry_run: bool
    batch_size: int
    tool_result_max_bytes: int
    run_prompt: TableCleanup = field(
        default_factory=lambda: TableCleanup("run_prompt")
    )
    conversation_events: TableCleanup = field(
        default_factory=lambda: TableCleanup("agent_conversation_events")
    )

    def as_fact(self) -> dict[str, Any]:
        return {
            "retention_days": self.retention_days,
            "cutoff": self.cutoff.isoformat(),
            "dry_run": self.dry_run,
            "batch_size": self.batch_size,
            "tool_result_max_bytes": self.tool_result_max_bytes,
            "tables": {
                self.run_prompt.table: self.run_prompt.as_dict(),
                self.conversation_events.table: self.conversation_events.as_dict(),
            },
        }

    def summary(self) -> str:
        def line(item: TableCleanup) -> str:
            return (
                f"{item.table}: 扫描 {item.scanned} 命中 {item.hit} "
                f"处理 {item.processed}（{item.batches} 批，跳过 {item.skipped_batches} 批）"
            )

        return f"{line(self.run_prompt)}；{line(self.conversation_events)}"


def truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    """按 UTF-8 字节截断，保证不切出半个汉字。返回 `(保留的前缀, 是否截断)`。

    `max_bytes <= 0` 视为「全丢」而不是「全留」：配置写错时宁可少留，不能因为
    `0` 被当成无上限把整段正文留在库里。用例构造时已拒绝 <=0，这里是第二道闸。
    """
    if max_bytes <= 0:
        return "", bool(text)
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text, False
    return raw[:max_bytes].decode("utf-8", "ignore"), True
