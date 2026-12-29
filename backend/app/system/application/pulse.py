"""盘中巡检（pulse）：把「市场发生了什么」变成事件投给订阅的 agent（`docs/agent-cycle-and-arena.md` §三）。

分工不变——**数字归工具，判断归 agent**：这里只做便宜的规则判定（见 `domain/pulse_rules.py`），
产出**事实事件**；至于「该不该追、该不该走」由被唤醒的 agent 自己判断。

三条铁律：
1. 只在**交易日**的连续竞价时段跑（`is_continuous_trading` + `is_trading_day`）：
   周末/节假日东财会返回上一交易日快照，照跑就会把旧数据当成今天的事实投出去；
2. 幂等靠 `dedupe_key = pulse:{type}:{trade_date}:{key}`——同一标的同一天同一类异动只投一次，
   进程重启 / 重复巡检不会刷屏；
3. 事件 `origin="rule"`（来源是平台规则），因此被唤醒的会话 `access=held`，不能自主开仓。
"""
from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.marketdata.domain.trading_days import is_trading_day
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.models import NewEvent
from app.shared.events.infrastructure.directory import SqlAccountAudience
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.time import is_continuous_trading, now_cn, to_beijing_iso, trade_date_of
from app.system.domain.pulse_rules import (
    MAX_SECTOR_EVENTS,
    Signal,
    dec,
    pool_signals,
    position_signals,
    sector_signals,
)
from app.trading.application.breaker import scan_daily_loss
from app.trading.application.mandate import limits_from_settings
from app.trading.domain.mandate import MandateLimits

#: 巡检产出的发布器工厂（测试可注入假的，不必连库）
PublisherFactory = Callable[[], AbstractAsyncContextManager["PublishEvent"]]


@asynccontextmanager
async def _session_publisher() -> AsyncIterator[PublishEvent]:
    async with session_scope() as session:
        # 止损/止盈等 risk.* 事件带 account_id：只唤醒持有该账户的 agent。
        yield PublishEvent(
            SqlEventStore(session), audience=SqlAccountAudience(session)
        )


@dataclass(slots=True)
class PulseResult:
    """一轮巡检的账：投了什么、跳过了什么、哪些源拿不到。"""

    ran: bool = False
    skipped: str = ""
    counts: dict[str, int] = field(default_factory=dict)
    marked: int = 0  # 本轮按行情刷新 last_price 的持仓数
    gaps: list[str] = field(default_factory=list)
    as_of: datetime | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "ran": self.ran,
            "skipped": self.skipped or None,
            "counts": dict(self.counts),
            "marked": self.marked,
            "gaps": list(self.gaps),
            "as_of": to_beijing_iso(self.as_of) if self.as_of else None,
        }


