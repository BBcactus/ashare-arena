"""策略模拟盘执行守卫（item 641 S3，`docs/design/intraday-strategy-execution.md` §6.7）。

窄集成，与 635 `trial_budget_guard` 同型：只对带 `strategy_version_id` 归属的订单/成交
追加「版本 active + 账户开关未启用」闸门与策略口径成交归因，**不改账务、不改撮合、
不改既有风控**。

- 下单前置（`authorize_order`，经 `place_order` 的 `_authorize_strategy` 调）：
  BUY 需版本 `active`、规则未退役、账户开关未启用、归属列齐全；SELL 一律放行
  （退出/保护腿，停用后仍须能平仓）。
- 成交前守卫（`allow_buy_settlement`，经 `SqlTradingRepository.allow_strategy_fill` 调）：
  版本非 `active`/缺失/开关启用 → 同事务撤剩余量 + 记 `fill_rejected` gap + 返回 False
  （fail-closed，撮合直接 return 不落成交）。
- 成交归因（`allocate_trade`，经 `attribute_strategy_trade` 调）：按 `trade_id` 幂等写
  `strategy_fill` 并移动平均更新 `strategy_position`。
- 停用撤单（`cancel_open_buy_orders`）：复用 `cancel_order_locked`，只撤该版本未成交 BUY，
  不触碰 SELL / 保护腿。

本模块**不 commit**：事务边界由 `place_order` / `settle_fills` / runner 各短事务决定。
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.shared.kernel.errors import Conflict, InvalidArgument
from app.strategy.domain.counterfactual import CN_TZ
from app.strategy.domain.rule_execution import (
    GUARD_UNAVAILABLE_CODE,
    apply_fill_to_position,
)
from app.strategy.domain.rule_gate import truncate_skip_sample
from app.strategy.infrastructure.models import (
    StrategyAccountSwitchRow,
    StrategyFillRow,
    StrategyPositionRow,
    StrategyRuleRow,
    StrategyRuleVersionRow,
)
from app.strategy.infrastructure.rule_repository import SqlRuleRepository
from app.trading.application.orders import cancel_order_locked
from app.trading.domain.models import Account, Order, OrderStatus, Position, Trade
from app.trading.infrastructure.sql_repository import SqlTradingRepository

logger = logging.getLogger(__name__)

ZERO = Decimal("0.00")
_CN_OPEN_STATUSES = (OrderStatus.SUBMITTED, OrderStatus.PARTIAL)


def _cn_day(now: Any) -> Any:
    return (
        now.astimezone(CN_TZ) if now.tzinfo is not None else now.replace(tzinfo=CN_TZ)
    ).date()


def _dec(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if value is None:
        return Decimal(0)
    return Decimal(str(value))


class SqlStrategyExecutionGuard:
    """策略执行窄守卫（下单/成交/归因/停用撤单）；只写策略归属表，不碰账务。"""

    def __init__(
        self, session: AsyncSession, *, protection_enabled: bool | None = None
    ) -> None:
        self._session = session
        self._protection_enabled = protection_enabled

    def _protection_flag(self, override: bool | None) -> bool:
        if override is not None:
            return bool(override)
        if self._protection_enabled is not None:
            return bool(self._protection_enabled)
        return bool(get_settings().protection_enabled)

    # ------------------------------------------------------------------ 版本状态

    async def _version_row(
        self,
        version_id: int,
        *,
        for_update: bool = False,
        for_share: bool = False,
    ) -> StrategyRuleVersionRow | None:
        stmt = select(StrategyRuleVersionRow).where(
            StrategyRuleVersionRow.id == version_id
        )
        if for_update:
            stmt = stmt.with_for_update()
        elif for_share:
            stmt = stmt.with_for_update(read=True)
        stmt = stmt.execution_options(populate_existing=True)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def _rule_row(
        self, rule_id: int, *, for_update: bool = False, for_share: bool = False
    ) -> StrategyRuleRow | None:
        stmt = select(StrategyRuleRow).where(StrategyRuleRow.id == rule_id)
        if for_update:
            stmt = stmt.with_for_update()
        elif for_share:
            stmt = stmt.with_for_update(read=True)
        stmt = stmt.execution_options(populate_existing=True)
        row = (await self._session.execute(stmt)).scalar_one_or_none()
        if row is not None:
            return row
        return await self._session.get(StrategyRuleRow, rule_id)

    async def _switch_enabled(
        self, account_id: UUID, *, for_share: bool = False
    ) -> bool:
        stmt = select(StrategyAccountSwitchRow.enabled).where(
            StrategyAccountSwitchRow.account_id == account_id
        )
        if for_share:
            stmt = stmt.with_for_update(read=True)
        stmt = stmt.execution_options(populate_existing=True)
        value = (await self._session.execute(stmt)).scalar_one_or_none()
        return bool(value)

    async def _version_state(
        self, version_id: int
    ) -> tuple[StrategyRuleVersionRow | None, StrategyRuleRow | None, str]:
        """返回 (version, rule, state)；state ∈ active/missing/retired/account_switch/<status>。

        行锁（与 `SqlRuleRepository` 生命周期写一致）：先锁规则行再锁版本行（FOR SHARE，
        阻止并发的镜像更新/状态迁移），最后对账户开关行加 FOR SHARE。若 `auto_stop`/
        `pause`/`retire` 先持有版本行排他锁，本查询等待其提交后按提交后的终态判定
        （fail-closed）；若本结算先持锁，则状态变更等待结算提交后再撤剩余未成交 BUY。
        """
        row = await self._version_row(version_id)
        if row is None:
            return None, None, "missing"
        rule = await self._rule_row(row.rule_id, for_share=True)
        # 规则行锁等待期间版本状态可能已被同规则写事务改写：锁后再读一次版本
        row = await self._version_row(version_id, for_share=True)
        if row is None:
            return None, None, "missing"
        if rule is None or rule.status == "retired":
            return row, rule, "retired"
        # §5.5：账户策略开关启用后一律 fail-closed（含人工暂停 drain-only 的在途 BUY）——
        # 必须在版本状态判断之前检查，否则 paused 会绕过开关仍放行成交。
        if await self._switch_enabled(rule.account_id, for_share=True):
            return row, rule, "account_switch"
        if row.status != "active":
            return row, rule, str(row.status)
        return row, rule, "active"

    # ------------------------------------------------------------------ 下单前置

    async def authorize_order(
        self,
        *,
        account_id: UUID,
        agent_id: UUID | None,
        side: Any,
        code: str,
        strategy_rule_id: int | None,
        strategy_version_id: int | None,
        strategy_signal_id: int | None,
        now: Any,
        account: Account | None = None,
    ) -> dict[str, Any]:
        """策略归属校验（在 `_authorize_trial` 之后）：SELL 一律放行，BUY 需 active。"""
        if (
            strategy_rule_id is None
            and strategy_version_id is None
            and strategy_signal_id is None
        ):
            return {
                "strategy_rule_id": None,
                "strategy_version_id": None,
                "strategy_signal_id": None,
            }
        if (
            strategy_rule_id is None
            or strategy_version_id is None
            or strategy_signal_id is None
        ):
            raise InvalidArgument(
                "策略订单归属字段不完整（strategy_rule_id/strategy_version_id/strategy_signal_id 需同时提供）",
                code=GUARD_UNAVAILABLE_CODE,
                detail={
                    "strategy_rule_id": strategy_rule_id,
                    "strategy_version_id": strategy_version_id,
                    "strategy_signal_id": strategy_signal_id,
                },
            )
        attribution = {
            "strategy_rule_id": int(strategy_rule_id),
            "strategy_version_id": int(strategy_version_id),
            "strategy_signal_id": int(strategy_signal_id),
        }
        side_value = str(getattr(side, "value", side)).lower()
        if side_value != "buy":
            # §6.7：SELL（条件退出/保护腿）在守卫一律放行，停用后仍可平仓
            return attribution
        row, rule, state = await self._version_state(int(strategy_version_id))
        if row is None:
            raise Conflict(
                f"策略版本 {strategy_version_id} 不存在，不能下买单",
                code="strategy.version_inactive",
                detail={"strategy_version_id": strategy_version_id, "status": "missing"},
            )
        if rule is None or rule.account_id != account_id or row.rule_id != int(strategy_rule_id):
            raise InvalidArgument(
                "策略订单归属与账户/版本不一致，不能下买单",
                code="strategy.version_inactive",
                detail={
                    "strategy_version_id": strategy_version_id,
                    "strategy_rule_id": strategy_rule_id,
                    "account_id": str(account_id),
                },
            )
        if state != "active":
            code_value = (
                "strategy.account_switch_enabled"
                if state == "account_switch"
                else "strategy.version_inactive"
            )
            raise Conflict(
                f"策略版本当前状态为 {state}，不接受新买单",
                code=code_value,
                detail={
                    "strategy_version_id": strategy_version_id,
                    "status": state,
                    "account_id": str(account_id),
                },
            )
        return attribution

    # ------------------------------------------------------------------ 成交前守卫

    async def allow_buy_settlement(
        self,
        *,
        repo: Any = None,
        order: Order,
        account: Account,
        position: Position | None = None,
        now: Any,
        protection_enabled: bool | None = None,
    ) -> bool:
        """撮合写入成交前检查：版本 active 且账户开关未启用才放行（else 撤单不成交）。"""
        version_id = order.strategy_version_id
        if version_id is None:
            return True
        row, rule, state = await self._version_state(int(version_id))
        if (
            state in {"active", "paused"}
            and row is not None
            and rule is not None
            and rule.account_id == order.account_id
        ):
            # §5.6：人工暂停是 drain-only，已在途的买单仍允许成交；自动停用/退役等一律 fail-closed。
            return True
        # fail-closed：非 active/缺失/归属漂移/开关启用 → 同事务撤单 + fill_rejected gap
        cancel_error: str | None = None
        try:
            await self.cancel_open_buy_orders(
                account_id=order.account_id,
                strategy_version_id=int(version_id),
                now=now,
                reason=f"strategy_fill_rejected:{state}",
                protection_enabled=protection_enabled,
                account=account,
                prefer_order=order,
            )
        except Exception as exc:  # noqa: BLE001 - 失败仍必须拒成交，记日志
            cancel_error = f"{type(exc).__name__}: {exc}"
            logger.warning(
                "strategy.fill_rejected_cancel_failed version_id=%s order_id=%s error=%s",
                version_id,
                order.id,
                cancel_error,
            )
        if row is not None:
            try:
                rule_repo = SqlRuleRepository(self._session)
                await rule_repo.add_skip_stat(
                    version_id=row.id,
                    trade_date=_cn_day(now),
                    reason="fill_rejected",
                    count=1,
                    first_at=now,
                    last_at=now,
                    sample=truncate_skip_sample(
                        {
                            "order_id": order.id,
                            "code": order.code,
                            "version_status": state,
                            "cancel_error": cancel_error,
                        }
                    ),
                    now=now,
                )
            except Exception:
                logger.exception(
                    "strategy.fill_rejected_gap_failed version_id=%s order_id=%s",
                    version_id,
                    order.id,
                )
        logger.warning(
            "strategy.fill_rejected version_id=%s order_id=%s code=%s status=%s",
            version_id,
            order.id,
            order.code,
            state,
        )
        return False

    # ------------------------------------------------------------------ 成交归属

    async def allocate_trade(
        self, *, order: Order, trade: Trade, now: Any
    ) -> Decimal | None:
        """写 `strategy_fill` 并移动平均更新 `strategy_position`（按 `trade_id` 幂等）。"""
        version_id = order.strategy_version_id
        if version_id is None:
            return None
        trade_id = int(trade.id or 0)
        if trade_id <= 0:
            return None
        qty = int(trade.qty)
        if qty <= 0:
            return None
        existing = (
            await self._session.execute(
                select(StrategyFillRow.id)
                .where(StrategyFillRow.trade_id == trade_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if existing is not None:
            return None
        version = await self._version_row(int(version_id))
        rule_id = (
            order.strategy_rule_id
            if order.strategy_rule_id is not None
            else (version.rule_id if version is not None else None)
        )
        if rule_id is None:
            return None
        side = str(getattr(trade.side, "value", trade.side)).lower()
        price = Decimal(trade.price)
        amount = _dec(trade.amount)
        fee = _dec(trade.fee.total) if trade.fee is not None else ZERO
        traded_at = trade.traded_at or now
        trade_date = _cn_day(traded_at)
        code = order.code or trade.code
        # 先确保持仓行存在，再行锁读取（同事务内幂等）
        await self._session.execute(
            pg_insert(StrategyPositionRow)
            .values(
                version_id=int(version_id),
                rule_id=int(rule_id),
                account_id=order.account_id,
                code=code,
                qty=0,
                avg_cost=Decimal(0),
                updated_at=now,
            )
            .on_conflict_do_nothing(
                index_elements=[StrategyPositionRow.version_id, StrategyPositionRow.code]
            )
        )
        pos = (
            await self._session.execute(
                select(StrategyPositionRow)
                .where(
                    StrategyPositionRow.version_id == int(version_id),
                    StrategyPositionRow.code == code,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        result = apply_fill_to_position(
            qty=int(pos.qty),
            avg_cost=_dec(pos.avg_cost),
            side=side,
            fill_qty=qty,
            amount=amount,
            fee=fee,
        )
        insert_stmt = (
            pg_insert(StrategyFillRow)
            .values(
                trade_id=trade_id,
                order_id=int(order.id or trade.order_id or 0),
                rule_id=int(rule_id),
                version_id=int(version_id),
                signal_id=order.strategy_signal_id,
                account_id=order.account_id,
                code=code,
                side="buy" if side == "buy" else "sell",
                qty=qty,
                price=price,
                amount=amount,
                fee=fee,
                realized_pnl=result.realized_pnl,
                trade_date=trade_date,
                traded_at=traded_at,
                created_at=now,
            )
            .on_conflict_do_nothing(index_elements=[StrategyFillRow.trade_id])
            .returning(StrategyFillRow.id)
        )
        inserted = (await self._session.execute(insert_stmt)).scalar_one_or_none()
        if inserted is None:
            # 并发/重放已归因：不重复改持仓
            return None
        pos.qty = result.qty
        pos.avg_cost = result.avg_cost
        pos.last_trade_at = traded_at
        pos.updated_at = now
        await self._session.flush()
        return result.realized_pnl

    # ------------------------------------------------------------------ 停用/开关撤单

    async def cancel_open_buy_orders(
        self,
        *,
        account_id: UUID,
        strategy_version_id: int,
        now: Any,
        reason: str,
        protection_enabled: bool | None = None,
        account: Account | None = None,
        prefer_order: Order | None = None,
    ) -> list[int]:
        """撤销该策略版本剩余未成交买单并释放冻结（同事务，复用既有撤单账务）。

        不触碰卖单/保护腿（卖出允许平仓）。
        """
        trading_repo = SqlTradingRepository(self._session, strategy_guard=self)
        if not await trading_repo.try_lock_account(account_id):
            raise Conflict("账户正在记账，稍后重试", code="account.busy")
        account_obj = account
        if account_obj is None:
            account_obj = await trading_repo.get_account_for_update(account_id)
        if account_obj is None:
            return []
        open_orders = await trading_repo.list_open_strategy_buy_orders(
            account_id, strategy_version_id
        )
        if not open_orders:
            return []
        cancelled: list[int] = []
        protection_on = self._protection_flag(protection_enabled)
        for candidate in open_orders:
            order_id = candidate.id
            if order_id is None:
                continue
            fresh = await trading_repo.get_order_for_update(order_id)
            if fresh is None or fresh.strategy_version_id != strategy_version_id:
                continue
            target = (
                prefer_order
                if prefer_order is not None and prefer_order.id == order_id
                else fresh
            )
            if target.status not in _CN_OPEN_STATUSES or target.remaining_qty <= 0:
                continue
            await cancel_order_locked(
                trading_repo,
                target,
                account_obj,
                now=now,
                row_reason=reason,
                event_reason=reason,
                protection_enabled=protection_on,
                save_account_row=False,
            )
            cancelled.append(order_id)
            if (
                prefer_order is not None
                and prefer_order.id == order_id
                and target is not prefer_order
            ):
                prefer_order.status = target.status
                prefer_order.cancelled_at = target.cancelled_at
                prefer_order.reason = target.reason
        if cancelled:
            await trading_repo.save_account(account_obj)
        return cancelled

    async def cancel_account_open_buy_orders(
        self,
        *,
        account_id: UUID,
        now: Any,
        reason: str,
        protection_enabled: bool | None = None,
        account: Account | None = None,
    ) -> list[int]:
        """撤销该账户下**所有**未成交策略 BUY（含 paused/standby/auto_stopped 版本，§5.5 第 3 层）。

        账户开关开启（账户止血）时使用：不区分版本状态，只动带 `strategy_version_id` 的
        `submitted/partial` 买单；不触碰 SELL/保护腿。同事务执行，不 commit。
        """
        trading_repo = SqlTradingRepository(self._session, strategy_guard=self)
        if not await trading_repo.try_lock_account(account_id):
            raise Conflict("账户正在记账，稍后重试", code="account.busy")
        account_obj = account
        if account_obj is None:
            account_obj = await trading_repo.get_account_for_update(account_id)
        if account_obj is None:
            return []
        open_orders = await trading_repo.list_open_strategy_account_buy_orders(account_id)
        if not open_orders:
            return []
        protection_on = self._protection_flag(protection_enabled)
        cancelled: list[int] = []
        for candidate in open_orders:
            order_id = candidate.id
            if order_id is None:
                continue
            fresh = await trading_repo.get_order_for_update(order_id)
            if fresh is None or fresh.strategy_version_id is None:
                continue
            if fresh.status not in _CN_OPEN_STATUSES or fresh.remaining_qty <= 0:
                continue
            await cancel_order_locked(
                trading_repo,
                fresh,
                account_obj,
                now=now,
                row_reason=reason,
                event_reason=reason,
                protection_enabled=protection_on,
                save_account_row=False,
            )
            cancelled.append(order_id)
        if cancelled:
            await trading_repo.save_account(account_obj)
        return cancelled


__all__ = ["SqlStrategyExecutionGuard"]
