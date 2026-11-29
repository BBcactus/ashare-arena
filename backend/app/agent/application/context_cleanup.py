"""Agent 上下文保留期清理（item 243 S5，设计稿 §5.4 / `docs/prompt-management.md` §5.3）。

两件事，都**只清大字段、不删行**：

1. `run_prompt`：`ingested_at < cutoff` 的行正文置空、`truncated=true`、
   `sections` 只留 key/title/source、`session.purged_at` 记清理时间。元数据
   （agent/轮次/变体/verdict/token/字数/sha）全留，统计与「这轮为什么这么干」的
   排查仍可用。
2. `agent_conversation_events`：`created_at < cutoff` 且
   `payload.content` 超过 `tool_result_max_bytes` 的 `tool_result`，按 UTF-8 字节
   截断（不切半个汉字），`payload.truncated=true` + `purged_at` + `purged_chars`
   记录处理结果；事件行与其它字段原样保留。`chat_message` 不动。

**分批 + 幂等**：扫描谓词本身排除「已清干净」的行，游标按 id 前移，每批提交；
重跑命中 0 行。`dry_run` 默认开：只统计命中行数并写审计，不改任何数据——首次部署
把计数交给 owner 看过再关（`AGENT_CONTEXT_CLEANUP_DRY_RUN=false`）。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from uuid import UUID

from app.agent.domain.context_cleanup import (
    DEFAULT_TOOL_RESULT_KEEP_BYTES,
    CleanupReport,
    ContextCleanupPort,
    TableCleanup,
)
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import now_cn

logger = logging.getLogger(__name__)

#: 默认保留天数（owner 定的 30 天，可被 `AGENT_CONTEXT_RETENTION_DAYS` 覆盖）。
DEFAULT_RETENTION_DAYS = 30
#: 默认单批行数。
DEFAULT_BATCH_SIZE = 500
#: 单批硬上限：再大就退化成一个大事务，失去分批的意义。
MAX_BATCH_SIZE = 10_000
#: 审计动作码（`app/shared/audit/actions.py` 有中文名）。
CLEANUP_ACTION = "system.agent_context.cleanup"


class PurgeAgentContext:
    """按保留期清理 run_prompt 正文与 tool_result 大字段。"""

    def __init__(
        self,
        repo: ContextCleanupPort,
        *,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        batch_size: int = DEFAULT_BATCH_SIZE,
        dry_run: bool = True,
        tool_result_max_bytes: int = DEFAULT_TOOL_RESULT_KEEP_BYTES,
        agent_ids: list[UUID] | None = None,
    ) -> None:
        if retention_days < 1:
            raise ValueError("retention_days 必须 >= 1，否则会把当天的上下文也清掉")
        if not 1 <= batch_size <= MAX_BATCH_SIZE:
            raise ValueError(f"batch_size 必须在 1..{MAX_BATCH_SIZE} 之间")
        if tool_result_max_bytes < 1:
            raise ValueError("tool_result_max_bytes 必须 >= 1")
        self._repo = repo
        self._retention_days = retention_days
        self._batch_size = batch_size
        self._dry_run = dry_run
        self._tool_result_max_bytes = tool_result_max_bytes
        self._agent_ids = agent_ids

    async def execute(self, *, now: datetime | None = None) -> ToolResult:
        moment = now or now_cn()
        cutoff = moment - timedelta(days=self._retention_days)
        report = CleanupReport(
            retention_days=self._retention_days,
            cutoff=cutoff,
            dry_run=self._dry_run,
            batch_size=self._batch_size,
            tool_result_max_bytes=self._tool_result_max_bytes,
        )
        report.run_prompt = await self._clean_run_prompts(cutoff, moment)
        report.conversation_events = await self._clean_tool_results(cutoff, moment)

        fact = report.as_fact()
        logger.info(
            "agent 上下文清理完成（dry_run=%s，保留 %d 天，cutoff=%s）：%s",
            self._dry_run,
            self._retention_days,
            cutoff.isoformat(),
            report.summary(),
        )
        await self._repo.record_audit(action=CLEANUP_ACTION, detail=fact)
        await self._repo.commit()
        return ok(
            fact,
            evidence=(
                f"run_prompt: UPDATE ... SET content='', truncated=true WHERE "
                f"ingested_at < '{cutoff.isoformat()}' AND content <> ''；"
                "agent_conversation_events: UPDATE payload.content 截到 "
                f"{self._tool_result_max_bytes} 字节 WHERE created_at < "
                f"'{cutoff.isoformat()}' AND kind='tool_result'；不删任何行"
            ),
            as_of=moment,
        )

    async def _clean_run_prompts(
        self, cutoff: datetime, moment: datetime
    ) -> TableCleanup:
        stat = TableCleanup("run_prompt")
        after_id = 0
        while True:
            ids = await self._repo.scan_run_prompt_ids(
                cutoff,
                after_id=after_id,
                limit=self._batch_size,
                agent_ids=self._agent_ids,
            )
            if not ids:
                break
            stat.batches += 1
            stat.scanned += len(ids)
            stat.hit += len(ids)
            if self._dry_run:
                stat.skipped_batches += 1
            else:
                processed = await self._repo.purge_run_prompts(
                    ids, cutoff=cutoff, purged_at=moment
                )
                stat.processed += processed
                if processed < len(ids):
                    stat.skipped_batches += 1
                await self._repo.commit()
            after_id = ids[-1]
        return stat

    async def _clean_tool_results(
        self, cutoff: datetime, moment: datetime
    ) -> TableCleanup:
        stat = TableCleanup("agent_conversation_events")
        after_id = 0
        while True:
            ids = await self._repo.scan_tool_result_ids(
                cutoff,
                max_bytes=self._tool_result_max_bytes,
                after_id=after_id,
                limit=self._batch_size,
                agent_ids=self._agent_ids,
            )
            if not ids:
                break
            stat.batches += 1
            stat.scanned += len(ids)
            stat.hit += len(ids)
            if self._dry_run:
                stat.skipped_batches += 1
            else:
                processed = await self._repo.truncate_tool_results(
                    ids,
                    cutoff=cutoff,
                    max_bytes=self._tool_result_max_bytes,
                    purged_at=moment,
                )
                stat.processed += processed
                if processed < len(ids):
                    stat.skipped_batches += 1
                await self._repo.commit()
            after_id = ids[-1]
        return stat