@dataclass(slots=True)
class PulseEngine:
    """一轮盘中巡检：持仓风控 → 涨停池 → 炸板池 → 板块异动。"""

    market: Any  # MarketDataContainer（只用其用例，不碰 adapter）
    trading: Any  # TradingContainer（只用 repo_scope / agents / settings）
    publisher_factory: PublisherFactory | None = None

    async def execute(
        self, *, now: datetime | None = None, force: bool = False
    ) -> PulseResult:
        """跑一轮巡检。

        `force=True` 只用于人工强制巡检，**跳过连续竞价与交易日两道检查**，
        其余逻辑（幂等 dedupe_key / 事件 origin=rule）不变。
        """
        as_of = now or now_cn()
        result = PulseResult(as_of=as_of)
        if not force and (
            not is_continuous_trading(as_of)
            or not is_trading_day(trade_date_of(as_of))
        ):
            result.skipped = "非交易日或非连续竞价时段，巡检不跑"
            return result

        result.ran = True
        day = trade_date_of(as_of)

        # 熔断巡检（§三「触及即熔断」的自愈面）：账户不主动下单也要被盯住
        tripped, gaps = await self._scan_breakers(as_of)
        if tripped:
            result.counts["risk.daily_loss_limit"] = tripped
        result.gaps.extend(gaps)

        factory = self.publisher_factory or _session_publisher
        async with factory() as publisher:
            positions = await self._positions()
            if positions:
                quotes = await self._quotes([p["code"] for p in positions])
                # 先把当日价写回持仓：熔断/净值/排行榜看 last_price，不能停在「上次成交价」
                result.marked = await self._mark_to_market(quotes)
                signals, gaps = position_signals(positions, quotes, day)
                result.gaps.extend(gaps)
                await self._publish(publisher, signals, as_of, result)

            zt = await self._pool(self.market.get_zt_pool, as_of)
            if zt is None:
                result.gaps.append("market.limit_up:pool.missing")
            else:
                await self._publish(
                    publisher, pool_signals(zt, day, kind="zt"), as_of, result
                )

            zb = await self._pool(self.market.get_zb_pool, as_of)
            if zb is None:
                result.gaps.append("market.break_board:pool.missing")
            else:
                await self._publish(
                    publisher, pool_signals(zb, day, kind="zb"), as_of, result
                )

            sectors = await self._sector_rows()
            if sectors is None:
                result.gaps.append("market.sector_surge:flow.missing")
            else:
                await self._publish(
                    publisher,
                    sector_signals(sectors, day, limit=MAX_SECTOR_EVENTS),
                    as_of,
                    result,
                )
        return result

    # -- 发布 -----------------------------------------------------------

    async def _publish(
        self,
        publisher: PublishEvent,
        signals: list[Signal],
        as_of: datetime,
        result: PulseResult,
    ) -> None:
        for signal in signals:
            receipt = await publisher.execute(
                NewEvent(
                    type=signal.type,
                    subject_type=signal.subject_type,
                    subject_id=signal.subject_id,
                    payload=signal.payload,
                    dedupe_key=signal.dedupe_key,
                    origin="rule",
                    severity=signal.severity,
                    as_of=as_of,
                )
            )
            if receipt.created:
                result.counts[signal.type] = result.counts.get(signal.type, 0) + 1

    # -- 熔断巡检 -------------------------------------------------------

    async def _scan_breakers(self, as_of: datetime) -> tuple[int, list[str]]:
        """重估每个账户权益，亏到 agent mandate 的线就置位（事件 dedupe 一天一次）。"""
        profiles = getattr(self.trading, "agents", None)
        settings = getattr(self.trading, "settings", None)
        # 真实容器给 Settings；测试/精简容器退回 domain 默认（与 Settings 默认同值）
        limits = limits_from_settings(settings) if settings else MandateLimits()
        async with self.trading.repo_scope() as repo:
            report = await scan_daily_loss(
                repo, profiles, default_limits=limits, now=as_of
            )
        return int(report["tripped"]), [str(g) for g in report["gaps"]]

    # -- 数据获取 -------------------------------------------------------

    async def _pool(self, use_case: Any, as_of: datetime) -> list[dict] | None:
        if use_case is None:
            return None
        tool = await use_case.execute(now=as_of)
        if tool.fact is None:
            return None
        return list(tool.fact.get("stocks") or [])

    async def _sector_rows(self) -> list[dict] | None:
        use_case = getattr(self.market, "get_sector_flow", None)
        if use_case is None:
            return None
        tool = await use_case.execute("industry")
        if tool.fact is None:
            return None
        return list(tool.fact.get("sectors") or [])

    async def _positions(self) -> list[dict]:
        """跨账户取持仓（只取有量的）。"""
        out: list[dict] = []
        async with self.trading.repo_scope() as repo:
            for account in await repo.list_accounts():
                for pos in await repo.list_positions(account.id):
                    out.append(
                        {
                            "account_id": account.id,
                            "principal_id": account.principal_id,
                            "code": pos.code,
                            "qty_total": pos.qty_total,
                            "cost_price": str(pos.cost_price),
                        }
                    )
        return out

    async def _mark_to_market(self, quotes: dict[str, dict]) -> int:
        """按最新行情刷新持仓 `last_price`（缺价就跳过，不拿 0 顶）。

        只做定向 `UPDATE last_price`（item 88 P1-4）：`save_position` 是整行绝对写，
        巡检读到的持仓对象在「读 → 写」之间可能已被撮合成交改过 `qty_total/cost_price`，
        整行回写会把成交结果抹掉。盯市只该动价格这一列。
        """
        if not quotes:
            return 0
        marked = 0
        async with self.trading.repo_scope() as repo:
            for account in await repo.list_accounts():
                for pos in await repo.list_positions(account.id):
                    row = quotes.get(pos.code)
                    if not row:
                        continue
                    price = dec(row.get("price"))
                    if price <= 0 or price == pos.last_price:
                        continue
                    await repo.update_position_last_price(
                        pos.account_id, pos.code, price
                    )
                    marked += 1
            if marked:
                await repo.commit()
        return marked

    async def _quotes(self, codes: list[str]) -> dict[str, dict]:
        codes = sorted({code for code in codes if code})
        use_case = getattr(self.market, "get_quotes", None)
        if not codes or use_case is None:
            return {}
        tool = await use_case.execute(codes)
        if tool.fact is None:
            return {}
        return {row["code"]: row for row in tool.fact.get("items") or []}
