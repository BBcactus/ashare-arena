"""watch 条件评估：纯领域规则，零框架依赖。

一条 `watch_item` 目前只表达「关注这只票」（code / source / note），
**没有** `conditions[] / on_trigger / expires_at` 字段（`docs/tool-descriptions.md` §3.1）。
所以评估器不发明阈值，只判定客观的涨跌停事实：

- `price >= limit_up`   → `limit_up`
- `price <= limit_down` → `limit_down`

「涨 5% 提醒」这类阈值属于 agent 的判断，且当前表结构没有字段可存；
要支持需新增 `conditions jsonb / on_trigger / expires_at`（见 `docs/roadmap.md` §三 #1）。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from app.agent.domain.models import WatchItem


class WatchTrigger(StrEnum):
    """命中方向：涨停 / 跌停。"""

    LIMIT_UP = "limit_up"
    LIMIT_DOWN = "limit_down"


@dataclass(frozen=True, slots=True)
class WatchQuote:
    """评估所需的行情切片（由 infrastructure 从 marketdata 行情端口转换）。"""

    code: str
    name: str
    price: Decimal
    change_pct: Decimal
    limit_up: Decimal | None
    limit_down: Decimal | None
    as_of: datetime


@dataclass(frozen=True, slots=True)
class WatchHit:
    """一次命中：把 watch 记录与当时的行情事实绑在一起（可审计）。"""

    watch_item_id: int
    agent_id: int
    code: str
    name: str
    trigger: WatchTrigger
    price: Decimal
    change_pct: Decimal
    as_of: datetime


def evaluate_watch(item: WatchItem, quote: WatchQuote | None) -> WatchHit | None:
    """评估一条 watch：命中返回事实，未命中返回 None。

    `price <= 0` 视为无有效行情（缺数据不当 0），不参与判定。
    """
    if quote is None or quote.code != item.code or quote.price <= 0:
        return None
    trigger: WatchTrigger | None = None
    if quote.limit_up is not None and quote.price >= quote.limit_up:
        trigger = WatchTrigger.LIMIT_UP
    elif quote.limit_down is not None and quote.price <= quote.limit_down:
        trigger = WatchTrigger.LIMIT_DOWN
    if trigger is None:
        return None
    return WatchHit(
        watch_item_id=item.id,
        agent_id=item.agent_id,
        code=item.code,
        name=quote.name or item.name,
        trigger=trigger,
        price=quote.price,
        change_pct=quote.change_pct,
        as_of=quote.as_of,
    )


def evaluate_watches(
    items: Sequence[WatchItem], quotes: Mapping[str, WatchQuote]
) -> list[WatchHit]:
    """按 watch 记录顺序评估，缺行情的标的静默跳过（由调用方记 gap）。"""
    hits: list[WatchHit] = []
    for item in items:
        hit = evaluate_watch(item, quotes.get(item.code))
        if hit is not None:
            hits.append(hit)
    return hits
