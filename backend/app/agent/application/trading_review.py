"""平台收盘后交易复盘唤醒（片 A · 自主进化 Phase 1）。

**为什么要有**：`schedule.reflect` 只是 agent 自己声明的时点，payload 里没有成绩，
agent 复盘只能写「我觉得还行」。平台在日终权益快照（15:40）之后补一拍：把当日收益、
回撤、逐笔成交盈亏、持仓、比赛名次与沪深 300 基准组装成一条 `schedule.trading_review`，
投给**当日有成交**的 active agent——没有成交就不必复盘，省注意力预算，也不逼 agent
对着空账本编结论。

与 agent 自排节律的关系：`wake_schedule(event_type="schedule.trading_review")` 仍然
可用（同类议程到点由 `AgendaDispatcher` 投递），但自排事件只有议程 payload，没有成绩
包；prompt 会提示 agent 用读工具自查，不会拿空字段冒充数据。平台这条按
「类型 + agent + 上海日期」去重，定时任务当天重跑不会重复投递。

组合口径：
- 收益 = `account_equity_daily` 相邻两个交易日快照，剔除出入金（`pct_ex_flow`）；
- 回撤 = 每个账户日终权益相对近 60 个交易日高点的回撤，取最差账户；
- 成交 = `oms_trade` 逐笔（含费移动加权成本算卖出实现盈亏）；
- 持仓 = `oms_position` + 当日不复权收盘价；
- 名次 = `leaderboard_snapshot` 当日行；基准 = `index_kline` 的 `hs300`。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.agent.domain.ports import AgentRosterPort, TradingReviewPort
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.catalog import (
    TRADING_REVIEW_EVENT_TYPE,
    severity_of,
)
from app.shared.events.domain.models import NewEvent
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.time import CN_TZ, now_cn, to_cn, trade_date_of

logger = logging.getLogger(__name__)

_ZERO = Decimal(0)
_COST_STEP = Decimal("0.0001")
_MONEY_STEP = Decimal("0.01")

#: 单条事件里最多带多少笔成交 / 多少只持仓：复盘要看全，但不能把 prompt 撑爆。
MAX_REVIEW_TRADES = 200
MAX_REVIEW_POSITIONS = 60


def trading_review_dedupe_key(agent_id: UUID, at: datetime) -> str:
    """当天只投一次：按上海时区取日期，与节律/采集口径一致。"""
    local = at.astimezone(CN_TZ)
    return f"{TRADING_REVIEW_EVENT_TYPE}:{agent_id}:{local:%Y%m%d}"


def money_text(value: Decimal) -> str:
    return str(Decimal(value).quantize(_MONEY_STEP))


def ratio(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


def fill_rows(
    trades, day: date, names: dict[str, str] | None = None
) -> list[dict[str, Any]]:
    """逐笔成交明细，卖出带上实现盈亏。

    与 `calendar_portfolio.day_trade_summary` 的差别：那里按「账户 + 代码 + 方向」
    合并，适合日历的一天摘要；复盘要的是**每一笔**（同一只票分几次买、分几次卖，
    买点卖点错在哪只有逐笔才看得出来）。成本口径一致：含买卖费用、移动加权。
    """
    names = names or {}
    holdings: dict[tuple[UUID, str], tuple[int, Decimal]] = {}
    rows: list[dict[str, Any]] = []
    for trade in trades:
        key = (trade.account_id, trade.code)
        qty, cost = holdings.get(key, (0, _ZERO))
        realized: Decimal | None = None
        sold_cost: Decimal | None = None
        if trade.side == "buy":
            total = qty + trade.qty
            if total > 0:
                cost = ((cost * qty + trade.amount + trade.fee) / total).quantize(
                    _COST_STEP
                )
            qty = total
        else:
            if qty >= trade.qty:
                sold_cost = cost * trade.qty
                realized = trade.amount - trade.fee - sold_cost
            qty -= trade.qty
            if qty <= 0:
                qty, cost = 0, _ZERO
        holdings[key] = (qty, cost)
        if to_cn(trade.traded_at).date() != day:
            continue
        rows.append(
            {
                "account_id": str(trade.account_id),
                "code": trade.code,
                "name": names.get(trade.code),
                "side": trade.side,
                "qty": trade.qty,
                "price": money_text(trade.price),
                "amount": money_text(trade.amount),
                "fee": money_text(trade.fee),
                "realized_pnl": money_text(realized) if realized is not None else None,
                "realized_pct": ratio(realized / sold_cost)
                if realized is not None and sold_cost and sold_cost > 0
                else None,
                "basis_missing": trade.side == "sell" and realized is None,
                "traded_at": to_cn(trade.traded_at).isoformat(),
            }
        )
    return rows


@dataclass(slots=True)
class DispatchTradingReview:
    """平台收盘后兜底：投给当日有成交的在册 agent，一条一个 agent。"""

    agents: AgentRosterPort
    review: TradingReviewPort
    events: EventStorePort
    publisher: PublishEvent

    async def execute(self, *, now: datetime | None = None) -> int:
        at = now or now_cn()
        day = trade_date_of(at)
        # 调度器默认 trading_day_only=True；应用层再判一次，测试和手工触发都不依赖调度器。
        if not is_trading_day(day):
            return 0
        active = [agent_id for agent_id, _name in await self.agents.list_active_agents()]
        if not active:
            return 0
        traded = await self.review.agents_with_trades(day, active)
        if not traded:
            return 0
        rows = await self.review.review_for_agents(sorted(traded), day)
        sent = 0
        for row in rows:
            agent_id = UUID(str(row["agent_id"]))
            try:
                receipt = await self.publisher.execute(
                    self._event(agent_id, row, at), now=at
                )
            except Exception:
                # 单个 agent 失败不拖垮整批；下一次定时任务还会再来。
                logger.warning("交易复盘唤醒投递失败 agent=%s", agent_id, exc_info=True)
                continue
            if receipt.created:
                sent += 1
        await self.events.commit()
        return sent

    def _event(self, agent_id: UUID, row: dict[str, Any], at: datetime) -> NewEvent:
        payload = {
            **row,
            "agent_id": str(agent_id),
            # 与 schedule.* / agent.task_assigned 同一投递定向键。
            "target_agent_id": str(agent_id),
            "reason": "收盘后复盘：当日有成交，带当日客观成绩",
        }
        return NewEvent(
            type=TRADING_REVIEW_EVENT_TYPE,
            subject_type="agent",
            subject_id=str(agent_id),
            payload=payload,
            dedupe_key=trading_review_dedupe_key(agent_id, at),
            origin="scheduler",
            severity=severity_of(TRADING_REVIEW_EVENT_TYPE),
            as_of=at,
        )
