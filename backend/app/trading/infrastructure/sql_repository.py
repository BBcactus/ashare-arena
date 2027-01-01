"""`TradingRepository` 的 SQLAlchemy 实现。

只做「领域对象 ↔ ORM 行」的搬运和查询组合，不写业务判断。
事务由调用方控制（API 里一个请求一个 session，matcher 每单一个 session），
提交/回滚统一走 `commit()/rollback()`。
"""
from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import cast
from uuid import UUID

from sqlalchemy import and_, column, delete, func, or_, select, table, text, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.domain.models import AgentStatus
from app.identity.infrastructure.models import Agent as AgentRow
from app.identity.infrastructure.models import Principal, UserAccount
from app.shared.audit.records import AuditRecord
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.models import NewEvent
from app.shared.events.infrastructure.directory import SqlAccountAudience
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.infra.models import ConfigEntry
from app.shared.kernel.capabilities import effective_capabilities
from app.shared.kernel.errors import Conflict, Forbidden, NotFound
from app.shared.kernel.time import CN_TZ, MARKET_CLOSE, combine_cn, now_utc, to_utc
from app.shared.kernel.trading_rules import Side
from app.trading.domain.account_rules import AccountRules, normalize_allowed_boards
from app.trading.domain.breaker import Breaker, BreakerKind, BreakerStatus
from app.trading.domain.capital import (
    CapitalPoolRow,
    CapitalTransferKind,
    CapitalTransferRecord,
    UserCapitalPool,
)
from app.trading.domain.equity_daily import FLOW_LEDGER_TYPES, EquityDaily
from app.trading.domain.fill_probability import FillFeatures
from app.trading.domain.idempotency import (
    ORDER_IDEMPOTENCY_INDEX,
    DuplicateOrderIdempotencyError,
)
from app.trading.domain.kill_switch import (
    KEY_KILL_SWITCH,
    SCOPE_GLOBAL,
    KillSwitch,
    from_value,
    to_value,
)
from app.trading.domain.mandate import MandateLimits
from app.trading.domain.models import (
    Account,
    AccountBinding,
    AuctionSettlement,
    AuctionSnapshot,
    LedgerEntry,
    LedgerType,
    Order,
    OrderStatus,
    Position,
    Security,
    T1Roll,
    Trade,
    money,
)
from app.trading.domain.ports import ContestTradeGate, RoleTradingGate
from app.trading.domain.rejections import OrderRejection, RejectionScope
from app.trading.domain.trade_rule import RuleType, TradeRule
from app.trading.domain.trigger import OcoRole, OrderTrigger, TriggerKind, TriggerStatus
from app.trading.infrastructure.models import (
    AccountEquityDaily,
    AgentAccountBinding,
    CapitalAccount,
    OmsAuctionSettlement,
    OmsLedger,
    OmsOrder,
    OmsOrderReject,
    OmsOrderTrigger,
    OmsPosition,
    OmsRoll,
    OmsTrade,
    RiskBreaker,
)
from app.trading.infrastructure.models import (
    CapitalTransfer as CapitalTransferRow,
)
from app.trading.infrastructure.models import (
    TradeRule as TradeRuleRow,
)
from app.trading.infrastructure.models import (
    UserCapital as UserCapitalRow,
)

logger = logging.getLogger(__name__)

# 咨询锁命名空间，避免和别的模块的 advisory lock 撞 key
_LOCK_NS = 0x5452  # "TR"

#: 跨域只读投影：09:25 开盘价取 marketdata 的 auction_daily，不 import 对方 ORM。
_AUCTION_DAILY = table(
    "auction_daily",
    column("code"),
    column("trade_date"),
    column("auction_price"),
    column("auction_volume"),
    column("auction_amount"),
)


def _trade_rule(row: TradeRuleRow) -> TradeRule:
    """行 → 领域规则。`params` 原样透出（写入口已校验，读路径不改写历史参数）。"""
    return TradeRule(
        id=row.id,
        agent_id=row.agent_id,
        rule_type=RuleType(row.rule_type),
        params=dict(row.params or {}),
        enabled=row.enabled,
        source=row.source,
        note=row.note,
        created_at=row.created_at,
    )


def _breaker(row: RiskBreaker) -> Breaker:
    return Breaker(
        id=row.id,
        kind=BreakerKind(row.kind),
        account_id=row.account_id,
        principal_id=row.principal_id,
        agent_id=row.agent_id,
        day=row.day,
        status=BreakerStatus(row.status),
        loss_pct=row.loss_pct,
        limit_pct=row.limit_pct,
        equity=row.equity,
        day_start_equity=row.day_start_equity,
        triggered_at=row.triggered_at,
        cleared_at=row.cleared_at,
        cleared_by=row.cleared_by,
        note=row.note,
        rule=row.rule,
    )


def _account_rules(row: CapitalAccount) -> AccountRules:
    """行 → 账户规则值对象。

    S1 迁移前的旧行 / 刚加列时的 NULL：按缺省规则兜底（板块 `{main}`，fail-closed）。
    `MandateLimits` 自己有区间校验，列里存了非法值会当场炸，不静默放过。
    """
    fallback = AccountRules.default()
    return AccountRules(
        mandate=MandateLimits(
            max_position_pct=(
                row.max_position_pct
                if row.max_position_pct is not None
                else fallback.mandate.max_position_pct
            ),
            max_gross_pct=(
                row.max_gross_pct
                if row.max_gross_pct is not None
                else fallback.mandate.max_gross_pct
            ),
            max_daily_loss_pct=(
                row.max_daily_loss_pct
                if row.max_daily_loss_pct is not None
                else fallback.mandate.max_daily_loss_pct
            ),
            max_trades_per_day=(
                row.max_trades_per_day
                if row.max_trades_per_day is not None
                else fallback.mandate.max_trades_per_day
            ),
        ),
        allowed_boards=normalize_allowed_boards(row.allowed_boards),
        allowed_playbooks=tuple(row.allowed_playbooks or ()),
        forbidden=tuple(row.forbidden or ()),
    )


def _account(row: CapitalAccount) -> Account:
    return Account(
        id=row.id,
        principal_id=row.principal_id,
        currency=row.currency,
        initial_capital=row.initial_capital,
        cash=row.cash,
        frozen_cash=row.frozen_cash,
        withdrawable_cash=row.withdrawable_cash,
        source=row.source,
        day_start_equity=row.day_start_equity,
        day_start_date=row.day_start_date,
        name=row.name or "",
        archived_at=row.archived_at,
        contest_id=row.contest_id,
        owner_agent_id=row.owner_agent_id,
        playbook_id=row.playbook_id,
        rules=_account_rules(row),
    )


def _position(row: OmsPosition) -> Position:
    return Position(
        account_id=row.account_id,
        code=row.code,
        qty_total=row.qty_total,
        qty_available=row.qty_available,
        frozen_qty=row.frozen_qty,
        cost_price=row.cost_price,
        last_price=row.last_price,
    )


