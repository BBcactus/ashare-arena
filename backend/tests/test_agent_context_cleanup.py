"""上下文保留期清理的用例级测试（item 243 S5）。

不连库：验证用例层的行为契约——dry-run 不调写方法、游标分批、重跑幂等、
UTF-8 截断不切半个汉字。SQL 语义（正文真的空了、sections 真的没了区间）在
`test_agent_context_cleanup_db.py` 用真库验。
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.agent.application.context_cleanup import PurgeAgentContext
from app.agent.domain.context_cleanup import (
    DEFAULT_TOOL_RESULT_KEEP_BYTES,
    PURGED_AT_KEY,
    CleanupReport,
    TableCleanup,
    truncate_utf8,
)

NOW = datetime(2026, 11, 26, 4, 10, tzinfo=UTC)
CUTOFF = NOW - timedelta(days=30)


class FakeCleanupRepository:
    """内存版 `ContextCleanupPort`：只记调用与状态，不模拟 SQL 细节。"""

    def __init__(self, prompt_ids: list[int], event_ids: list[int]) -> None:
        self.prompt_ids = sorted(prompt_ids)
        self.event_ids = sorted(event_ids)
        self.prompt_scans: list[tuple[int, int]] = []
        self.event_scans: list[tuple[int, int]] = []
        self.purged: list[list[int]] = []
        self.truncated: list[list[int]] = []
        self.audits: list[dict] = []
        self.commits = 0

    async def scan_run_prompt_ids(
        self, cutoff, *, after_id, limit, agent_ids
    ) -> list[int]:
        assert cutoff == CUTOFF
        self.prompt_scans.append((after_id, limit))
        return [i for i in self.prompt_ids if i > after_id][:limit]

    async def purge_run_prompts(self, ids, *, cutoff, purged_at) -> int:
        assert cutoff == CUTOFF and purged_at == NOW
        self.purged.append(list(ids))
        self.prompt_ids = [i for i in self.prompt_ids if i not in ids]
        return len(ids)

    async def scan_tool_result_ids(
        self, cutoff, *, max_bytes, after_id, limit, agent_ids
    ) -> list[int]:
        assert cutoff == CUTOFF and max_bytes == DEFAULT_TOOL_RESULT_KEEP_BYTES
        self.event_scans.append((after_id, limit))
        return [i for i in self.event_ids if i > after_id][:limit]

    async def truncate_tool_results(
        self, ids, *, cutoff, max_bytes, purged_at
    ) -> int:
        assert cutoff == CUTOFF and purged_at == NOW
        self.truncated.append(list(ids))
        self.event_ids = [i for i in self.event_ids if i not in ids]
        return len(ids)

    async def record_audit(self, *, action, detail) -> None:
        self.audits.append({"action": action, "detail": detail})

    async def commit(self) -> None:
        self.commits += 1


def _service(repo: FakeCleanupRepository, **kwargs) -> PurgeAgentContext:
    defaults = {
        "retention_days": 30,
        "batch_size": 2,
        "dry_run": False,
        "tool_result_max_bytes": DEFAULT_TOOL_RESULT_KEEP_BYTES,
    }
    defaults.update(kwargs)
    return PurgeAgentContext(repo, **defaults)


async def test_dry_run_counts_but_never_writes() -> None:
    repo = FakeCleanupRepository([1, 2, 3], [11, 12])
    result = await _service(repo, dry_run=True).execute(now=NOW)

    assert repo.purged == [] and repo.truncated == []
    fact = result.fact
    assert fact["dry_run"] is True
    assert fact["tables"]["run_prompt"] == {
        "scanned": 3,
        "hit": 3,
        "processed": 0,
        "batches": 2,
        "skipped_batches": 2,
    }
    assert fact["tables"]["agent_conversation_events"]["hit"] == 2
    assert fact["tables"]["agent_conversation_events"]["processed"] == 0
    # dry-run 也要写审计（只写计数），并且要提交审计
    assert len(repo.audits) == 1
    assert repo.audits[0]["action"] == "system.agent_context.cleanup"
    assert repo.audits[0]["detail"]["dry_run"] is True
    assert repo.commits == 1


async def test_real_run_clears_all_hits_in_batches() -> None:
    repo = FakeCleanupRepository([1, 2, 3, 4, 5], [11, 12, 13])
    result = await _service(repo, batch_size=2).execute(now=NOW)

    # 每批最多 2 行，游标前移；最后一次空扫用来结束循环
    assert repo.prompt_scans == [(0, 2), (2, 2), (4, 2), (5, 2)]
    assert repo.event_scans == [(0, 2), (12, 2), (13, 2)]
    assert repo.purged == [[1, 2], [3, 4], [5]]
    assert repo.truncated == [[11, 12], [13]]
    tables = result.fact["tables"]
    assert tables["run_prompt"]["processed"] == 5
    assert tables["run_prompt"]["batches"] == 3
    assert tables["agent_conversation_events"]["processed"] == 3
    assert repo.commits == 6  # prompt 3 批 + event 2 批 + 审计 1 次


async def test_rerun_is_idempotent() -> None:
    repo = FakeCleanupRepository([1, 2], [11])
    service = _service(repo)
    await service.execute(now=NOW)

    second = await service.execute(now=NOW)
    assert second.fact["tables"]["run_prompt"]["hit"] == 0
    assert second.fact["tables"]["agent_conversation_events"]["hit"] == 0
    assert len(repo.purged) == 1 and len(repo.truncated) == 1


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"retention_days": 0}, "retention_days"),
        ({"batch_size": 0}, "batch_size"),
        ({"batch_size": 10_001}, "batch_size"),
        ({"tool_result_max_bytes": 0}, "tool_result_max_bytes"),
    ],
)
def test_rejects_invalid_config(kwargs, message) -> None:
    with pytest.raises(ValueError, match=message):
        PurgeAgentContext(FakeCleanupRepository([], []), **kwargs)


def test_truncate_utf8_keeps_character_boundaries() -> None:
    text = "中" * 4000  # 12000 字节
    kept, truncated = truncate_utf8(text, 8192)
    assert truncated is True
    assert len(kept.encode("utf-8")) <= 8192
    assert kept == "中" * (8192 // 3)
    assert not kept.endswith("�")


def test_truncate_utf8_leaves_short_text_alone() -> None:
    assert truncate_utf8("abcdef", 8192) == ("abcdef", False)


def test_report_cutoff_and_summary_are_explicit() -> None:
    report = CleanupReport(
        retention_days=30,
        cutoff=CUTOFF,
        dry_run=True,
        batch_size=2,
        tool_result_max_bytes=8192,
    )
    report.run_prompt = TableCleanup("run_prompt", scanned=3, hit=3, processed=0, batches=2)
    fact = report.as_fact()
    assert fact["cutoff"] == CUTOFF.isoformat()
    assert fact["tables"]["run_prompt"]["processed"] == 0
    assert "run_prompt: 扫描 3 命中 3 处理 0" in report.summary()
    assert PURGED_AT_KEY == "purged_at"
