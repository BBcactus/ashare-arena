"""日终权益快照：收盘后给每个账户落一行 `account_equity_daily`。

**为什么单独一个用例**：`record_day_start_equity`（09:20）只留「今天的基准」，日与日
之间的盈亏要能回溯就必须每天收盘后把终值存下来。日历（`agent/application/calendar.py`）
按 `(account_id, trade_date)` 区间读它算两种口径，见 `trading/domain/equity_daily.py`。

口径与坑：
- **按收盘行情重估**：`oms_position.last_price` 只在撮合时更新，直接拿它算收盘权益会把
  「早上最后一笔成交价」当收盘价。这里统一用行情 port 覆盖，缺行情的账户记 gap 不写
  （缺数据填 0 是铁律的反面）。
- **净出入金窗口是 `(上一交易日, 当日]`**：周末/节假日充值也要算进下一个交易日的
  net_flow，否则周一会被误判成「交易赚了」。
- **幂等**：唯一约束 `(account_id, trade_date)` + ON CONFLICT DO UPDATE，同一天重跑
  只更新不新增。
- **失败隔离**：逐账户 `commit()`，单个账户出错先 `rollback()` 再继续下一个；
  `asyncio.CancelledError` 必须继续抛（11-23 复盘：吞掉取消会让进程停不下来）。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from app.marketdata.domain.trading_days import is_trading_day, previous_trading_day
from app.shared.kernel.time import now_cn, trade_date_of
from app.trading.application.portfolio import _quote_map
from app.trading.domain.equity_daily import EquityDaily
from app.trading.domain.mandate import equity_snapshot
from app.trading.domain.models import Account, Position, QuoteView
from app.trading.domain.ports import MarketReadPort, TradingRepository

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class SnapshotDailyEquity:
    """调度任务入口：`main.py` 每个交易日 15:40 跑一次（结算与采集都跑完之后）。"""

    repo: TradingRepository
    market: MarketReadPort

    async def execute(
        self, *, trade_date: date | None = None, now: datetime | None = None
    ) -> dict:
        day = trade_date or trade_date_of(now or now_cn())
        if not is_trading_day(day):
            # 非交易日没有收盘价，写出来的只会是伪数据
            return {
                "date": day.isoformat(),
                "status": "skipped",
                "reason": "not_trading_day",
                "count": 0,
                "written": 0,
                "accounts": [],
            }

        prev = previous_trading_day(day)
        # 已归档账户不再续写日终快照（item 385）：归档后余额可能被清零，继续写只会
        # 产出一串 0/0 的「亏损日」，日历与权益曲线都会失真。历史行保留。
        accounts = [a for a in await self.repo.list_accounts() if not a.archived]
        # 持仓一次批量取（行情也要一次批量问），但单个账户查询失败只记它自己失败：
        # 失败隔离不能因为「批量预取」就把整个收盘任务拖挂。
        held, failed = await self._positions_by_account(accounts)
        quotes, _ = await _quote_map(
            self.market,
            sorted({p.code for rows in held.values() for p in rows if p.qty_total > 0}),
        )

        rows: list[dict] = []
        for account in accounts:
            if account.id in failed:
                rows.append({"account_id": account.id, "status": "error", "gap": "positions.read_failed"})
                continue
            try:
                rows.append(await self._snapshot(account, held[account.id], quotes, day, prev))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("日终权益快照失败：account_id=%s date=%s", account.id, day)
                await self._safe_rollback()
                rows.append({"account_id": account.id, "status": "error"})

        written = sum(1 for row in rows if row["status"] == "written")
        logger.info(
            "日终权益快照：%s 共 %d 个账户，写入 %d 个，其中 %d 个记 gap",
            day,
            len(accounts),
            written,
            sum(1 for row in rows if row["status"] == "gap"),
        )
        return {
            "date": day.isoformat(),
            "previous_trade_date": prev.isoformat(),
            "status": "done",
            "count": len(accounts),
            "written": written,
            "accounts": rows,
        }

    async def _positions_by_account(
        self, accounts: list[Account]
    ) -> tuple[dict[UUID, list[Position]], set[UUID]]:
        """批量取持仓；返回 (账户→持仓, 读失败的账户 id)。CancelledError 照旧上抛。"""
        held: dict[int, list[Position]] = {}
        failed: set[int] = set()
        for account in accounts:
            try:
                held[account.id] = await self.repo.list_positions(account.id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("日终权益快照读持仓失败：account_id=%s", account.id)
                failed.add(account.id)
                await self._safe_rollback()
        return held, failed

    async def _snapshot(
        self,
        account: Account,
        positions: list[Position],
        quotes: dict[str, QuoteView],
        day: date,
        prev: date,
    ) -> dict:
        # 缺行情的持仓会退回「撮合时的成交价」，那是盘中某个时点而不是收盘价，
        # 写进快照就是伪数据 → 整个账户记 gap，这一天留空。
        # 判据看 `quotes` 里缺哪些，而不是行情调用返回的「失败码」：批量接口可能
        # 成功返回但少几只，那种静默缺失才是最危险的。
        held = {p.code for p in positions if p.qty_total > 0}
        unpriced = sorted(held - set(quotes))
        valued = [
            replace(p, last_price=quotes[p.code].price) if p.code in quotes else p
            for p in positions
        ]
        snapshot = equity_snapshot(account.cash, valued)
        unpriced = sorted(set(unpriced) | set(snapshot.unpriced))
        if unpriced:
            # 缺行情就当没算过：不写半截快照，日历那天继续显示 null + gap
            return {
                "account_id": account.id,
                "status": "gap",
                "gap": "unpriced:" + ",".join(unpriced),
            }

        net_flow: Decimal = await self.repo.sum_ledger_flow(account.id, after=prev, upto=day)
        await self.repo.save_equity_daily(
            EquityDaily(
                account_id=account.id,
                trade_date=day,
                equity_close=snapshot.equity,
                cash_close=account.cash,
                net_flow=net_flow,
            )
        )
        # 逐账户提交：一个账户出错只回滚它自己，不连坐已写好的账户
        await self.repo.commit()
        return {
            "account_id": account.id,
            "status": "written",
            "equity": str(snapshot.equity),
            "net_flow": str(net_flow),
        }

    async def _safe_rollback(self) -> None:
        try:
            await self.repo.rollback()
        except Exception:
            logger.warning("日终权益快照 rollback 失败", exc_info=True)


__all__ = ["SnapshotDailyEquity"]