def _user_capital(row: UserCapitalRow) -> UserCapitalPool:
    return UserCapitalPool(
        id=row.id,
        principal_id=row.principal_id,
        total_capital=row.total_capital,
        available_capital=row.available_capital,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _capital_transfer(row: CapitalTransferRow) -> CapitalTransferRecord:
    return CapitalTransferRecord(
        id=row.id,
        principal_id=row.principal_id,
        account_id=row.account_id,
        kind=CapitalTransferKind(row.kind),
        amount=row.amount,
        pool_balance_after=row.pool_balance_after,
        account_balance_after=row.account_balance_after,
        note=row.note,
        operator=row.operator,
        dedupe_key=row.dedupe_key,
        created_at=row.created_at,
    )


def _binding(row: AgentAccountBinding) -> AccountBinding:
    return AccountBinding(
        id=row.id,
        agent_id=row.agent_id,
        account_id=row.account_id,
        owner_user_id=row.owner_user_id,
        is_default=row.is_default,
        source=row.source or "user",
        created_by=row.created_by or "",
        created_at=row.created_at,
        updated_at=row.updated_at,
        revoked_at=row.revoked_at,
    )


def _order(row: OmsOrder) -> Order:
    return Order(
        id=row.id,
        account_id=row.account_id,
        agent_id=row.agent_id,
        code=row.code,
        side=Side(row.side),
        price=row.price,
        qty=row.qty,
        filled_qty=row.filled_qty,
        filled_amount=row.filled_amount,
        est_fee=row.est_fee,
        status=OrderStatus(row.status),
        reason=row.reason or "",
        idempotency_key=row.idempotency_key,
        submitted_at=row.submitted_at,
        filled_at=row.filled_at,
        cancelled_at=row.cancelled_at,
        expired_at=row.expired_at,
        queue_ahead=row.queue_ahead,
        queued_at=row.queued_at,
        queue_ref_volume=row.queue_ref_volume,
        queue_ref_seal=row.queue_ref_seal,
        last_match_skip=row.last_match_skip,
        last_match_at=row.last_match_at,
        origin=row.origin or "agent",
        parent_trigger_id=row.parent_trigger_id,
        replaces_order_id=row.replaces_order_id,
        replaced_by_order_id=row.replaced_by_order_id,
        priority=row.priority if row.priority is not None else 100,
        auction_pending=bool(row.auction_pending),
        trial_budget_id=row.trial_budget_id,
        playbook_key=row.playbook_key,
        playbook_version=row.playbook_version,
        strategy_rule_id=row.strategy_rule_id,
        strategy_version_id=row.strategy_version_id,
        strategy_signal_id=row.strategy_signal_id,
    )


def _trigger(row: OmsOrderTrigger) -> OrderTrigger:
    return OrderTrigger(
        id=row.id,
        account_id=row.account_id,
        agent_id=row.agent_id,
        code=row.code,
        side=Side(row.side),
        kind=TriggerKind(row.kind),
        status=TriggerStatus(row.status),
        qty=row.qty,
        reserved_qty=row.reserved_qty,
        trigger_spec=row.trigger_spec,
        action_spec=row.action_spec,
        oco_group=row.oco_group,
        oco_role=OcoRole(row.oco_role) if row.oco_role else None,
        parent_order_id=row.parent_order_id,
        child_order_id=row.child_order_id,
        child_idempotency_key=row.child_idempotency_key,
        fire_seq=row.fire_seq,
        last_observed_price=row.last_observed_price,
        last_seal_volume=row.last_seal_volume,
        last_quote_as_of=row.last_quote_as_of,
        last_quote_code=row.last_quote_code,
        last_quote_source=row.last_quote_source,
        last_quote_prev_close=row.last_quote_prev_close,
        armed_at=row.armed_at,
        triggered_at=row.triggered_at,
        firing_since=row.firing_since,
        valid_until=row.valid_until,
        expires_reason=row.expires_reason,
        last_block_reason=row.last_block_reason,
        last_block_at=row.last_block_at,
        retry_count=row.retry_count,
        reason=row.reason or "",
        trace_id=row.trace_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _rejection(row: OmsOrderReject) -> OrderRejection:
    return OrderRejection(
        id=row.id,
        account_id=row.account_id,
        agent_id=row.agent_id,
        code=row.code,
        side=Side(row.side),
        price=row.price,
        qty=row.qty,
        reason_code=row.reason_code,
        scope=RejectionScope(row.scope),
        message=row.message,
        price_band=row.price_band,
        counters=row.counters or [],
        facts=row.facts or {},
        resume=row.resume,
        session_access=row.session_access,
        session_id=row.session_id,
        trace_id=row.trace_id,
        created_at=row.created_at,
    )


def _auction_settlement(row: OmsAuctionSettlement) -> AuctionSettlement:
    return AuctionSettlement(
        id=row.id,
        trade_date=row.trade_date,
        code=row.code,
        auction_price=row.auction_price,
        status=row.status,
        source=row.source or "",
        filled_orders=row.filled_orders,
        filled_qty=row.filled_qty,
        gap=row.gap or "",
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _trade(row: OmsTrade) -> Trade:
    from app.shared.kernel.trading_rules import Fee

    return Trade(
        id=row.id,
        order_id=row.order_id,
        account_id=row.account_id,
        code=row.code,
        side=Side(row.side),
        price=row.price,
        qty=row.qty,
        amount=row.amount,
        fee=Fee(
            commission=row.commission,
            stamp_tax=row.stamp_tax,
            transfer_fee=row.transfer_fee,
            total=row.fee,
        ),
        traded_at=row.traded_at,
        match_type=row.match_type or "continuous",
        realized_pnl=row.realized_pnl if row.realized_pnl is not None else Decimal("0.00"),
    )


#: strategy `role` 表的只读投影（item 111 / S2）。与 `identity/infrastructure/role_catalog.py`
#: 同口径：不 import 对方 ORM、不建 FK，只按表名 + 列名取闸门需要的四列。
_ROLE_TABLE = table(
    "role",
    column("name"),
    column("kind"),
    column("trading_enabled"),
    column("capabilities", JSONB),
)


#: strategy `playbook` 表的只读投影（item 275 / S2 打法闸门）：只取 id + key。
_PLAYBOOK_TABLE = table(
    "playbook",
    column("id"),
    column("key"),
)


#: competition `contest` 表的只读投影（item 361 比赛账户交易闸门）：只取判 phase 的列。
#: 不 import 对方 ORM、不建 FK；`Contest.phase` 的口径在 `ContestTradeGate.phase` 里复制。
_CONTEST_TABLE = table(
    "contest",
    column("id"),
    column("name"),
    column("status"),
    column("start_date"),
    column("end_date"),
    column("settled_at"),
)


#: 贴板成交概率用到的三张 marketdata 表的只读投影（不 import 对方 ORM、不建 FK）。
_SEAL_FEATURE_TABLE = table(
    "seal_snapshot",
    column("code"),
    column("trade_date"),
    column("seal_ratio"),
    column("break_count"),
    column("first_limit_time"),
    column("ts"),
)
_ZT_FEATURE_TABLE = table(
    "zt_pool",
    column("code"),
    column("trade_date"),
    column("seal_ratio"),
    column("break_count"),
    column("first_limit_time"),
)
_BOOK_SEAL_TABLE = table(
    "quote_book",
    column("code"),
    column("ts"),
    column("bid1_price"),
    column("bid1_vol"),
    column("ask1_price"),
)


def _is_order_idempotency_conflict(exc: IntegrityError) -> bool:
    """这次 `IntegrityError` 是不是撞了 `uq_oms_order_idempotency_key`。

    只认这个约束：其它唯一/外键冲突照常抛。asyncpg 方言的约束名在
    `exc.orig` 里要往里走一层（同 `identity.infrastructure.sql_repository` 的
    `_is_agent_name_conflict` 口径）。
    """
    error = exc.orig
    unique_violation = False
    for _ in range(3):
        if error is None:
            break
        if getattr(error, "sqlstate", None) == "23505":
            unique_violation = True
        if getattr(error, "constraint_name", None) == ORDER_IDEMPOTENCY_INDEX:
            return unique_violation
        error = getattr(error, "orig", None)
    return False


class SqlTradingRepository:
    def __init__(
        self,
        session: AsyncSession,
        *,
        trial_guard: object | None = None,
        strategy_guard: object | None = None,
    ) -> None:
        self.session = session
        # 试验预算守卫（item 635）：只在下单/成交同事务里追加约束与自动停用，
        # 不替换任何既有风控。由 container 装配；测试可留空（不挂用预算）。
        self.trial_guard = trial_guard
        # 策略模拟盘执行守卫（item 641 S3）：只对带 strategy_version_id 的单追加
        # 版本闸门/成交归属/自动停用撤单；不替换既有风控与账务。
        self.strategy_guard = strategy_guard

    async def notify_trial_settled(
        self,
        *,
        order: Order,
        account: Account | None = None,
        trade_ids: Sequence[int] | None = None,
        now: datetime,
    ) -> None:
        """成交结算后同事务通知试验预算（归属分片已写、重算/自动停用/撤在途；不 commit）。"""
        guard = self.trial_guard
        if guard is None or order.trial_budget_id is None and not trade_ids:
            return
        callback = getattr(guard, "on_trades_settled", None)
        if callable(callback):
            await callback(
                order=order, account=account, trade_ids=trade_ids, now=now
            )
            return
        legacy = getattr(guard, "on_order_settled", None)
        if legacy is None or order.trial_budget_id is None:
            return
        await legacy(
            account_id=order.account_id,
            trial_budget_id=order.trial_budget_id,
            now=now,
        )

    async def attribute_trial_trade(
        self, *, order: Order, trade: Trade, now: datetime
    ) -> Trade:
        """为单笔成交写试验归属分片（幂等），回写 `oms_trade.realized_pnl` 的试验口径。"""
        guard = self.trial_guard
        callback = getattr(guard, "allocate_trade", None)
        if guard is None or not callable(callback):
            return trade
        pnl = await callback(order=order, trade=trade, now=now)
        if trade.id is not None:
            await self.session.execute(
                update(OmsTrade)
                .where(OmsTrade.id == trade.id)
                .values(realized_pnl=pnl)
            )
            trade.realized_pnl = pnl
        return trade

    async def allow_trial_fill(
        self,
        *,
        order: Order,
        account: Account,
        position: Position | None,
        now: datetime,
    ) -> bool:
        """撮合写入成交前校验试验预算（BUY 且带归属才查；停用/达限/缺数据撤单不成交）。"""
        guard = self.trial_guard
        if guard is None or order.trial_budget_id is None:
            return True
        if str(getattr(order.side, "value", order.side)).lower() != "buy":
            return True
        callback = getattr(guard, "allow_buy_settlement", None)
        if not callable(callback):
            return True
        return bool(
            await callback(
                repo=self,
                order=order,
                account=account,
                position=position,
                now=now,
            )
        )

    async def allow_strategy_fill(
        self,
        *,
        order: Order,
        account: Account,
        position: Position | None,
        now: datetime,
    ) -> bool:
        """撮合写入成交前校验策略版本闸门（BUY 且带策略归属才查；§6.7）。

        - 版本 active 且账户策略总闸未启用 → True；
        - 否则由守卫同事务撤剩余量 + `fill_rejected` gap 并返回 False；
        - 守卫未装配但订单带 `strategy_version_id` → fail-closed 返回 False（不成交）。
        """
        if order.strategy_version_id is None:
            return True
        if str(getattr(order.side, "value", order.side)).lower() != "buy":
            return True
        guard = self.strategy_guard
        if guard is None:
            logger.error(
                "strategy.guard_unavailable: allow_strategy_fill without strategy_guard order_id=%s",
                order.id,
            )
            return False
        callback = getattr(guard, "allow_buy_settlement", None)
        if not callable(callback):
            logger.error(
                "strategy.guard_unavailable: allow_buy_settlement missing order_id=%s",
                order.id,
            )
            return False
        return bool(
            await callback(
                repo=self,
                order=order,
                account=account,
                position=position,
                now=now,
            )
        )

    async def attribute_strategy_trade(
        self, *, order: Order, trade: Trade, now: datetime
    ) -> Trade:
        """为单笔策略归属成交写 `strategy_fill` 并更新 `strategy_position`（幂等，§6.7）。"""
        if order.strategy_version_id is None:
            return trade
        guard = self.strategy_guard
        callback = getattr(guard, "allocate_trade", None)
        if guard is None or not callable(callback):
            # fail-closed：带策略归属的成交必须能归因，守卫缺失时拒绝整笔结算
            logger.error(
                "strategy.guard_unavailable: attribute_strategy_trade without strategy_guard "
                "order_id=%s trade_id=%s",
                order.id,
                trade.id,
            )
            raise Conflict(
                "策略执行守卫未装配，无法归因策略成交",
                code="strategy.guard_unavailable",
                detail={"order_id": order.id, "trade_id": trade.id},
            )
        await callback(order=order, trade=trade, now=now)
        return trade

    async def has_open_strategy_order(
        self,
        account_id: UUID,
        strategy_version_id: int,
        *,
        code: str,
        side: str,
    ) -> bool:
        """该策略版本在某代码方向上是否已有在途单（runner 判 order_in_flight 用，只读）。"""
        row = (
            await self.session.execute(
                select(OmsOrder.id)
                .where(
                    OmsOrder.account_id == account_id,
                    OmsOrder.strategy_version_id == strategy_version_id,
                    OmsOrder.code == code,
                    OmsOrder.side == side.lower(),
                    OmsOrder.status.in_(["submitted", "partial"]),
                )
                .limit(1)
            )
        ).first()
        return row is not None

    async def list_open_strategy_buy_orders(
        self, account_id: UUID, strategy_version_id: int
    ) -> list[Order]:
        """该账户该策略版本剩余未成交买单（含部分成交，按 id 升序并加行锁）。"""
        rows = (
            await self.session.execute(
                select(OmsOrder)
                .where(
                    OmsOrder.account_id == account_id,
                    OmsOrder.strategy_version_id == strategy_version_id,
                    OmsOrder.side == "buy",
                    OmsOrder.status.in_(["submitted", "partial"]),
                )
                .order_by(OmsOrder.id.asc())
                .with_for_update()
            )
        ).scalars().all()
        return [_order(row) for row in rows]

    async def list_open_strategy_account_buy_orders(
        self, account_id: UUID
    ) -> list[Order]:
        """该账户下所有策略归属的未成交买单（不区分版本，按 id 升序并加行锁）。"""
        rows = (
            await self.session.execute(
                select(OmsOrder)
                .where(
                    OmsOrder.account_id == account_id,
                    OmsOrder.strategy_version_id.is_not(None),
                    OmsOrder.side == "buy",
                    OmsOrder.status.in_(["submitted", "partial"]),
                )
                .order_by(OmsOrder.id.asc())
                .with_for_update()
            )
        ).scalars().all()
        return [_order(row) for row in rows]

    async def list_open_trial_buy_orders(
        self, account_id: UUID, trial_budget_id: int
    ) -> list[Order]:
        """该账户该试验预算下剩余未成交买单（含部分成交，按 id 升序并加行锁）。"""
        rows = (
            await self.session.execute(
                select(OmsOrder)
                .where(
                    OmsOrder.account_id == account_id,
                    OmsOrder.trial_budget_id == trial_budget_id,
                    OmsOrder.side == "buy",
                    OmsOrder.status.in_(["submitted", "partial"]),
                )
                .order_by(OmsOrder.id.asc())
                .with_for_update()
            )
        ).scalars().all()
        return [_order(row) for row in rows]

    # ------------------------------------------------------------------ 账户

    async def get_account(
        self,
        account_id: UUID,
        *,
        for_update: bool = False,
        refresh: bool = False,
    ) -> Account | None:
        """按 id 取账户；`for_update` 只加行锁，`refresh` 才保证读到库里的值。

        **锁不是刷新**：命中 session 身份映射时，`for_update=True` 仍返回会话里
        读到的那份快照（见下），拿它做「先读后整行写」会按旧值落库（roadmap #20③）。
        需要「锁内一定读库值」的写路径用 `get_account_for_update`，或显式
        `refresh=True`（`populate_existing`）。默认 `refresh=False` 保持身份映射
        语义不变——`refund_archived_account` 等依赖同一事务未提交值的调用方
        不能被动改变行为。**会话里有未 flush 的 ORM 改动时不要用 `refresh=True`**：
        `populate_existing` 会用库里的行覆盖内存改动（本仓储 `autoflush=False`，
        未 flush 的改动不会先落库）。
        """
        stmt = select(CapitalAccount).where(CapitalAccount.id == account_id)
        if for_update:
            # 保持身份映射语义（不加 populate_existing）：命中会话对象时返回会话里的
            # 值，调用方在本事务内先读后改的顺序依赖这一点。需要「锁内一定读库值」
            # 的路径（下单/撤单/竞价结算/归档退款）用 get_account_for_update。
            stmt = stmt.with_for_update()
        if refresh:
            stmt = stmt.execution_options(populate_existing=True)
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        return _account(row) if row else None

    async def get_accounts_bulk(self, account_ids: list[UUID]) -> dict[UUID, Account]:
        """一次按 id 批量取账户（排行榜快照用，审计 P2-10）：把 N 次 get_account 压成 1 次。

        不存在于结果里的 id 表示账户缺失，调用方按「无账户」处理，与 get_account 返回
        None 同口径。
        """
        ids = list(dict.fromkeys(account_ids))
        if not ids:
            return {}
        stmt = select(CapitalAccount).where(CapitalAccount.id.in_(ids))
        rows = (await self.session.execute(stmt)).scalars().all()
        return {row.id: _account(row) for row in rows}

    async def get_account_for_update(
        self, account_id: UUID, *, refresh: bool = False
    ) -> Account | None:
        """锁内重读账户：直接读列值（`SELECT ... FOR UPDATE`），绕过 session 身份映射。

        为什么不能复用 `get_account(..., for_update=True)`：后者命中身份映射时返回的是
        会话里的旧对象，拿它做资金校验或整行回写会覆盖并发提交的成交/出入金
        （item 85 P0-2；归档退款同理，PR #292 对抗评审 P2-2）。

        `refresh=False`（默认）只读列、不碰身份映射：同一事务里更早写下的值（如归档
        刚写的未提交 `archived_at`）对这条 SELECT 可见。`refund_archived_account` 依赖
        这一点——它随后 `save_account(locked)` 回写该列，读不到就会清空归档时间。
        `refresh=True` 额外用 `populate_existing` 把会话里的 ORM 实例对齐到锁内行，
        供「先读、刷新、再用 ORM 读/写」的调用方使用；不要把它做成全局默认——契约外
        的调用方是否依赖未提交的会话值无法在这里判断。会话里有**未 flush 的 ORM 改动**
        时不要用 `refresh=True`：`populate_existing` 会用库里的行覆盖未 flush 的内存改动
        （本仓储 `autoflush=False`）。
        """
        if refresh:
            locked = (
                await self.session.execute(
                    select(CapitalAccount)
                    .where(CapitalAccount.id == account_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            return _account(locked) if locked else None
        row = (
            await self.session.execute(
                select(CapitalAccount.__table__)
                .where(CapitalAccount.id == account_id)
                .with_for_update()
            )
        ).first()
        # 列读的 Row 与 ORM 实体同列同名，`_account` 只做属性搬运
        return _account(cast(CapitalAccount, row)) if row else None

    async def get_account_by_principal(
        self, principal_id: UUID, *, for_update: bool = False
    ) -> Account | None:
        """个人账户口径：比赛账户不算，避免个人充值/汇总/默认下单误落比赛资金池。"""
        stmt = (
            select(CapitalAccount)
            .where(
                CapitalAccount.principal_id == principal_id,
                CapitalAccount.archived_at.is_(None),
                CapitalAccount.contest_id.is_(None),
            )
            .order_by(CapitalAccount.creation_order.desc())
            .limit(1)
        )
        if for_update:
            stmt = stmt.with_for_update()
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        return _account(row) if row else None

    async def get_contest_account(
        self, contest_id: int, agent_id: UUID, *, for_update: bool = False
    ) -> Account | None:
        """比赛专用账户：一场比赛一个 agent 一个，不复用个人账户。"""
        stmt = select(CapitalAccount).where(
            CapitalAccount.contest_id == contest_id,
            CapitalAccount.owner_agent_id == agent_id,
            CapitalAccount.archived_at.is_(None),
        )
        if for_update:
            stmt = stmt.with_for_update()
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        return _account(row) if row else None

    async def contest_trade_gate(self, contest_id: int) -> ContestTradeGate | None:
        # item 361：比赛账户能不能开仓，取决于所属比赛的赛期相位（不是账户自身）。
        row = (
            await self.session.execute(
                select(
                    _CONTEST_TABLE.c.id,
                    _CONTEST_TABLE.c.name,
                    _CONTEST_TABLE.c.status,
                    _CONTEST_TABLE.c.start_date,
                    _CONTEST_TABLE.c.end_date,
                    _CONTEST_TABLE.c.settled_at,
                ).where(_CONTEST_TABLE.c.id == contest_id)
            )
        ).mappings().first()
        if row is None:
            return None
        return ContestTradeGate(
            contest_id=int(row["id"]),
            name=str(row["name"]),
            status=str(row["status"]),
            start_date=row["start_date"],
            end_date=row["end_date"],
            settled_at=row["settled_at"],
        )

    async def count_contest_accounts(self, contest_id: int, agent_id: UUID) -> int:
        """含已归档：退赛/赛后归档后又重新报名过几届，决定名字里的「第N期」。"""
        count = await self.session.scalar(
            select(func.count())
            .select_from(CapitalAccount)
            .where(
                CapitalAccount.contest_id == contest_id,
                CapitalAccount.owner_agent_id == agent_id,
            )
        )
        return int(count or 0)

    async def list_accounts(self) -> list[Account]:
        rows = (await self.session.execute(select(CapitalAccount))).scalars().all()
        return [_account(row) for row in rows]

    async def list_accounts_by_principal(
        self, principal_id: UUID, *, include_archived: bool = False
    ) -> list[Account]:
        stmt = select(CapitalAccount).where(CapitalAccount.principal_id == principal_id)
        if not include_archived:
            stmt = stmt.where(CapitalAccount.archived_at.is_(None))
        stmt = stmt.order_by(CapitalAccount.creation_order)
        rows = (await self.session.execute(stmt)).scalars().all()
        return [_account(r) for r in rows]

    async def count_account_activity(self, account_id: UUID) -> dict[str, int]:
        """数账户名下的业务记录：有记录就只能归档不能删（用户定）。"""
        counts: dict[str, int] = {}
        for key, model in (
            ("orders", OmsOrder),
            ("trades", OmsTrade),
            ("ledger", OmsLedger),
            ("positions", OmsPosition),
        ):
            stmt = select(func.count()).select_from(model).where(model.account_id == account_id)
            counts[key] = int((await self.session.execute(stmt)).scalar_one() or 0)
        counts["total"] = sum(counts.values())
        return counts

    async def delete_account(self, account_id: UUID) -> None:
        row = await self.session.get(CapitalAccount, account_id)
        if row is not None:
            await self.session.delete(row)
            await self.session.flush()

    async def delete_bindings_by_account(self, account_id: UUID) -> None:
        """物理删账户前清掉全部绑定行（含已软撤销的历史，FK 是 RESTRICT）。"""
        await self.session.execute(
            delete(AgentAccountBinding).where(AgentAccountBinding.account_id == account_id)
        )
        await self.session.flush()

    # -------------------------------------------------------------- 账户绑定

    async def list_bindings_by_agent(
        self, agent_id: UUID, *, active_only: bool = True
    ) -> list[AccountBinding]:
        stmt = select(AgentAccountBinding).where(AgentAccountBinding.agent_id == agent_id)
        if active_only:
            stmt = stmt.where(AgentAccountBinding.revoked_at.is_(None))
        stmt = stmt.order_by(
            AgentAccountBinding.is_default.desc(),
            AgentAccountBinding.created_at.desc(),
            AgentAccountBinding.id.desc(),
        )
        rows = (await self.session.execute(stmt)).scalars().all()
        return [_binding(r) for r in rows]

    async def list_bindings_by_owner(
        self, owner_user_id: UUID, *, active_only: bool = True
    ) -> list[AccountBinding]:
        """该 owner 名下所有 agent 的绑定（跨 agent 只读，S6；走 `ix_..._owner`）。"""
        stmt = select(AgentAccountBinding).where(
            AgentAccountBinding.owner_user_id == owner_user_id
        )
        if active_only:
            stmt = stmt.where(AgentAccountBinding.revoked_at.is_(None))
        stmt = stmt.order_by(
            AgentAccountBinding.is_default.desc(),
            AgentAccountBinding.created_at.desc(),
            AgentAccountBinding.id.desc(),
        )
        rows = (await self.session.execute(stmt)).scalars().all()
        return [_binding(r) for r in rows]

    async def list_bindings_by_account(
        self, account_id: UUID, *, active_only: bool = True
    ) -> list[AccountBinding]:
        stmt = select(AgentAccountBinding).where(AgentAccountBinding.account_id == account_id)
        if active_only:
            stmt = stmt.where(AgentAccountBinding.revoked_at.is_(None))
        rows = (await self.session.execute(stmt.order_by(AgentAccountBinding.id))).scalars().all()
        return [_binding(r) for r in rows]

    async def get_binding(
        self, agent_id: UUID, account_id: UUID, *, active_only: bool = True
    ) -> AccountBinding | None:
        stmt = select(AgentAccountBinding).where(
            AgentAccountBinding.agent_id == agent_id,
            AgentAccountBinding.account_id == account_id,
        )
        if active_only:
            stmt = stmt.where(AgentAccountBinding.revoked_at.is_(None))
        row = (await self.session.execute(stmt.limit(1))).scalar_one_or_none()
        return _binding(row) if row else None

    async def agent_owner_user_id(self, agent_id: UUID) -> UUID | None:
        """agent 的归属用户（S8）：比赛自动绑定要写的 `owner_user_id` 来源。"""
        return (
            await self.session.execute(
                select(AgentRow.owner_user_id).where(AgentRow.id == agent_id)
            )
        ).scalar_one_or_none()

    async def add_binding(self, binding: AccountBinding) -> AccountBinding:
        row = AgentAccountBinding(
            agent_id=binding.agent_id,
            account_id=binding.account_id,
            owner_user_id=binding.owner_user_id,
            is_default=binding.is_default,
            source=binding.source,
            created_by=binding.created_by,
        )
        self.session.add(row)
        await self.session.flush()
        return _binding(row)

    async def save_binding(self, binding: AccountBinding) -> None:
        row = await self.session.get(AgentAccountBinding, binding.id)
        if row is None:
            return
        row.is_default = binding.is_default
        row.revoked_at = binding.revoked_at
        row.source = binding.source
        await self.session.flush()

    async def clear_default_binding(
        self, agent_id: UUID, *, except_binding_id: int | None = None
    ) -> None:
        stmt = (
            update(AgentAccountBinding)
            .where(
                AgentAccountBinding.agent_id == agent_id,
                AgentAccountBinding.revoked_at.is_(None),
                # 裸列与部分唯一索引 `uq_agent_account_binding_default`
                # （`WHERE is_default AND revoked_at IS NULL`）的谓词逐字一致，
                # PG 才能证明查询谓词蕴含索引谓词、用上该索引；
                # `.is_(True)` 渲染成 `IS true`，蕴含证明失败（roadmap #26）。
                # 列 `NOT NULL DEFAULT false`，两种写法行集等价。
                AgentAccountBinding.is_default,
            )
            .values(is_default=False, updated_at=func.now())
        )
        if except_binding_id is not None:
            stmt = stmt.where(AgentAccountBinding.id != except_binding_id)
        await self.session.execute(stmt)

    async def save_account(self, account: Account) -> None:
        row = await self.session.get(CapitalAccount, account.id)
        if row is None:
            raise LookupError(f"账户不存在: {account.id}")
        row.cash = account.cash
        row.frozen_cash = account.frozen_cash
        row.withdrawable_cash = account.withdrawable_cash
        row.currency = account.currency
        row.source = account.source
        row.initial_capital = account.initial_capital
        if account.name:
            row.name = account.name
        # 归档时间以对象为准（None = 未归档，用于恢复）；误传未读库的对象会清空，调用方保证读全
        row.archived_at = account.archived_at
        # 账户主打法以对象为准：None = 清除（回退 agent 主打法）
        row.playbook_id = account.playbook_id
        # 基准权益「非 None 才写」：没从库里读过这两个字段的 Account 被保存时不得把基准清空
        if account.day_start_equity is not None:
            row.day_start_equity = account.day_start_equity
        if account.day_start_date is not None:
            row.day_start_date = account.day_start_date
        # 账户规则整组回写：`Account.rules` 恒有值（缺省规则兜底），不会写成 NULL
        rules = account.rules
        row.max_position_pct = rules.mandate.max_position_pct
        row.max_gross_pct = rules.mandate.max_gross_pct
        row.max_daily_loss_pct = rules.mandate.max_daily_loss_pct
        row.max_trades_per_day = rules.mandate.max_trades_per_day
        row.allowed_boards = rules.board_values()
        row.allowed_playbooks = list(rules.allowed_playbooks)
        row.forbidden = list(rules.forbidden)

    async def update_account_archived_at(
        self, account_id: UUID, archived_at: datetime
    ) -> None:
        """归档只写 `archived_at` 一列（PR #292 对抗评审 P2-2）。

        整行 `save_account` 会把调用方读到的现金/冻结按旧值写回，抹掉并发成交的
        扣款（退款按旧余额算 = 净造钱）。归档只改归档状态，资金列一概不碰。
        """
        await self.session.execute(
            update(CapitalAccount)
            .where(CapitalAccount.id == account_id)
            .values(archived_at=archived_at)
        )

    async def save_day_start_equity(
        self,
        account_id: UUID,
        *,
        equity: Decimal | None,
        trade_date: date | None,
    ) -> None:
        """只写日初基准两列，不碰现金/冻结（item 85 P0-2：禁止陈旧整行回写）。"""
        await self.session.execute(
            update(CapitalAccount)
            .where(CapitalAccount.id == account_id)
            .values(day_start_equity=equity, day_start_date=trade_date)
        )

    async def add_account(self, account: Account) -> Account:
        rules = account.rules
        row = CapitalAccount(
            principal_id=account.principal_id,
            name=account.name or "",
            currency=account.currency,
            initial_capital=account.initial_capital,
            cash=account.cash,
            frozen_cash=account.frozen_cash,
            withdrawable_cash=account.withdrawable_cash,
            source=account.source,
            day_start_equity=account.day_start_equity,
            day_start_date=account.day_start_date,
            contest_id=account.contest_id,
            owner_agent_id=account.owner_agent_id,
            playbook_id=account.playbook_id,
            max_position_pct=rules.mandate.max_position_pct,
            max_gross_pct=rules.mandate.max_gross_pct,
            max_daily_loss_pct=rules.mandate.max_daily_loss_pct,
            max_trades_per_day=rules.mandate.max_trades_per_day,
            allowed_boards=rules.board_values(),
            allowed_playbooks=list(rules.allowed_playbooks),
            forbidden=list(rules.forbidden),
        )
        self.session.add(row)
        await self.session.flush()
        # 没起名字就给个能认的默认名（id 要 flush 后才有）
        if not row.name:
            row.name = f"账户 #{row.id}"
            await self.session.flush()
        account.id = row.id
        account.name = row.name
        return account

    # ------------------------------------------------------------------ 证券

    async def security(self, code: str) -> Security | None:
        from app.marketdata.infrastructure.models import Security as SecurityRow

        row = await self.session.get(SecurityRow, code)
        if row is None:
            return None
        return Security(
            code=row.code,
            name=row.name,
            market=row.market,
            board=row.board,
            is_st=row.is_st,
            status=row.status,
        )

    # ------------------------------------------------------------------ 持仓

    async def get_position(
        self, account_id: UUID, code: str, *, for_update: bool = False
    ) -> Position | None:
        stmt = select(OmsPosition).where(
            OmsPosition.account_id == account_id, OmsPosition.code == code
        )
        if for_update:
            # 不加 populate_existing（item 85 P2-1 评估）：liquidation._cancel_open_orders
            # 在同一事务里对同一持仓连续处理多张卖单，依赖身份映射里逐笔累计的
            # frozen_qty 扣减；刷新会丢掉前一笔未提交的修改。其它调用方会话内首读即锁。
            stmt = stmt.with_for_update()
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        return _position(row) if row else None

    async def get_position_for_update(self, account_id: UUID, code: str) -> Position | None:
        """锁内重读持仓：直接读列值（`SELECT ... FOR UPDATE`），绕过 session 身份映射。

        为什么不能复用 `get_position(..., for_update=True)`：后者命中身份映射时返回
        会话里的对象。`expire_open_orders` 每单 commit（同一会话跨事务复用仓储），
        第二张卖单若命中上一单留下的旧持仓对象，会按旧 `frozen_qty` 解冻并整行回写，
        把期间并发成交已解冻的冻结重新冻回去（roadmap #20②，真库实测泄漏 100 股）。
        调用点在锁读前没有未提交的持仓修改，列读不会丢挂起变更。

        `liquidation._cancel_open_orders` 仍在**同一事务**里对同一持仓连续处理多张
        卖单，依赖身份映射逐笔累计，继续用 `get_position(for_update=True)`。
        """
        stmt = (
            select(OmsPosition.__table__)
            .where(OmsPosition.account_id == account_id, OmsPosition.code == code)
            .with_for_update()
        )
        row = (await self.session.execute(stmt)).first()
        if row is None:
            return None
        # 列读返回的是 Row 而非 OmsPosition，不能走 `_position()`（类型不同）；
        # 这里的映射与 `_position` 同一口径。
        return Position(
            account_id=row.account_id,
            code=row.code,
            qty_total=row.qty_total,
            qty_available=row.qty_available,
            frozen_qty=row.frozen_qty,
            cost_price=row.cost_price,
            last_price=row.last_price,
        )

    async def list_positions(self, account_id: UUID) -> list[Position]:
        rows = (
            await self.session.execute(
                select(OmsPosition)
                .where(
                    OmsPosition.account_id == account_id,
                    OmsPosition.qty_total > 0,
                )
                .order_by(OmsPosition.code)
            )
        ).scalars().all()
        return [_position(row) for row in rows]

    async def list_closed_positions(self, account_id: UUID, day: date) -> list[Position]:
        """当日清仓的持仓行：`qty_total=0` 且当天存在卖出成交。

        持仓行在清仓后保留（`qty_total=0`、`cost_price=0`），所以「今天清仓」不能靠
        `updated_at`（`last_price` 盯市也会刷这列），必须回到成交表看当天有没有卖出。
        时区按北京时间切日，避免 UTC 会话把 15:00 后的回补成交算到第二天。
        """
        start = combine_cn(day, time.min)
        end = start + timedelta(days=1)
        sold_today = (
            select(OmsTrade.id)
            .where(
                OmsTrade.account_id == OmsPosition.account_id,
                OmsTrade.code == OmsPosition.code,
                OmsTrade.side == Side.SELL.value,
                OmsTrade.traded_at >= start,
                OmsTrade.traded_at < end,
            )
            .exists()
        )
        rows = (
            await self.session.execute(
                select(OmsPosition)
                .where(
                    OmsPosition.account_id == account_id,
                    OmsPosition.qty_total == 0,
                    sold_today,
                )
                .order_by(OmsPosition.code)
            )
        ).scalars().all()
        return [_position(row) for row in rows]

    async def list_positions_bulk(self, account_ids: list[UUID]) -> dict[UUID, list[Position]]:
        """一次按 account_id 批量取持仓（排行榜快照用，审计 P2-10）：N 次 list_positions → 1 次。

        与单账户版同口径：只取 `qty_total > 0`、按 code 排序；无持仓的账户返回空列表。
        """
        ids = list(dict.fromkeys(account_ids))
        if not ids:
            return {}
        stmt = (
            select(OmsPosition)
            .where(OmsPosition.account_id.in_(ids), OmsPosition.qty_total > 0)
            .order_by(OmsPosition.account_id, OmsPosition.code)
        )
        rows = (await self.session.execute(stmt)).scalars().all()
        out: dict[UUID, list[Position]] = {account_id: [] for account_id in ids}
        for row in rows:
            out.setdefault(row.account_id, []).append(_position(row))
        return out

    async def list_position_trades(self, account_id: UUID, codes: list[str]) -> list[Trade]:
        if not codes:
            return []
        rows = (await self.session.execute(
            select(OmsTrade).where(OmsTrade.account_id == account_id, OmsTrade.code.in_(codes))
            .order_by(OmsTrade.traded_at, OmsTrade.id)
        )).scalars().all()
        return [_trade(row) for row in rows]

    async def save_position(self, position: Position) -> None:
        row = (
            await self.session.execute(
                select(OmsPosition).where(
                    OmsPosition.account_id == position.account_id,
                    OmsPosition.code == position.code,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            row = OmsPosition(account_id=position.account_id, code=position.code)
            self.session.add(row)
        row.qty_total = position.qty_total
        row.qty_available = position.qty_available
        row.frozen_qty = position.frozen_qty
        row.cost_price = position.cost_price
        row.last_price = position.last_price

    async def update_position_last_price(
        self, account_id: UUID, code: str, price: Decimal
    ) -> None:
        """定向更新盯市价，不动数量/成本（pulse 并发安全的写入口，item 88 P1-4）。"""
        await self.session.execute(
            update(OmsPosition)
            .where(OmsPosition.account_id == account_id, OmsPosition.code == code)
            .values(last_price=price)
        )

    async def update_position_available(
        self, account_id: UUID, code: str, qty_available: int
    ) -> None:
        """定向更新可卖数量，不动总量/成本（T+1 解锁并发安全的写入口，item 88 P1-4）。"""
        await self.session.execute(
            update(OmsPosition)
            .where(OmsPosition.account_id == account_id, OmsPosition.code == code)
            .values(qty_available=qty_available)
        )

    # ------------------------------------------------------------------ 委托

    async def add_order(self, order: Order) -> Order:
        row = OmsOrder(
            account_id=order.account_id,
            agent_id=order.agent_id,
            code=order.code,
            side=str(order.side),
            price=order.price,
            qty=order.qty,
            filled_qty=order.filled_qty,
            filled_amount=order.filled_amount,
            est_fee=order.est_fee,
            status=str(order.status),
            reason=order.reason,
            idempotency_key=order.idempotency_key,
            submitted_at=order.submitted_at or now_utc(),
            filled_at=order.filled_at,
            queue_ahead=order.queue_ahead,
            queued_at=order.queued_at,
            queue_ref_volume=order.queue_ref_volume,
            queue_ref_seal=order.queue_ref_seal,
            origin=order.origin,
            parent_trigger_id=order.parent_trigger_id,
            replaces_order_id=order.replaces_order_id,
            replaced_by_order_id=order.replaced_by_order_id,
            priority=order.priority,
            auction_pending=order.auction_pending,
            trial_budget_id=order.trial_budget_id,
            playbook_key=order.playbook_key,
            playbook_version=order.playbook_version,
            strategy_rule_id=order.strategy_rule_id,
            strategy_version_id=order.strategy_version_id,
            strategy_signal_id=order.strategy_signal_id,
        )
        self.session.add(row)
        try:
            await self.session.flush()
        except IntegrityError as exc:
            # 并发同键下单：预检与 INSERT 之间有窗口，唯一索引是最后一道闸。
            # 先回滚本事务（precheck 之后可能已有未提交写入），调用方回读原单。
            if not _is_order_idempotency_conflict(exc):
                raise
            await self.session.rollback()
            raise DuplicateOrderIdempotencyError from None
        order.id = row.id
        order.submitted_at = row.submitted_at
        return order

    async def get_order(self, order_id: int) -> Order | None:
        row = await self.session.get(OmsOrder, order_id)
        return _order(row) if row else None

    async def get_order_for_update(self, order_id: int) -> Order | None:
        """锁内重读订单：`populate_existing` 保证一定用库里的值（item 85 P2-1）。

        身份映射对 ORM 实例是弱引用，但同会话里任何强引用（路由预读、eager load、
        关系加载）都会让它存活到锁内重读；不加 `populate_existing` 就会拿锁前的
        `filled_qty/status` 解冻与改状态——已成交订单可被撤成 cancelled、部分成交
        会多解冻（蚕食其它委托的冻结）。各调用方在本次锁读前都没有未提交的订单
        修改（撤单/废单/撮合/竞价/收口都是「锁读后才改」），刷新不会丢挂起变更。
        """
        row = (
            await self.session.execute(
                select(OmsOrder)
                .where(OmsOrder.id == order_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        return _order(row) if row else None

    async def find_order_by_idempotency(self, key: str) -> Order | None:
        row = (
            await self.session.execute(
                select(OmsOrder).where(OmsOrder.idempotency_key == key)
            )
        ).scalar_one_or_none()
        return _order(row) if row else None

    async def save_order(self, order: Order) -> None:
        """整行回写委托的账务与状态列（无乐观锁/版本比对）。

        **调用方契约**：必须已持有该委托的行锁（`get_order_for_update`），并在锁内
        完成状态迁移后再落库——`auction_pending` 按对象原样回写（终态迁移走
        `Order.enter_terminal` 时已一并清零），锁外用陈旧对象整行回写会覆盖并发
        成交/撤单（item 85 的 P0 教训）。本方法不做防御性兜底：业务规则不进
        infrastructure，静默强改字段会掩盖调用方错误（PR #309 评审 adv P3-5）。
        """
        row = await self.session.get(OmsOrder, order.id)
        if row is None:
            raise LookupError(f"委托不存在: {order.id}")
        row.filled_qty = order.filled_qty
        row.filled_amount = order.filled_amount
        row.est_fee = order.est_fee
        row.status = str(order.status)
        row.reason = order.reason
        # 改单继承幂等键：旧单必须先清空（唯一约束 uq_oms_order_idempotency_key），
        # 新单再写入同一个 key。save_order 是幂等键唯一的锁内写入口。
        row.idempotency_key = order.idempotency_key
        row.filled_at = order.filled_at
        row.cancelled_at = order.cancelled_at
        row.expired_at = order.expired_at
        row.queue_ahead = order.queue_ahead
        row.queued_at = order.queued_at
        row.queue_ref_volume = order.queue_ref_volume
        row.queue_ref_seal = order.queue_ref_seal
        row.last_match_skip = order.last_match_skip
        row.last_match_at = order.last_match_at
        row.auction_pending = order.auction_pending
        row.replaced_by_order_id = order.replaced_by_order_id
        # 试验归属只在首次落库时确定；存量旧行（无归属）在首次 save 时补写一次，
        # 之后归属不可变（改单继承原单归属，绝不会被 save_order 改写）。
        if row.trial_budget_id is None and order.trial_budget_id is not None:
            row.trial_budget_id = order.trial_budget_id
            row.playbook_key = order.playbook_key
            row.playbook_version = order.playbook_version
        # 策略归属同理：首次落库确定，之后不可变。
        if row.strategy_version_id is None and order.strategy_version_id is not None:
            row.strategy_rule_id = order.strategy_rule_id
            row.strategy_version_id = order.strategy_version_id
            row.strategy_signal_id = order.strategy_signal_id

    async def record_match_skip(
        self,
        order_id: int,
        *,
        reason: str,
        at: datetime,
        min_interval_seconds: float,
    ) -> bool:
        """有界写入「最近一次撮合跳过原因」（roadmap #17）。

        一条 UPDATE 同时表达三个条件：委托仍在途、原因有变化或距上次写入超过
        阈值。阈值判断放在 SQL 里而不是先读后写，避免与并发终态转换竞态——
        已撤/已成交的委托不会被这条 UPDATE 重新写回跳过原因。
        """
        result = await self.session.execute(
            update(OmsOrder)
            .where(
                OmsOrder.id == order_id,
                OmsOrder.status.in_(["submitted", "partial"]),
                or_(
                    OmsOrder.last_match_skip.is_(None),
                    OmsOrder.last_match_skip != reason,
                    OmsOrder.last_match_at.is_(None),
                    OmsOrder.last_match_at
                    <= at - timedelta(seconds=min_interval_seconds),
                ),
            )
            .values(last_match_skip=reason, last_match_at=at)
            .execution_options(synchronize_session=False)
        )
        return int(getattr(result, "rowcount", 0) or 0) > 0

    async def list_orders(
        self,
        account_id: UUID,
        *,
        statuses: list[OrderStatus] | None = None,
        code: str | None = None,
        side: Side | None = None,
        limit: int = 100,
        after_id: int | None = None,
        ascending: bool = False,
    ) -> list[Order]:
        # 会话是 autoflush=False：先 flush 本事务里挂起的 `save_order` 改动，再查。
        # 分页撤销（liquidation._cancel_open_orders）依赖「查到的就是本事务的当前
        # 视图」——不 flush 的话已撤的委托仍会按旧状态被查回来（item 88 P1-2）。
        await self.session.flush()
        stmt = select(OmsOrder).where(OmsOrder.account_id == account_id)
        if statuses:
            stmt = stmt.where(OmsOrder.status.in_([str(s) for s in statuses]))
        if code is not None:
            stmt = stmt.where(OmsOrder.code == code)
        if side is not None:
            stmt = stmt.where(OmsOrder.side == str(side))
        if after_id is not None:
            stmt = stmt.where(
                OmsOrder.id > after_id if ascending else OmsOrder.id < after_id
            )
        stmt = stmt.order_by(
            OmsOrder.id.asc() if ascending else OmsOrder.id.desc()
        ).limit(limit)
        rows = (await self.session.execute(stmt)).scalars().all()
        return [_order(row) for row in rows]

    async def list_open_orders(self, limit: int = 50) -> list[Order]:
        rows = (
            await self.session.execute(
                select(OmsOrder)
                .where(OmsOrder.status.in_(["submitted", "partial"]))
                # §4.2：保护子单优先（priority 10 < 条件单 50 < 普通 100），同优先级 FIFO。
                .order_by(
                    OmsOrder.priority.asc(),
                    OmsOrder.submitted_at.asc(),
                    OmsOrder.id.asc(),
                )
                .limit(limit)
            )
        ).scalars().all()
        return [_order(row) for row in rows]

    async def list_auction_pending_orders(
        self, *, since: datetime, before: datetime
    ) -> list[Order]:
        rows = (
            await self.session.execute(
                select(OmsOrder)
                .where(
                    # 裸列写法与部分索引 `ix_oms_order_auction_pending` 的谓词
                    # （`WHERE auction_pending`）逐字一致，PG 才会走该索引；
                    # `.is_(True)` 渲染成 `IS true`，谓词蕴含证明失败（item 106 实测）。
                    # 列 `NOT NULL DEFAULT false`（迁移 20261279），两种写法行集等价。
                    OmsOrder.auction_pending,
                    OmsOrder.status.in_(["submitted", "partial"]),
                    OmsOrder.submitted_at >= since,
                    OmsOrder.submitted_at < before,
                )
                .order_by(OmsOrder.submitted_at.asc(), OmsOrder.id.asc())
            )
        ).scalars().all()
        return [_order(row) for row in rows]

    async def clear_auction_pending(self, *, since: datetime) -> int:
        result = await self.session.execute(
            update(OmsOrder)
            .where(
                # 同 `list_auction_pending_orders`：裸列才命中部分索引（item 106）。
                OmsOrder.auction_pending,
                OmsOrder.status.in_(["submitted", "partial"]),
                OmsOrder.submitted_at >= since,
            )
            .values(auction_pending=False)
        )
        # CursorResult 运行时一定有 rowcount；sqlalchemy 的 Result 类型没声明它。
        return int(getattr(result, "rowcount", 0) or 0)

    async def get_auction_snapshot(
        self, trade_date: date, code: str
    ) -> AuctionSnapshot | None:
        row = (
            await self.session.execute(
                select(
                    _AUCTION_DAILY.c.auction_price,
                    _AUCTION_DAILY.c.auction_volume,
                    _AUCTION_DAILY.c.auction_amount,
                ).where(
                    _AUCTION_DAILY.c.trade_date == trade_date,
                    _AUCTION_DAILY.c.code == code,
                )
            )
        ).one_or_none()
        # 0 / NULL 都是「没有开盘价」，不能当成交价用。
        if row is None or row.auction_price is None or row.auction_price <= 0:
            return None
        return AuctionSnapshot(
            price=row.auction_price,
            volume=row.auction_volume,
            amount=row.auction_amount,
        )

    async def get_auction_settlement(
        self, trade_date: date, code: str
    ) -> AuctionSettlement | None:
        row = (
            await self.session.execute(
                select(OmsAuctionSettlement).where(
                    OmsAuctionSettlement.trade_date == trade_date,
                    OmsAuctionSettlement.code == code,
                )
            )
        ).scalar_one_or_none()
        return _auction_settlement(row) if row else None

    async def upsert_auction_settlement(self, settlement: AuctionSettlement) -> None:
        stmt = pg_insert(OmsAuctionSettlement).values(
            trade_date=settlement.trade_date,
            code=settlement.code,
            auction_price=settlement.auction_price,
            status=settlement.status,
            source=settlement.source,
            filled_orders=settlement.filled_orders,
            filled_qty=settlement.filled_qty,
            gap=settlement.gap,
        )
        await self.session.execute(
            stmt.on_conflict_do_update(
                index_elements=[
                    OmsAuctionSettlement.trade_date,
                    OmsAuctionSettlement.code,
                ],
                set_={
                    "auction_price": stmt.excluded.auction_price,
                    "status": stmt.excluded.status,
                    "source": stmt.excluded.source,
                    "filled_orders": stmt.excluded.filled_orders,
                    "filled_qty": stmt.excluded.filled_qty,
                    "gap": stmt.excluded.gap,
                    "updated_at": func.now(),
                },
            )
        )

    async def list_open_order_codes(self) -> list[str]:
        """在途委托代码（`submitted/partial`，去重）。

        行情快照范围用它补「挂了单但不在持仓/观察池」的票：贴板排队要知道封单量，
        不采就永远没有队列基准。
        """
        rows = (
            await self.session.execute(
                select(OmsOrder.code)
                .where(OmsOrder.status.in_(["submitted", "partial"]))
                .distinct()
            )
        ).scalars().all()
        return sorted(rows)

    # ------------------------------------------------------------------ 触发单
    # 执行链 §4.1：本片只做纯读写映射；认领、fire_seq、reserved_qty 重算由 PR-3 的引擎负责。

    async def add_trigger(self, trigger: OrderTrigger) -> OrderTrigger:
        row = OmsOrderTrigger(
            account_id=trigger.account_id,
            agent_id=trigger.agent_id,
            code=trigger.code,
            side=str(trigger.side),
            kind=str(trigger.kind),
            status=str(trigger.status),
            qty=trigger.qty,
            reserved_qty=trigger.reserved_qty,
            trigger_spec=trigger.trigger_spec,
            action_spec=trigger.action_spec,
            oco_group=trigger.oco_group,
            oco_role=str(trigger.oco_role) if trigger.oco_role else None,
            parent_order_id=trigger.parent_order_id,
            child_order_id=trigger.child_order_id,
            child_idempotency_key=trigger.child_idempotency_key,
            fire_seq=trigger.fire_seq,
            last_observed_price=trigger.last_observed_price,
            last_seal_volume=trigger.last_seal_volume,
            last_quote_as_of=trigger.last_quote_as_of,
            last_quote_code=trigger.last_quote_code,
            last_quote_source=trigger.last_quote_source,
            last_quote_prev_close=trigger.last_quote_prev_close,
            armed_at=trigger.armed_at,
            triggered_at=trigger.triggered_at,
            firing_since=trigger.firing_since,
            valid_until=trigger.valid_until,
            expires_reason=trigger.expires_reason,
            last_block_reason=trigger.last_block_reason,
            last_block_at=trigger.last_block_at,
            retry_count=trigger.retry_count,
            reason=trigger.reason,
            trace_id=trigger.trace_id,
        )
        self.session.add(row)
        await self.session.flush()
        return _trigger(row)

    async def update_trigger_status(
        self, trigger_id: int, status: TriggerStatus
    ) -> None:
        row = await self.session.get(OmsOrderTrigger, trigger_id)
        if row is None:
            raise LookupError(f"触发单不存在: {trigger_id}")
        row.status = str(status)

    async def save_trigger(self, trigger: OrderTrigger) -> None:
        if trigger.id is None:
            raise LookupError("save_trigger 需要已落库的触发单（id 为空）")
        row = await self.session.get(OmsOrderTrigger, trigger.id)
        if row is None:
            raise LookupError(f"触发单不存在: {trigger.id}")
        row.agent_id = trigger.agent_id
        row.code = trigger.code
        row.side = str(trigger.side)
        row.kind = str(trigger.kind)
        row.status = str(trigger.status)
        row.qty = trigger.qty
        row.reserved_qty = trigger.reserved_qty
        row.trigger_spec = trigger.trigger_spec
        row.action_spec = trigger.action_spec
        row.oco_group = trigger.oco_group
        row.oco_role = str(trigger.oco_role) if trigger.oco_role else None
        row.parent_order_id = trigger.parent_order_id
        row.child_order_id = trigger.child_order_id
        row.child_idempotency_key = trigger.child_idempotency_key
        row.fire_seq = trigger.fire_seq
        row.last_observed_price = trigger.last_observed_price
        row.last_seal_volume = trigger.last_seal_volume
        row.last_quote_as_of = trigger.last_quote_as_of
        row.last_quote_code = trigger.last_quote_code
        row.last_quote_source = trigger.last_quote_source
        row.last_quote_prev_close = trigger.last_quote_prev_close
        row.armed_at = trigger.armed_at
        row.triggered_at = trigger.triggered_at
        row.firing_since = trigger.firing_since
        row.valid_until = trigger.valid_until
        row.expires_reason = trigger.expires_reason
        row.last_block_reason = trigger.last_block_reason
        row.last_block_at = trigger.last_block_at
        row.retry_count = trigger.retry_count
        row.reason = trigger.reason
        row.trace_id = trigger.trace_id

    async def get_trigger(self, trigger_id: int) -> OrderTrigger | None:
        row = await self.session.get(OmsOrderTrigger, trigger_id)
        return _trigger(row) if row is not None else None

    async def get_trigger_for_update(self, trigger_id: int) -> OrderTrigger | None:
        row = (
            await self.session.execute(
                select(OmsOrderTrigger)
                .where(OmsOrderTrigger.id == trigger_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        return _trigger(row) if row is not None else None

    async def find_trigger_by_child_idempotency_key(
        self, key: str
    ) -> OrderTrigger | None:
        row = (
            await self.session.execute(
                select(OmsOrderTrigger).where(
                    OmsOrderTrigger.child_idempotency_key == key
                )
            )
        ).scalar_one_or_none()
        return _trigger(row) if row is not None else None

    async def list_triggers_by_status(
        self,
        statuses: list[TriggerStatus],
        *,
        limit: int = 100,
    ) -> list[OrderTrigger]:
        rows = (
            await self.session.execute(
                select(OmsOrderTrigger)
                .where(
                    OmsOrderTrigger.status.in_([str(status) for status in statuses])
                )
                .order_by(OmsOrderTrigger.id.asc())
                .limit(limit)
            )
        ).scalars().all()
        return [_trigger(row) for row in rows]

    async def list_child_live_legs_to_reconcile(
        self, *, after_id: int | None = None, limit: int = 50
    ) -> list[OrderTrigger]:
        # 谓词下推（A1 第 11 轮 G11-1）：只有「子单已终态」或「预留 > 该 (账户, 代码)
        # 持仓余量」的 child_live 腿才是待收口候选。正常稳态腿（子单在途、预留未超
        # 余仓）根本不进结果集，`LIMIT` 因此不会被 id 小的在途前缀整窗占满——第 9 轮
        # 的扫描用 `list_triggers_by_status([CHILD_LIVE], limit=50)` 再在 Python 侧
        # 过滤，窗口被在途腿占满时终态错配腿永远排不进来。
        # 第二判据要求 `oms_position` 行**存在**（LEFT JOIN 后用主键非空判定），与
        # `_reconcile_live_leg` 锁内的复核同口径：持仓行缺失（如管理员清账）时扫描
        # 不猜、也不该每轮占一个候选位却零写入——那种腿由评估侧 `t1.unsellable` 与
        # matcher 的 `reconcile_position` 负责。
        terminal = [
            str(OrderStatus.FILLED),
            str(OrderStatus.CANCELLED),
            str(OrderStatus.EXPIRED),
        ]
        stmt = (
            select(OmsOrderTrigger)
            .join(OmsOrder, OmsOrder.id == OmsOrderTrigger.child_order_id)
            .outerjoin(
                OmsPosition,
                (OmsPosition.account_id == OmsOrderTrigger.account_id)
                & (OmsPosition.code == OmsOrderTrigger.code),
            )
            .where(
                OmsOrderTrigger.status == str(TriggerStatus.CHILD_LIVE),
                or_(
                    OmsOrder.status.in_(terminal),
                    and_(
                        OmsPosition.id.is_not(None),
                        OmsOrderTrigger.reserved_qty > OmsPosition.qty_total,
                    ),
                ),
            )
            .order_by(OmsOrderTrigger.id.asc())
            .limit(limit)
        )
        if after_id is not None:
            stmt = stmt.where(OmsOrderTrigger.id > after_id)
        rows = (await self.session.execute(stmt)).scalars().all()
        return [_trigger(row) for row in rows]

    async def list_triggers_by_account(
        self,
        account_id: UUID,
        *,
        statuses: list[TriggerStatus] | None = None,
        code: str | None = None,
        side: Side | None = None,
        limit: int = 100,
    ) -> list[OrderTrigger]:
        stmt = select(OmsOrderTrigger).where(OmsOrderTrigger.account_id == account_id)
        if statuses:
            stmt = stmt.where(
                OmsOrderTrigger.status.in_([str(status) for status in statuses])
            )
        if code is not None:
            stmt = stmt.where(OmsOrderTrigger.code == code)
        if side is not None:
            stmt = stmt.where(OmsOrderTrigger.side == str(side))
        rows = (
            await self.session.execute(
                stmt.order_by(OmsOrderTrigger.id.desc()).limit(limit)
            )
        ).scalars().all()
        return [_trigger(row) for row in rows]

    async def list_triggers_by_code(
        self,
        code: str,
        *,
        statuses: list[TriggerStatus] | None = None,
        limit: int = 100,
    ) -> list[OrderTrigger]:
        stmt = select(OmsOrderTrigger).where(OmsOrderTrigger.code == code)
        if statuses:
            stmt = stmt.where(
                OmsOrderTrigger.status.in_([str(status) for status in statuses])
            )
        rows = (
            await self.session.execute(
                stmt.order_by(OmsOrderTrigger.id.desc()).limit(limit)
            )
        ).scalars().all()
        return [_trigger(row) for row in rows]

    async def list_triggers_by_oco_group(
        self, oco_group: UUID
    ) -> list[OrderTrigger]:
        rows = (
            await self.session.execute(
                select(OmsOrderTrigger)
                .where(OmsOrderTrigger.oco_group == oco_group)
                .order_by(OmsOrderTrigger.id.asc())
            )
        ).scalars().all()
        return [_trigger(row) for row in rows]

    async def get_trigger_by_child_order(
        self, child_order_id: int
    ) -> OrderTrigger | None:
        row = (
            await self.session.execute(
                select(OmsOrderTrigger).where(
                    OmsOrderTrigger.child_order_id == child_order_id
                )
            )
        ).scalar_one_or_none()
        return _trigger(row) if row is not None else None

    async def list_triggers_by_parent_order(
        self, parent_order_id: int
    ) -> list[OrderTrigger]:
        rows = (
            await self.session.execute(
                select(OmsOrderTrigger)
                .where(OmsOrderTrigger.parent_order_id == parent_order_id)
                .order_by(OmsOrderTrigger.id.asc())
            )
        ).scalars().all()
        return [_trigger(row) for row in rows]

    # ------------------------------------------------------------------ 拒单回执

    async def add_rejection(self, rejection: OrderRejection) -> OrderRejection:
        row = OmsOrderReject(
            account_id=rejection.account_id,
            agent_id=rejection.agent_id,
            code=rejection.code,
            side=str(rejection.side),
            price=rejection.price,
            qty=rejection.qty,
            reason_code=rejection.reason_code,
            scope=str(rejection.scope),
            message=rejection.message,
            price_band=rejection.price_band,
            counters=rejection.counters,
            facts=rejection.facts,
            resume=rejection.resume,
            session_access=rejection.session_access,
            session_id=rejection.session_id,
            trace_id=rejection.trace_id,
        )
        self.session.add(row)
        await self.session.flush()
        return _rejection(row)

    async def list_rejections(
        self,
        account_id: UUID,
        *,
        since: datetime | None = None,
        code: str | None = None,
        limit: int = 20,
    ) -> list[OrderRejection]:
        stmt = select(OmsOrderReject).where(OmsOrderReject.account_id == account_id)
        if since is not None:
            stmt = stmt.where(OmsOrderReject.created_at >= since)
        if code is not None:
            stmt = stmt.where(OmsOrderReject.code == code)
        rows = (
            await self.session.execute(
                stmt.order_by(
                    OmsOrderReject.created_at.desc(), OmsOrderReject.id.desc()
                ).limit(limit)
            )
        ).scalars().all()
        return [_rejection(row) for row in rows]

    async def load_fill_features(
        self, code: str, *, trade_date: date, now: datetime
    ) -> FillFeatures:
        """贴板概率特征：封单强度 / 封板时长 / 开板次数 / 当日封单分位 / 距收盘。

        - `seal_ratio` 优先取当日最近的 `seal_snapshot`（10:00/11:00/13:30/14:30/15:00 五个
          时点），没有今日快照再退到 `zt_pool`（15:05 后才有当日行）；仍没有就是
          `None` → 上游不给概率、按确定性队列走。
        - 封单量分位用自己采的 `quote_book.bid1_vol`（当日贴板快照），捕捉「封单还在
          加厚」的形态；没有历史快照就是 `None`。
        """
        local = now.astimezone(CN_TZ)
        seal_ratio: float | None = None
        break_count: int | None = None
        first_limit: datetime | None = None
        for projection in (_SEAL_FEATURE_TABLE, _ZT_FEATURE_TABLE):
            stmt = select(
                projection.c.seal_ratio,
                projection.c.break_count,
                projection.c.first_limit_time,
            ).where(
                projection.c.code == code,
                projection.c.trade_date == trade_date,
            )
            stamp = projection.c.get("ts")  # zt_pool 没有 ts 列，按 trade_date 取即可
            if stamp is not None:
                stmt = stmt.order_by(stamp.desc().nullslast())
            row = (await self.session.execute(stmt.limit(1))).first()
            if row is not None:
                seal_ratio = float(row[0]) if row[0] is not None else None
                break_count = int(row[1]) if row[1] is not None else None
                first_limit = row[2]
                break

        day_start = combine_cn(local.date(), time.min)
        volumes = (
            (
                await self.session.execute(
                    select(_BOOK_SEAL_TABLE.c.bid1_vol)
                    .where(
                        _BOOK_SEAL_TABLE.c.code == code,
                        _BOOK_SEAL_TABLE.c.ts >= day_start,
                        _BOOK_SEAL_TABLE.c.bid1_price.is_not(None),
                        _BOOK_SEAL_TABLE.c.bid1_vol > 0,
                        (_BOOK_SEAL_TABLE.c.ask1_price.is_(None))
                        | (_BOOK_SEAL_TABLE.c.ask1_price <= _BOOK_SEAL_TABLE.c.bid1_price),
                    )
                    .order_by(_BOOK_SEAL_TABLE.c.ts)
                )
            )
            .scalars()
            .all()
        )
        seal_qty = int(volumes[-1]) if volumes else None
        seal_rank = None
        if volumes and seal_qty is not None:
            seal_rank = sum(1 for value in volumes if value <= seal_qty) / len(volumes)

        sealed_minutes = None
        if first_limit is not None:
            sealed_minutes = max(0, int((local - first_limit).total_seconds() // 60))
        close_at = combine_cn(local.date(), MARKET_CLOSE)
        minutes_to_close = max(0, int((close_at - local).total_seconds() // 60))

        return FillFeatures(
            seal_ratio=seal_ratio,
            seal_qty=seal_qty,
            seal_qty_rank=seal_rank,
            sealed_minutes=sealed_minutes,
            break_count=break_count,
            minutes_to_close=minutes_to_close,
        )

    # ------------------------------------------------------------------ 成交 / 流水

    async def add_trade(self, trade: Trade) -> Trade:
        row = OmsTrade(
            order_id=trade.order_id,
            account_id=trade.account_id,
            code=trade.code,
            side=str(trade.side),
            price=trade.price,
            qty=trade.qty,
            amount=trade.amount,
            fee=trade.fee.total,
            commission=trade.fee.commission,
            stamp_tax=trade.fee.stamp_tax,
            transfer_fee=trade.fee.transfer_fee,
            traded_at=trade.traded_at or now_utc(),
            match_type=trade.match_type,
            realized_pnl=trade.realized_pnl,
        )
        self.session.add(row)
        await self.session.flush()
        trade.id = row.id
        trade.traded_at = row.traded_at
        return trade

    async def list_trades(self, account_id: UUID, limit: int = 100) -> list[Trade]:
        rows = (
            await self.session.execute(
                select(OmsTrade)
                .where(OmsTrade.account_id == account_id)
                .order_by(OmsTrade.id.desc())
                .limit(limit)
            )
        ).scalars().all()
        return [_trade(row) for row in rows]

    async def add_ledger(self, entry: LedgerEntry) -> None:
        self.session.add(
            OmsLedger(
                account_id=entry.account_id,
                trade_date=entry.trade_date,
                type=str(entry.type),
                delta_cash=entry.delta_cash,
                delta_qty=entry.delta_qty,
                balance_after=entry.balance_after,
                ref_id=entry.ref_id,
                note=entry.note,
                dedupe_key=entry.dedupe_key,
            )
        )

    async def get_ledger_by_dedupe(self, dedupe_key: str) -> LedgerEntry | None:
        row = (
            await self.session.execute(
                select(OmsLedger).where(OmsLedger.dedupe_key == dedupe_key)
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        return LedgerEntry(
            id=row.id,
            account_id=row.account_id,
            trade_date=row.trade_date,
            type=LedgerType(row.type),
            delta_cash=row.delta_cash,
            delta_qty=row.delta_qty,
            balance_after=row.balance_after,
            ref_id=row.ref_id,
            note=row.note,
            dedupe_key=row.dedupe_key,
        )

    async def list_ledger(self, account_id: UUID, limit: int = 100) -> list[LedgerEntry]:
        rows = (
            await self.session.execute(
                select(OmsLedger)
                .where(OmsLedger.account_id == account_id)
                .order_by(OmsLedger.id.desc())
                .limit(limit)
            )
        ).scalars().all()
        return [
            LedgerEntry(
                id=row.id,
                account_id=row.account_id,
                trade_date=row.trade_date,
                type=LedgerType(row.type),
                delta_cash=row.delta_cash,
                delta_qty=row.delta_qty,
                balance_after=row.balance_after,
                ref_id=row.ref_id,
                note=row.note,
                dedupe_key=row.dedupe_key,
            )
            for row in rows
        ]

    # ------------------------------------------------------------------ 锁 / T+1

    async def try_lock_account(self, account_id: UUID) -> bool:
        """账户级事务咨询锁：拿不到说明另一笔成交正在记账，本轮跳过、3 秒后再来。"""
        result = await self.session.execute(
            text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, :ns))"),
            {"ns": _LOCK_NS, "key": str(account_id)},
        )
        return bool(result.scalar())

    async def get_roll(self, account_id: UUID, trade_date: date) -> T1Roll | None:
        row = (
            await self.session.execute(
                select(OmsRoll).where(
                    OmsRoll.account_id == account_id, OmsRoll.trade_date == trade_date
                )
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        return T1Roll(
            id=row.id,
            account_id=row.account_id,
            trade_date=row.trade_date,
            status=row.status,
            skip_reason=row.skip_reason,
        )

    async def add_roll(self, roll: T1Roll) -> T1Roll:
        row = OmsRoll(
            account_id=roll.account_id,
            trade_date=roll.trade_date,
            status=roll.status,
            skip_reason=roll.skip_reason,
        )
        self.session.add(row)
        await self.session.flush()
        roll.id = row.id
        return roll

    async def count_trades(
        self,
        account_id: UUID,
        trade_date: date,
        *,
        side: Side | None = None,
        before: datetime | None = None,
    ) -> int:
        start = to_utc(combine_cn(trade_date, time.min))
        end = to_utc(combine_cn(trade_date + timedelta(days=1), time.min))
        stmt = select(func.count(OmsTrade.id)).where(
            OmsTrade.account_id == account_id,
            OmsTrade.traded_at >= start,
            OmsTrade.traded_at < end,
        )
        if side is not None:
            stmt = stmt.where(OmsTrade.side == str(side))
        if before is not None:
            stmt = stmt.where(OmsTrade.traded_at < to_utc(before))
        return int((await self.session.execute(stmt)).scalar() or 0)

    async def count_trades_bulk(
        self, account_ids: list[UUID], trade_date: date
    ) -> dict[UUID, int]:
        """一次按账户分组数当日成交笔数（排行榜快照用，审计 P2-10）：N 次 count_trades → 1 次。

        与 count_trades 同一时间窗（北京自然日），无成交的账户返回 0。
        """
        ids = list(dict.fromkeys(account_ids))
        if not ids:
            return {}
        start = to_utc(combine_cn(trade_date, time.min))
        end = to_utc(combine_cn(trade_date + timedelta(days=1), time.min))
        stmt = (
            select(OmsTrade.account_id, func.count(OmsTrade.id))
            .where(
                OmsTrade.account_id.in_(ids),
                OmsTrade.traded_at >= start,
                OmsTrade.traded_at < end,
            )
            .group_by(OmsTrade.account_id)
        )
        counts = dict((await self.session.execute(stmt)).all())
        return {account_id: int(counts.get(account_id, 0)) for account_id in ids}

    async def buy_qty_by_code(
        self, account_id: UUID, trade_date: date
    ) -> dict[str, int]:
        """当日买入成交数量按证券汇总（T+1 解锁：当天买入的部分不能变可卖）。"""
        start = to_utc(combine_cn(trade_date, time.min))
        end = to_utc(combine_cn(trade_date + timedelta(days=1), time.min))
        rows = (
            await self.session.execute(
                select(OmsTrade.code, func.coalesce(func.sum(OmsTrade.qty), 0))
                .where(
                    OmsTrade.account_id == account_id,
                    OmsTrade.side == str(Side.BUY),
                    OmsTrade.traded_at >= start,
                    OmsTrade.traded_at < end,
                )
                .group_by(OmsTrade.code)
            )
        ).all()
        return {str(code): int(qty or 0) for code, qty in rows}

    async def sum_turnover(self, account_id: UUID, trade_date: date) -> Decimal:
        """当日成交额合计（item 377：`contest.rival_action` 的大额调仓信号）。

        口径 = 该账户在 `trade_date` 当日所有 `oms_trade` 的 `amount` 之和。
        成交额是买卖双方都记，但一个账户单边的日成交额本身就是「今天动得大不大」
        的直观量；无成交返回 0。
        """
        start = to_utc(combine_cn(trade_date, time.min))
        end = to_utc(combine_cn(trade_date + timedelta(days=1), time.min))
        stmt = select(func.coalesce(func.sum(OmsTrade.amount), 0)).where(
            OmsTrade.account_id == account_id,
            OmsTrade.traded_at >= start,
            OmsTrade.traded_at < end,
        )
        value = await self.session.scalar(stmt)
        return Decimal(str(value or 0))

    async def count_orders_since(
        self, account_id: UUID, since: datetime, *, until: datetime | None = None
    ) -> int:
        # 不分状态：submitted/partial/filled/cancelled/expired 都算「已入队」；命中 ix_oms_order_account_submitted
        stmt = select(func.count(OmsOrder.id)).where(
            OmsOrder.account_id == account_id,
            OmsOrder.submitted_at >= to_utc(since),
        )
        if until is not None:
            stmt = stmt.where(OmsOrder.submitted_at < to_utc(until))
        return int((await self.session.execute(stmt)).scalar() or 0)

    # ---- agent 交易规则（片 B）：按 agent 读写，检查路径只读启用中的行 ----

    async def list_rules_by_agent(
        self, agent_id: UUID, *, enabled_only: bool = True
    ) -> list[TradeRule]:
        stmt = select(TradeRuleRow).where(TradeRuleRow.agent_id == agent_id)
        if enabled_only:
            stmt = stmt.where(TradeRuleRow.enabled.is_(True))
        rows = (await self.session.execute(stmt.order_by(TradeRuleRow.id))).scalars().all()
        return [_trade_rule(row) for row in rows]

    async def get_rule(self, rule_id: int) -> TradeRule | None:
        row = await self.session.get(TradeRuleRow, rule_id)
        return _trade_rule(row) if row is not None else None

    async def get_rule_by_agent_type(
        self, agent_id: UUID, rule_type: RuleType | str
    ) -> TradeRule | None:
        stmt = select(TradeRuleRow).where(
            TradeRuleRow.agent_id == agent_id,
            TradeRuleRow.rule_type == str(rule_type),
        )
        row = (await self.session.execute(stmt)).scalars().first()
        return _trade_rule(row) if row is not None else None

    async def add_rule(self, rule: TradeRule) -> TradeRule:
        row = TradeRuleRow(
            agent_id=rule.agent_id,
            rule_type=rule.rule_type.value,
            params=dict(rule.params),
            enabled=rule.enabled,
            source=rule.source,
            note=rule.note,
        )
        self.session.add(row)
        await self.session.flush()
        # created_at 是 server default，读回来给调用方回显（同事务，不需要 commit）
        await self.session.refresh(row)
        return _trade_rule(row)

    async def save_rule(self, rule: TradeRule) -> None:
        if rule.id is None:
            raise NotFound("规则没有 id，无法保存", code="rule.not_found")
        row = await self.session.get(TradeRuleRow, rule.id)
        if row is None:
            raise NotFound(f"规则 {rule.id} 不存在", code="rule.not_found")
        row.params = dict(rule.params)
        row.enabled = rule.enabled
        row.note = rule.note
        await self.session.flush()

    async def delete_rule(self, rule_id: int) -> None:
        await self.session.execute(delete(TradeRuleRow).where(TradeRuleRow.id == rule_id))
        await self.session.flush()

    async def count_agent_orders_since(
        self, agent_id: UUID, since: datetime, *, until: datetime | None = None
    ) -> int:
        # 日频上限按 agent 跨账户计（同 count_orders_since 的「已入队、不分状态」口径）
        stmt = select(func.count(OmsOrder.id)).where(
            OmsOrder.agent_id == agent_id,
            OmsOrder.submitted_at >= to_utc(since),
        )
        if until is not None:
            stmt = stmt.where(OmsOrder.submitted_at < to_utc(until))
        return int((await self.session.execute(stmt)).scalar() or 0)

    async def agent_autoexec_enabled(self, agent_id: UUID) -> bool | None:
        # 自动执行总开关（item 136）：只读 identity.agent 的一列，不绕过仓储直接摸表
        return (
            await self.session.execute(
                select(AgentRow.autoexec_enabled).where(AgentRow.id == agent_id)
            )
        ).scalar_one_or_none()

    async def agent_access_block_reason(self, agent_id: UUID) -> str | None:
        # 停用/软删闸（撮合与保护 trigger 用）：只读 identity.agent 两列，不 import
        # 对方应用/仓储。行不存在按 deleted 处理（fail-closed，理由见 port 文档）。
        row = (
            await self.session.execute(
                select(AgentRow.status, AgentRow.deleted_at).where(
                    AgentRow.id == agent_id
                )
            )
        ).first()
        if row is None:
            return "agent.deleted"
        status, deleted_at = row
        if deleted_at is not None:
            return "agent.deleted"
        if status == AgentStatus.DISABLED.value:
            return "agent.disabled"
        return None

    async def agent_role_gate(self, agent_id: UUID) -> RoleTradingGate | None:
        # 角色闸门（item 111 / S2）：identity.agent.role 存的是角色名，再按名查 role 表。
        # 只读、只取需要的列。
        #   - agent 不存在 → None（下单路径随后会因没有账户绑定而拒，不必另造错误）；
        #   - **agent 在、角色名对不上 → fail-closed 拒单**（D4）：角色被删/改名没回写
        #     时，旧实现返回 None 等于「无闸门直接放行」，一个禁交易角色被删掉后
        #     agent 反而能开仓——权限只能越收越紧，查不到授权就当作没有授权。
        agent = (
            await self.session.execute(
                select(AgentRow.role, AgentRow.capabilities_override).where(
                    AgentRow.id == agent_id
                )
            )
        ).mappings().first()
        if agent is None:
            return None
        role_name = str(agent["role"])
        row = (
            await self.session.execute(
                select(
                    _ROLE_TABLE.c.name,
                    _ROLE_TABLE.c.kind,
                    _ROLE_TABLE.c.trading_enabled,
                    _ROLE_TABLE.c.capabilities,
                ).where(_ROLE_TABLE.c.name == role_name)
            )
        ).mappings().first()
        if row is None:
            raise Forbidden(
                f"agent 引用的角色「{role_name}」不存在，不能开仓；请联系 owner 在"
                "「我的 Agent」里重新指定角色（平仓与撤单不受限）",
                code="role.not_found",
                detail={"agent_id": str(agent_id), "role": role_name},
            )
        caps = row["capabilities"] if isinstance(row["capabilities"], list) else ["*"]
        override = agent["capabilities_override"]
        enabled = row["trading_enabled"]
        return RoleTradingGate(
            role=str(row["name"]),
            kind=str(row["kind"] or "trading"),
            # NULL（迁移前的老行）按 True：闸门是新增约束，不能把「字段还没写」当「禁交易」
            trading_enabled=True if enabled is None else bool(enabled),
            # agent 级覆盖优先（item 274 片5）：同一份能力口径，下单闸门与 tools/list 不能分叉。
            capabilities=effective_capabilities(
                caps, override if isinstance(override, list) else None
            ),
        )

    async def agent_playbook_key(self, agent_id: UUID) -> str | None:
        # 打法白名单闸门（item 275 / S2）：agent.playbook_id → strategy.playbook.key。
        # 只读投影，不 import 对方 ORM、不建 FK；agent 不存在 / 没绑主打法 / 打法行已删
        # → None（fail-closed 与否由 AccountRules.allowed_playbooks 是否非空决定）。
        row = (
            await self.session.execute(
                select(_PLAYBOOK_TABLE.c.key)
                .select_from(AgentRow.__table__.join(
                    _PLAYBOOK_TABLE, _PLAYBOOK_TABLE.c.id == AgentRow.playbook_id
                ))
                .where(AgentRow.id == agent_id)
            )
        ).first()
        if row is None:
            return None
        key = row[0]
        return str(key) if key else None

    async def playbook_key_by_id(self, playbook_id: int) -> str | None:
        # 账户主打法（D2）：capital_account.playbook_id → strategy.playbook.key。
        # 打法行已删 → None，调用方按「取不到 key」处理（白名单非空时 fail-closed）。
        row = (
            await self.session.execute(
                select(_PLAYBOOK_TABLE.c.key).where(_PLAYBOOK_TABLE.c.id == playbook_id)
            )
        ).first()
        if row is None:
            return None
        key = row[0]
        return str(key) if key else None

    async def playbook_id_by_key(self, key: str) -> int | None:
        # 绑定入口用：白名单存 key，账户列存 id；调用方先解析再交给领域校验。
        row = (
            await self.session.execute(
                select(_PLAYBOOK_TABLE.c.id).where(_PLAYBOOK_TABLE.c.key == key)
            )
        ).first()
        return int(row[0]) if row is not None else None

    # ------------------------------------------------------------------ 熔断

    async def add_breaker(self, breaker: Breaker) -> Breaker:
        # 唯一约束 (account_id, kind, day)：并发置位时后到者读到既有行即可（幂等）
        existing = await self.get_breaker(breaker.account_id, breaker.day, breaker.kind)
        if existing is not None:
            return existing
        row = RiskBreaker(
            kind=str(breaker.kind),
            account_id=breaker.account_id,
            principal_id=breaker.principal_id,
            agent_id=breaker.agent_id,
            day=breaker.day,
            status=str(breaker.status),
            loss_pct=breaker.loss_pct,
            limit_pct=breaker.limit_pct,
            equity=breaker.equity,
            day_start_equity=breaker.day_start_equity,
            note=breaker.note,
            rule=breaker.rule,
            triggered_at=breaker.triggered_at or now_utc(),
        )
        self.session.add(row)
        await self.session.flush()
        return _breaker(row)

    async def get_breaker(
        self, account_id: UUID, day: date, kind: BreakerKind = BreakerKind.DAILY_LOSS
    ) -> Breaker | None:
        row = (
            await self.session.execute(
                select(RiskBreaker).where(
                    RiskBreaker.account_id == account_id,
                    RiskBreaker.day == day,
                    RiskBreaker.kind == str(kind),
                )
            )
        ).scalar_one_or_none()
        return _breaker(row) if row is not None else None

    async def list_breakers(
        self,
        *,
        status: BreakerStatus | None = BreakerStatus.ACTIVE,
        limit: int = 100,
        account_ids: set[UUID] | None = None,
    ) -> list[Breaker]:
        stmt = select(RiskBreaker).order_by(RiskBreaker.id.desc()).limit(limit)
        if status is not None:
            stmt = stmt.where(RiskBreaker.status == str(status))
        if account_ids is not None:
            stmt = stmt.where(RiskBreaker.account_id.in_(account_ids))
        rows = (await self.session.execute(stmt)).scalars().all()
        return [_breaker(row) for row in rows]

    async def clear_breaker(
        self, breaker_id: int, *, by: str, now: datetime, note: str = ""
    ) -> Breaker:
        row = (
            await self.session.execute(
                select(RiskBreaker).where(RiskBreaker.id == breaker_id).with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            raise NotFound(f"熔断记录 {breaker_id} 不存在", code="risk.breaker.not_found")
        if row.status != str(BreakerStatus.ACTIVE):
            return _breaker(row)  # 已解除，幂等返回
        row.status = str(BreakerStatus.CLEARED)
        row.cleared_at = now_utc()
        row.cleared_by = by
        if note:
            row.note = f"{row.note} | {note}" if row.note else note
        await self.session.flush()
        return _breaker(row)

    # ---------------------------------------------------- 全局紧急停止（kill_switch）

    async def get_kill_switch(self) -> KillSwitch:
        row = (
            await self.session.execute(
                select(ConfigEntry).where(
                    ConfigEntry.key == KEY_KILL_SWITCH, ConfigEntry.scope == SCOPE_GLOBAL
                )
            )
        ).scalar_one_or_none()
        return from_value(row.value if row is not None else None)

    async def set_kill_switch(
        self, switch: KillSwitch, *, by: str, now: datetime
    ) -> KillSwitch:
        value = to_value(switch)
        stmt = (
            pg_insert(ConfigEntry)
            .values(
                key=KEY_KILL_SWITCH,
                scope=SCOPE_GLOBAL,
                value=value,
                value_type="bool",
                description="全局紧急停止：置位后一切新委托被拒，人工解除",
                updated_by=by,
                updated_at=to_utc(now),
            )
            .on_conflict_do_update(
                index_elements=[ConfigEntry.key, ConfigEntry.scope],
                set_={
                    "value": value,
                    "updated_by": by,
                    "updated_at": to_utc(now),
                },
            )
            .returning(ConfigEntry)
        )
        row = (await self.session.execute(stmt)).scalar_one()
        return from_value(row.value)

    # ------------------------------------------------------------------ 审计

    async def add_audit(self, record: AuditRecord) -> None:
        from app.shared.infra.models import AuditLog

        self.session.add(
            AuditLog(
                actor_type=record.actor_type,
                actor_id=record.actor_id,
                action=record.action,
                subject_type=record.subject_type,
                subject_id=record.subject_id,
                trace_id=record.trace_id,
                result=record.result,
                detail=record.detail,
            )
        )

    # ------------------------------------------------------------- 用户本金池

    async def ensure_user_capital(
        self, principal_id: UUID, *, total, available
    ) -> None:
        # 并发首访：唯一索引 + ON CONFLICT DO NOTHING，只有一个事务会真正插入
        stmt = (
            pg_insert(UserCapitalRow)
            .values(
                principal_id=principal_id,
                total_capital=total,
                available_capital=available,
            )
            .on_conflict_do_nothing(index_elements=["principal_id"])
        )
        await self.session.execute(stmt)

    async def get_user_capital(
        self, principal_id: UUID, *, for_update: bool = False
    ) -> UserCapitalPool | None:
        stmt = select(UserCapitalRow).where(UserCapitalRow.principal_id == principal_id)
        if for_update:
            stmt = stmt.with_for_update()
        row = (await self.session.execute(stmt)).scalar_one_or_none()
        return _user_capital(row) if row else None

    async def save_user_capital(self, pool: UserCapitalPool) -> None:
        row = await self.session.get(UserCapitalRow, pool.id)
        if row is None:
            raise LookupError(f"用户本金池不存在: {pool.principal_id}")
        row.total_capital = pool.total_capital
        row.available_capital = pool.available_capital

    async def add_capital_transfer(
        self, record: CapitalTransferRecord
    ) -> CapitalTransferRecord:
        row = CapitalTransferRow(
            principal_id=record.principal_id,
            account_id=record.account_id,
            kind=str(record.kind),
            amount=record.amount,
            pool_balance_after=record.pool_balance_after,
            account_balance_after=record.account_balance_after,
            note=record.note,
            operator=record.operator,
            dedupe_key=record.dedupe_key,
        )
        self.session.add(row)
        await self.session.flush()
        await self.session.refresh(row)
        return _capital_transfer(row)

    async def get_capital_transfer_by_dedupe(
        self, dedupe_key: str
    ) -> CapitalTransferRecord | None:
        row = (
            await self.session.execute(
                select(CapitalTransferRow).where(
                    CapitalTransferRow.dedupe_key == dedupe_key
                )
            )
        ).scalar_one_or_none()
        return _capital_transfer(row) if row else None

    async def list_capital_transfers_by_dedupe_prefix(
        self, principal_id: UUID, prefixes: list[str]
    ) -> list[CapitalTransferRecord]:
        """按去重键前缀取本金池流水（报名费净额判定用，item 87 P1-06）。

        匹配 `dedupe_key` 恰等于某个前缀，或以 `前缀:` 开头（代际键
        `{业务键}:charge:{n}` / `{业务键}:refund:{n}`）；前缀里的 `%` / `_`
        按字面量处理，不当通配符。按 id 升序返回，调用方据此算净额与下一代键。
        """
        if not prefixes:
            return []
        matches = []
        for prefix in prefixes:
            matches.append(CapitalTransferRow.dedupe_key == prefix)
            matches.append(
                CapitalTransferRow.dedupe_key.startswith(prefix + ":", autoescape=True)
            )
        rows = (
            await self.session.execute(
                select(CapitalTransferRow)
                .where(
                    CapitalTransferRow.principal_id == principal_id,
                    or_(*matches),
                )
                .order_by(CapitalTransferRow.id)
            )
        ).scalars().all()
        return [_capital_transfer(row) for row in rows]

    async def sum_entry_fee_totals(self, contest_id: int) -> tuple[Decimal, Decimal]:
        """某赛事的报名费流水合计 `(fees_charged, fees_refunded)`（PR #312 评审 P2-1）。

        汇总 dedupe_key 以 `contest:{id}:entry:` 开头的 fee / refund 流水（新代际键
        `...:entry:{agent}:charge|refund:{n}` 与旧式 `...:entry:refund:{agent}` 都覆盖）；
        归档退回本金池的 refund 走 `capital:*` 键，不计入。结算前用它校验奖金池与实收净额
        是否一致。
        """
        prefix = f"contest:{contest_id}:entry:"
        rows = (
            await self.session.execute(
                select(CapitalTransferRow.kind, CapitalTransferRow.amount).where(
                    CapitalTransferRow.dedupe_key.startswith(prefix, autoescape=True),
                    CapitalTransferRow.kind.in_(
                        (CapitalTransferKind.FEE.value, CapitalTransferKind.REFUND.value)
                    ),
                )
            )
        ).all()
        charged = sum(
            (row.amount for row in rows if row.kind == CapitalTransferKind.FEE.value),
            Decimal("0.00"),
        )
        refunded = sum(
            (row.amount for row in rows if row.kind == CapitalTransferKind.REFUND.value),
            Decimal("0.00"),
        )
        return charged, refunded

    async def list_capital_transfers(
        self, principal_id: UUID, *, limit: int = 50
    ) -> list[CapitalTransferRecord]:
        rows = (
            await self.session.execute(
                select(CapitalTransferRow)
                .where(CapitalTransferRow.principal_id == principal_id)
                .order_by(CapitalTransferRow.id.desc())
                .limit(limit)
            )
        ).scalars().all()
        return [_capital_transfer(row) for row in rows]

    async def sum_capital_transfers(
        self, principal_id: UUID, *, kind: str, since: datetime
    ) -> Decimal:
        value = (
            await self.session.execute(
                select(func.coalesce(func.sum(CapitalTransferRow.amount), 0)).where(
                    CapitalTransferRow.principal_id == principal_id,
                    CapitalTransferRow.kind == str(kind),
                    CapitalTransferRow.created_at >= since,
                )
            )
        ).scalar_one()
        return money(Decimal(str(value)))

    async def resolve_user_principal(self, principal_id: UUID) -> UUID | None:
        principal = await self.session.get(Principal, principal_id)
        if principal is None:
            return None
        if principal.kind == "user":
            return principal_id
        if principal.kind != "agent":
            return None
        # agent.owner_user_id 指向 user_account.id（不是 principal_id），再转一次
        return (
            await self.session.execute(
                select(UserAccount.principal_id)
                .join(AgentRow, AgentRow.owner_user_id == UserAccount.id)
                .where(AgentRow.principal_id == principal_id)
            )
        ).scalar_one_or_none()

    async def _owned_principals(self, principal_id: UUID) -> set[UUID]:
        """用户本金 principal + 其名下 agent 的 principal。

        不过滤 `deleted_at`：软删 agent 的现金账户仍属于用户、仍在 `/my/accounts`
        可见可操作，也就仍占「最多 5 个个人账户」的名额。若要释放名额，得先
        归档/删除账户，而不是靠删 agent 绕过配额。
        """
        principals = {principal_id}
        user_ids = (
            await self.session.execute(
                select(UserAccount.id).where(UserAccount.principal_id == principal_id)
            )
        ).scalars().all()
        if user_ids:
            agent_principals = (
                await self.session.execute(
                    select(AgentRow.principal_id).where(
                        AgentRow.owner_user_id.in_(user_ids)
                    )
                )
            ).scalars().all()
            principals.update(agent_principals)
        return principals

    async def count_active_personal_accounts(self, principal_id: UUID) -> int:
        principals = await self._owned_principals(principal_id)
        return (
            await self.session.execute(
                select(func.count())
                .select_from(CapitalAccount)
                .where(
                    CapitalAccount.principal_id.in_(principals),
                    CapitalAccount.archived_at.is_(None),
                    CapitalAccount.source == "personal",
                )
            )
        ).scalar_one()

    async def sum_unarchived_initial_capital(self, owner_principal: UUID) -> Decimal:
        principals = await self._owned_principals(owner_principal)
        total = (
            await self.session.execute(
                select(
                    func.coalesce(func.sum(CapitalAccount.initial_capital), Decimal(0))
                ).where(
                    CapitalAccount.principal_id.in_(principals),
                    CapitalAccount.archived_at.is_(None),
                )
            )
        ).scalar_one()
        return Decimal(total or 0)

    async def list_user_capitals(self, search: str = "") -> list[CapitalPoolRow]:
        stmt = (
            select(UserCapitalRow, Principal.display_name)
            .join(Principal, Principal.id == UserCapitalRow.principal_id)
            .order_by(UserCapitalRow.id)
        )
        keyword = search.strip()
        if keyword:
            stmt = stmt.where(Principal.display_name.ilike(f"%{keyword}%"))
        rows = (await self.session.execute(stmt)).all()
        if not rows:
            return []

        # 归属：用户 principal 本人 + owner_user_id 指向该用户的 agent principal
        principal_ids = [row.UserCapital.principal_id for row in rows]
        user_rows = (
            await self.session.execute(
                select(UserAccount.id, UserAccount.principal_id).where(
                    UserAccount.principal_id.in_(principal_ids)
                )
            )
        ).all()
        user_id_to_principal = {uid: pid for uid, pid in user_rows}
        agents_of: dict[UUID, list[UUID]] = {pid: [] for pid in principal_ids}
        if user_id_to_principal:
            agent_rows = (
                await self.session.execute(
                    select(AgentRow.owner_user_id, AgentRow.principal_id).where(
                        AgentRow.owner_user_id.in_(user_id_to_principal)
                    )
                )
            ).all()
            for owner_user_id, agent_principal in agent_rows:
                owner_principal = user_id_to_principal.get(owner_user_id)
                if owner_principal is not None:
                    agents_of[owner_principal].append(agent_principal)

        owned = set(principal_ids)
        for agent_principals in agents_of.values():
            owned.update(agent_principals)
        counts = dict(
            (
                await self.session.execute(
                    select(CapitalAccount.principal_id, func.count())
                    .where(
                        CapitalAccount.principal_id.in_(owned),
                        CapitalAccount.archived_at.is_(None),
                        CapitalAccount.source == "personal",
                    )
                    .group_by(CapitalAccount.principal_id)
                )
            ).all()
        )

        return [
            CapitalPoolRow(
                principal_id=pool.principal_id,
                display_name=display_name,
                total_capital=pool.total_capital,
                available_capital=pool.available_capital,
                active_accounts=counts.get(pool.principal_id, 0)
                + sum(counts.get(pid, 0) for pid in agents_of[pool.principal_id]),
            )
            for pool, display_name in rows
        ]

    # ------------------------------------------------------- 日权益快照

    async def sum_ledger_flow(self, account_id: UUID, *, after: date, upto: date) -> Decimal:
        """`(after, upto]` 的净出入金；`delta_cash` 自带符号，这里只筛选求和。"""
        total = (
            await self.session.execute(
                select(func.coalesce(func.sum(OmsLedger.delta_cash), 0)).where(
                    OmsLedger.account_id == account_id,
                    OmsLedger.type.in_(tuple(FLOW_LEDGER_TYPES)),
                    OmsLedger.trade_date > after,
                    OmsLedger.trade_date <= upto,
                )
            )
        ).scalar_one()
        return money(total or 0)

    async def save_equity_daily(self, row: EquityDaily) -> None:
        """幂等落一行：唯一约束冲突时只覆盖三列（重跑同一天不新增）。"""
        await self.session.execute(
            pg_insert(AccountEquityDaily)
            .values(
                account_id=row.account_id,
                trade_date=row.trade_date,
                equity_close=row.equity_close,
                cash_close=row.cash_close,
                net_flow=row.net_flow,
            )
            .on_conflict_do_update(
                constraint="uq_account_equity_daily_account_date",
                set_={
                    "equity_close": row.equity_close,
                    "cash_close": row.cash_close,
                    "net_flow": row.net_flow,
                    "updated_at": func.now(),
                },
            )
        )

    # ------------------------------------------------------------------ 事务

    async def emit(self, event: NewEvent) -> bool:
        """在成交事务里投事件（不 commit，由调用方收口）。

        带上 `audience`：成交/拒单这类 `trading.*` 事件只投给绑定该账户的 agent，
        别的 agent 不会被一笔与自己无关的成交唤醒（2026-11-23 事故）。
        """
        receipt = await PublishEvent(
            SqlEventStore(self.session), audience=SqlAccountAudience(self.session)
        ).execute(event, commit=False)
        return receipt.created

    async def commit(self) -> None:
        await self.session.commit()

    async def rollback(self) -> None:
        await self.session.rollback()

    async def flush(self) -> None:
        # 会话是 autoflush=False：批量改写状态后需要显式 flush，
        # 否则同事务里的下一次 SELECT 仍读到旧状态（见 cancel_account_protections）。
        await self.session.flush()


@asynccontextmanager
async def trading_repo_scope() -> AsyncIterator[SqlTradingRepository]:
    """一个独立事务的仓储（matcher 每单一个、API 每请求一个）。"""
    async with session_scope() as session:
        yield SqlTradingRepository(session)
