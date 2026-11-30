"""Freeze the exact delivery envelope in the wake claim transaction."""

from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.application.chat import ListPendingDirectives
from app.agent.infrastructure.sql_repository import SqlAgentRepository
from app.analysis.application.wake_snapshot import (
    GetWakeQuoteSnapshot,
    LiveIndexes,
    payload_or_none,
)
from app.analysis.infrastructure.wake_snapshot_repository import SqlWakeSnapshotRepository
from app.shared.events.infrastructure.models import RunRecord
from app.shared.kernel.result import jsonable


def merged_payload(payload: dict, pending: list[dict]) -> dict:
    if len(pending) < 2:
        return payload
    directives = [
        {
            "message_id": message.get("id"),
            "batch_id": message.get("batch_id"),
            "sent_at": message.get("created_at"),
            "content": str(message.get("content") or ""),
        }
        for message in pending
    ]
    latest = directives[-1]
    merged = dict(payload)
    merged["content"] = "\n\n".join(
        f"[{d['sent_at'] or '时间未知'}] {d['content']}" for d in directives
    )
    merged["batch_id"] = latest["batch_id"] or payload.get("batch_id")
    merged["merged_batch_ids"] = [d["batch_id"] for d in directives if d["batch_id"]]
    merged["merged_message_ids"] = [d["message_id"] for d in directives]
    merged["directives"] = directives
    return merged


async def freeze_prompt_claim(
    session: AsyncSession,
    item: dict[str, Any],
    *,
    live_indexes: LiveIndexes | None = None,
) -> None:
    """把这一轮要下发的 prompt 信封冻进 `RunRecord`（含行情快照）。

    `live_indexes` 是 `ListIndexes.execute`：交易时段指数段要用实时报价，否则 prompt
    会把上一交易日收盘渲染成「本轮行情流」（owner 2026-11-30 报的 bug）。由 api 层
    从 `app.state.marketdata` 注入；没有容器（单测/裁剪部署）时退化为纯库读。
    """
    payload = item["event_payload"]
    if item["event_type"] == "human.directive" and not payload.get("room_id"):
        pending = await ListPendingDirectives(SqlAgentRepository(session)).execute(
            agent_id=item["agent_id"],
            after_id=payload.get("message_id"),
            limit=50,
        )
        item["event_payload"] = merged_payload(payload, pending)
        item["batch_id"] = item["event_payload"].get("batch_id") or item["batch_id"]
    quote = await GetWakeQuoteSnapshot(
        SqlWakeSnapshotRepository(session), live_indexes=live_indexes
    ).execute(agent_id=item["agent_id"])
    snapshot = payload_or_none(quote)
    if snapshot:
        item["quote_snapshot"] = snapshot
    item["prompt_protocol"] = 1
    await session.execute(
        update(RunRecord).where(RunRecord.id == item["run_id"]).values(prompt_claim=jsonable(item))
    )
