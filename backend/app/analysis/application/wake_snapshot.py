"""唤醒行情快照用例（item 269-A）。

链路：`POST /api/v1/wakes/claim` 认出唤醒 → 本用例从**库**装配快照 → 回执带
`quote_snapshot` → listener 塞进 `WakeContext` → prompt 的 situation 段渲染成一小块。

**为什么挂在认领而不是 `/agent/me`**：`/agent/me` 被 MCP 工具每轮都调（闸门字段），
在热路径上加五次库查询会给所有工具调用加延迟；认领是「真的要醒了」那一刻，
一轮一次，正好。

**失败即降级**（需求 5）：取数抛异常时返回 `missing(gap)` 并打 warning，**绝不向上抛**——
快照是锦上添花，不能因为它把一次唤醒搞崩。调用方拿到 `fact is None` 就不下发这一段，
prompt 与关掉开关时逐字节一致。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any
from uuid import UUID

from app.analysis.domain.wake_snapshot import WakeSnapshotPort, expected_trade_date
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import now_cn

logger = logging.getLogger(__name__)

#: 快照里五组事实的键；`is_empty_payload` 与调用方共用这一份，别各写一遍
SNAPSHOT_GROUP_KEYS: tuple[str, ...] = (
    "indexes",
    "pools",
    "positions",
    "watch_hits",
    "sectors",
)

EVIDENCE = (
    "唤醒行情快照=库内采集结果（index_kline / market_intraday / oms_position / "
    "market.watch_hit / sector_flow_daily）；唤醒时不打上游"
)

__all__ = [
    "SNAPSHOT_GROUP_KEYS",
    "GetWakeQuoteSnapshot",
    "expected_trade_date",
    "is_empty_payload",
    "payload_or_none",
]


class GetWakeQuoteSnapshot:
    """装配一次唤醒的行情快照（纯库读，逐组降级）。"""

    def __init__(
        self, snapshots: WakeSnapshotPort, *, clock: Callable[[], datetime] = now_cn
    ) -> None:
        self._snapshots = snapshots
        self._clock = clock

    async def execute(self, *, agent_id: UUID, now: datetime | None = None) -> ToolResult:
        moment = now or self._clock()
        try:
            snapshot = await self._snapshots.load(agent_id=agent_id, now=moment)
        except Exception as exc:
            logger.warning(
                "唤醒快照降级（无快照段）agent=%s err=%s", agent_id, exc, exc_info=True
            )
            return missing(
                f"快照取数失败（{type(exc).__name__}），本轮不带行情快照",
                evidence=EVIDENCE,
                as_of=moment,
            )
        if snapshot.empty:
            # 五组全空不是错误：库里确实没有可展示的事实（非交易时段 / 采集没跑），
            # 如实写进 gap，让 agent 知道「不是没有异动，是这份数据没采到」。
            return missing(
                "；".join(snapshot.gaps) or "库内无当日行情快照",
                evidence=EVIDENCE,
                as_of=moment,
            )
        return ok(snapshot.to_payload(), evidence=EVIDENCE, as_of=moment)


def is_empty_payload(payload: Any) -> bool:
    """回执里的快照是不是「空壳」——五组事实一条都没有就直接不发这一段。"""
    if not isinstance(payload, dict):
        return True
    return not any(payload.get(key) for key in SNAPSHOT_GROUP_KEYS)


def payload_or_none(result: ToolResult) -> dict[str, Any] | None:
    """认领回执该不该带 `quote_snapshot`：只有「拿到事实且不是空壳」才带。

    取数失败（`missing`）与「库里五组全空」都返回 `None` → 回执里连键都没有 →
    listener 的 `item.get("quote_snapshot")` 是 `None` → prompt 不多一个字。
    """
    return result.fact if result.ok and not is_empty_payload(result.fact) else None
