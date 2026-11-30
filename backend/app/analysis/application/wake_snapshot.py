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
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from app.analysis.domain.wake_snapshot import (
    IndexQuote,
    WakeSnapshot,
    WakeSnapshotPort,
    expected_trade_date,
)
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import now_cn

logger = logging.getLogger(__name__)

#: 实时指数来源的形状：容器注入 `ListIndexes.execute`（`execute(group, *, now=...)`）。
#: 唤起快照只消费它的 `fact["groups"]` 里 `group="cn"` 那一组（= 唤醒 prompt 的 6 个指数）。
LiveIndexes = Callable[..., Awaitable[ToolResult]]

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
    "market.watch_hit / sector_flow_daily）；指数在交易时段叠加实时报价"
    "（批量 + 10s 缓存，失败回落收盘并标注），其余四组不打上游"
)

__all__ = [
    "SNAPSHOT_GROUP_KEYS",
    "GetWakeQuoteSnapshot",
    "LiveIndexes",
    "expected_trade_date",
    "is_empty_payload",
    "payload_or_none",
]


class GetWakeQuoteSnapshot:
    """装配一次唤醒的行情快照（库读为主，交易时段指数叠实时，逐组降级）。"""

    def __init__(
        self,
        snapshots: WakeSnapshotPort,
        *,
        live_indexes: LiveIndexes | None = None,
        clock: Callable[[], datetime] = now_cn,
    ) -> None:
        self._snapshots = snapshots
        self._live_indexes = live_indexes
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
        if snapshot.indexes:
            snapshot = await self._overlay_indexes(snapshot, moment)
        return ok(snapshot.to_payload(), evidence=EVIDENCE, as_of=moment)

    async def _overlay_indexes(
        self, snapshot: WakeSnapshot, moment: datetime
    ) -> WakeSnapshot:
        """交易时段把实时报价叠到指数段；拿不到就回落并写明「实时不可用」。

        指数日线在交易时段永远落后一个交易日（当天那根 15:05 后才落库），只读库就会
        把上周五的收盘渲染成「本轮行情流」——owner 2026-11-30 13:34 看到的正是这个。
        复用 `ListIndexes`（批量请求 + 10s 缓存 + 两档会话判定），不在这里另写一套。
        """
        if self._live_indexes is None:
            return snapshot
        try:
            result = await self._live_indexes("cn", now=moment)
        except Exception as exc:  # noqa: BLE001 - 实时源不可用要回落收盘，不能拖垮唤醒
            logger.warning("唤醒快照实时指数取数失败，回落收盘：%s", exc)
            reason = f"实时源不可用（{type(exc).__name__}）"
            return _mark_fallbacks(
                snapshot, {item.key: reason for item in snapshot.indexes if item.stale}
            )
        # 只认 fact：`ListIndexes` 可能带 gap（比如外盘缺数据），那不该把境内实时一起丢掉。
        if not isinstance(result.fact, dict):
            return _mark_fallbacks(
                snapshot,
                {item.key: "实时源不可用" for item in snapshot.indexes if item.stale},
            )

        live_by_key = _live_items(result.fact)
        quotes: list[IndexQuote] = []
        reasons: dict[str, str] = {}
        for quote in snapshot.indexes:
            live = live_by_key.get(quote.key)
            applied = _live_quote(quote, live) if live is not None else None
            if applied is not None:
                quotes.append(applied)
                continue
            reason = str((live or {}).get("live_missing") or "")
            if reason:
                reasons[quote.key] = reason
            quotes.append(quote)
        return _mark_fallbacks(replace(snapshot, indexes=tuple(quotes)), reasons)


def _live_items(fact: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """从 `ListIndexes.fact` 里取出国内指数行，按 key 索引（外盘/港股不参与唤醒段）。"""
    items: dict[str, dict[str, Any]] = {}
    for section in fact.get("groups") or []:
        if not isinstance(section, dict) or section.get("group") != "cn":
            continue
        for item in section.get("items") or []:
            if isinstance(item, dict) and item.get("key"):
                items[str(item["key"])] = item
    return items


def _live_quote(quote: IndexQuote, live: dict[str, Any]) -> IndexQuote | None:
    """库行 ← 实时行；不是 `source="live"`（没真叠上）就返回 `None`。"""
    if live.get("source") != "live":
        return None
    price = _decimal(live.get("price"))
    if price is None:
        return None
    return replace(
        quote,
        name=str(live.get("name") or quote.name),
        price=price,
        change_pct=_decimal(live.get("change_pct")),
        as_of=_date(live.get("trade_date")) or quote.as_of,
        stale=False,
        source="live",
        observed_at=_moment(live.get("as_of")),
        fallback_reason="",
    )


def _mark_fallbacks(snapshot: WakeSnapshot, reasons: dict[str, str]) -> WakeSnapshot:
    """给回落日线的指数标上原因，并把「实时不可用，已回落 X 收盘」写进缺口。"""
    if not reasons:
        return snapshot
    quotes = tuple(
        replace(item, fallback_reason=reasons[item.key]) if item.key in reasons else item
        for item in snapshot.indexes
    )
    detail = "、".join(sorted(set(reasons.values())))
    days = sorted({item.as_of for item in quotes if item.fallback_reason and item.as_of})
    gap = (
        f"indexes:{detail}，已回落 {days[-1].strftime('%m-%d')} 收盘"
        if days
        else f"indexes:{detail}"
    )
    return replace(snapshot, indexes=quotes, gaps=snapshot.gaps + (gap,))


def _decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def _moment(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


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
