"""watch 评估用例：读观察池 → 对当前行情判定 → 命中投事件唤醒 owner。

分工（`docs/agent-cycle-and-arena.md` §三、`docs/event-catalog.md`）：
- **数字归工具，判断归 agent**：判定规则在 `domain/watch.py`（自定义阈值优先，
  空条件退回客观涨跌停），这里负责取数、投事件、写自过期；
- **事件定向**：payload 带 `target_agent_id`，只唤醒 watch 的 owner，不惊动其他 agent；
- **防自激**：同一 watch + 同一方向每天只投一次（`dedupe_key`），过期行情（as_of
  超过 `MAX_QUOTE_AGE_SECONDS`）不当事实使用，只记 gap；
- **只发一次**：`on_trigger="once"` 的 watch 首次命中后把 `expires_at` 置为本次评估
  时刻（命中即自过期），下一轮直接跳过——与 `dedupe_key` 同处一个事务，不会「发了没标」。

两类来源都评估：`source=agent` 是 agent 自己的观察池；`source=user` 是用户在自选页
建的提醒（阈值由用户给，agent 只负责把它当事实转成事件、定向唤醒自己）——
用户建了提醒却永远收不到，比多叫醒一次更糟。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.agent.domain.models import WatchOnTrigger
from app.agent.domain.ports import AgentRepositoryPort, WatchQuotePort
from app.agent.domain.watch import WatchQuote, evaluate_watches, is_expired
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.catalog import severity_of
from app.shared.events.domain.models import NewEvent
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.errors import DomainError
from app.shared.kernel.time import (
    is_continuous_trading,
    now_cn,
    to_beijing_iso,
    to_cn,
    trade_date_of,
)

#: 命中事件（`docs/event-catalog.md` market 段）
WATCH_HIT_EVENT = "market.watch_hit"
#: 单批行情上限（与 `GetQuotes` 的批量上限一致，避免一次打爆数据源）
MAX_QUOTE_BATCH = 50
#: 行情年龄上限：超过说明不是「当前」事实，不能拿它判定涨跌停
MAX_QUOTE_AGE_SECONDS = 300.0


@dataclass(slots=True)
class WatchEvaluationResult:
    """一轮评估的账：评估了多少、命中多少、哪些行情拿不到。"""

    ran: bool = False
    skipped: str = ""
    expired: int = 0
    evaluated: int = 0
    hits: int = 0
    published: int = 0
    gaps: list[str] = field(default_factory=list)
    as_of: datetime | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "ran": self.ran,
            "skipped": self.skipped or None,
            "expired": self.expired,
            "evaluated": self.evaluated,
            "hits": self.hits,
            "published": self.published,
            "gaps": list(self.gaps),
            "as_of": to_beijing_iso(self.as_of) if self.as_of else None,
        }


@dataclass(slots=True)
class EvaluateWatches:
    """一轮 watch 评估：只在连续竞价时段跑，命中发 `market.watch_hit`。"""

    repo: AgentRepositoryPort
    quotes: WatchQuotePort
    events: EventStorePort

    async def execute(
        self, *, now: datetime | None = None, force: bool = False
    ) -> WatchEvaluationResult:
        """跑一轮 watch 评估。

        `force=True` 只用于人工强制评估，**跳过连续竞价与交易日两道检查**。
        """
        as_of = now or now_cn()
        result = WatchEvaluationResult(as_of=as_of)
        if not force and (
            not is_continuous_trading(as_of)
            or not is_trading_day(trade_date_of(as_of))
        ):
            result.skipped = "非交易日或非连续竞价时段，watch 不评估"
            return result

        result.ran = True
        items = await self.repo.list_all_watch_items()
        # 已过期的 watch（含 `once` 命中后自过期的）不再评估，也不占行情批次
        active = [item for item in items if not is_expired(item, as_of)]
        result.expired = len(items) - len(active)
        result.evaluated = len(active)
        if not active:
            return result

        codes = sorted({item.code for item in active})
        quote_map = await self._quotes(codes, as_of, result.gaps)
        hits = evaluate_watches(active, quote_map, at=as_of)
        result.hits = len(hits)
        if not hits:
            return result

        by_id = {item.id: item for item in active}
        day = trade_date_of(as_of).isoformat()
        publisher = PublishEvent(self.events)
        for hit in hits:
            fired = by_id.get(hit.watch_item_id)
            receipt = await publisher.execute(
                NewEvent(
                    type=WATCH_HIT_EVENT,
                    subject_type="watch_item",
                    subject_id=str(hit.watch_item_id),
                    payload={
                        "watch_item_id": hit.watch_item_id,
                        "agent_id": hit.agent_id,
                        # 定向：只唤醒 watch 的 owner（security.md 防越权/防刷屏）
                        "target_agent_id": hit.agent_id,
                        "code": hit.code,
                        "name": hit.name,
                        "trigger": hit.trigger.value,
                        "price": str(hit.price),
                        "change_pct": str(hit.change_pct),
                        # 条件快照：事件要能自解释「凭什么算异动」，不能只留一个 trigger
                        "conditions": list(fired.conditions) if fired else [],
                        "as_of": to_beijing_iso(hit.as_of),
                        "triggered_at": to_beijing_iso(as_of),
                    },
                    dedupe_key=(
                        f"watch_hit:{hit.agent_id}:{hit.watch_item_id}:"
                        f"{hit.code}:{day}:{hit.trigger.value}"
                    ),
                    origin="rule",
                    severity=severity_of(WATCH_HIT_EVENT),
                    as_of=hit.as_of,
                ),
                commit=False,
            )
            if receipt.created:
                result.published += 1
            if fired is not None and fired.on_trigger is WatchOnTrigger.ONCE:
                # 命中即自过期；写与事件同一事务（`events.commit()`）落库
                await self.repo.mark_watch_fired(hit.watch_item_id, as_of)
        await self.events.commit()
        return result

    # -- 行情 -----------------------------------------------------------

    async def _quotes(
        self, codes: list[str], as_of: datetime, gaps: list[str]
    ) -> dict[str, WatchQuote]:
        """分批取行情；缺数据/过期都记 gap，绝不拿 0 或旧价当事实。"""
        out: dict[str, WatchQuote] = {}
        unusable: set[str] = set()
        for start in range(0, len(codes), MAX_QUOTE_BATCH):
            batch = codes[start : start + MAX_QUOTE_BATCH]
            try:
                quotes = await self.quotes.get_quotes(batch)
            except DomainError as exc:
                gaps.append(f"watch.quote:{exc.code}")
                unusable.update(batch)
                continue
            for code, quote in quotes.items():
                age = (to_cn(as_of) - to_cn(quote.as_of)).total_seconds()
                if age > MAX_QUOTE_AGE_SECONDS:
                    gaps.append(f"watch.quote:{code}:stale")
                    unusable.add(code)
                    continue
                if quote.price <= 0:
                    gaps.append(f"watch.quote:{code}:no_price")
                    unusable.add(code)
                    continue
                out[code] = quote
        gaps.extend(f"watch.quote:{code}:missing" for code in codes if code not in out and code not in unusable)
        return out
