"""One shared market read per due slot, projected onto each opt-in subscription."""

import asyncio
import logging
from datetime import datetime

from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.market_feed import MARKET_FEED, feed_settings, slot_due
from app.shared.events.domain.models import NewEvent
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.result import jsonable
from app.shared.kernel.time import to_cn

logger = logging.getLogger(__name__)


async def publish_market_slot(market, store: EventStorePort, now: datetime) -> int:
    slot = to_cn(now).replace(second=0, microsecond=0)
    if not slot_due(slot, 1):
        return 0
    calendar = await market.calendar.get_calendar()
    if not calendar.is_trading_day(slot.date(), today=slot.date()):
        return 0
    due = {}
    for policy in await store.list_policies():
        if MARKET_FEED in policy.subscribe_on:
            cfg = feed_settings(policy.budget)
            if slot_due(slot, cfg["minutes"]):
                selected = [k for k in cfg["modules"] if k != "news"]
                if selected:
                    due[policy.agent_id] = selected
    if not due:
        return 0

    wanted = {k for keys in due.values() for k in keys}
    tasks = {}
    if "indexes" in wanted and hasattr(market.index_quote_source, "index_quotes"):
        tasks["indexes"] = market.index_quote_source.index_quotes()
    if "breadth" in wanted:
        tasks["breadth"] = market.get_market_breadth.execute(now=now)
    elif "pools" in wanted:
        # A pools-only subscription does not need a scan of all listed stocks.
        tasks["limit_up_count"] = market.get_zt_pool.execute(slot.date(), now=now)
        tasks["broken_board_count"] = market.get_zb_pool.execute(slot.date(), now=now)
        tasks["limit_down_count"] = market.get_dt_pool.execute(slot.date(), now=now)
    if "overseas" in wanted:
        tasks["overseas"] = market.get_overseas.execute(now=now)
    data = {}
    for key, result in zip(
        tasks, await asyncio.gather(*tasks.values(), return_exceptions=True), strict=True
    ):
        if isinstance(result, BaseException):
            logger.warning("market feed %s unavailable: %s", key, type(result).__name__)
            continue
        if key == "indexes":
            data[key] = {"items": result, "source": "腾讯指数报价"}
            if len(result) < 6:
                data[key]["gap"] = f"指数报价覆盖 {len(result)}/6"
        elif key in {"limit_up_count", "broken_board_count", "limit_down_count"}:
            pools = data.setdefault("pools", {"source": "东财三池", "notes": [], "as_of": result.as_of})
            pools[key] = (result.fact or {}).get("count") if result.ok else None
            if result.gap:
                pools["notes"].append(result.gap)
        elif key == "overseas":
            data[key] = {"items": (result.fact or {}).get("items", []), "source": "最近外盘日线"}
        else:
            fact = result.fact or {}
            for module, fields in (
                ("breadth", ("advancing_count", "declining_count", "flat_count", "coverage")),
                ("pools", ("limit_up_count", "limit_down_count", "broken_board_count")),
            ):
                if module not in wanted:
                    continue
                data[module] = {
                    **{field: fact.get(field) for field in fields},
                    "as_of": result.as_of,
                    "gap": result.gap,
                    "notes": result.extra.get("notes", []),
                    "source": "东财三池" if module == "pools" else "全市场逐股快照",
                }
    count = 0
    publisher = PublishEvent(store)
    for agent_id, keys in sorted(due.items()):
        modules = {key: data.get(key, {"gap": "数据源未返回"}) for key in keys}
        receipt = await publisher.execute(
            NewEvent(
                type=MARKET_FEED,
                subject_type="agent",
                subject_id=str(agent_id),
                origin="rule",
                payload={"target_agent_id": agent_id, "modules": jsonable(modules)},
                as_of=slot,
                dedupe_key=f"market-minute:{agent_id}:{int(slot.timestamp())}",
            ),
            now=now,
            commit=False,
        )
        count += int(receipt.created)
    return count
