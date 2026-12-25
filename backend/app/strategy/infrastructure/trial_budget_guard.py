"""试验预算执行边界：下单校验、成交归属、自动停用与停用在途撤单（item 635）。

叠加在**已有硬风控之后**的一道额外约束，只约束携带 `trial_budget_id` 归属的订单：

- 买单：预算必须属于该账户且属于该 agent；active 时先按当前指标 + 在途买单敞口
  落库「达限即自动停用」（exhausted/expired，行锁 + 条件更新 + 追加事件），再按
  `check_buy_order` 校验单笔最大亏损、回撤可求值与最大仓位（含在途未成交买单）；
  缺 mark / 无法求值 fail-closed。任何原因变为非 active 后新买单拒绝。
- 卖单（含保护/止损子单）：不受暂停/停用限制（平仓永远允许），只解析/校验归属。
- 成交结算：按**试验自身移动平均成本**生成 `trial_budget_trade` 归属分片：
  显式归属买卖按该预算分片；未归属普通卖出按账户+代码对试验未平仓（最早开仓
  优先）分片，不让试验留幽灵持仓、也不混入账户全仓均价。分片不可变、按
  `(trade_id,budget_id)` 唯一，重复事件/重启/重放不重复扣减。
- 停用：同一事务撤销/失效该预算剩余未成交买单（复用 `cancel_order_locked` 释放
  冻结，不绕过既有账务）；撮合结算前发现预算非 active 也 fail-closed 撤单不成交。

本模块**不改动原有风控、熔断、账户规则、T+1 与账务**，也不 commit（事务边界由
`place_order` / `replace_order` / `settle_fills` / strategy 写用例决定）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID

from app.core.config import get_settings
from app.shared.kernel.errors import Conflict, Forbidden, InvalidArgument
from app.shared.kernel.trace import get_trace_id
from app.strategy.domain.counterfactual import CN_TZ
from app.strategy.domain.trial_budget import (
    LIMIT_REASON_CODES,
    TrialBudget,
    _status_block,
    check_buy_order,
    check_limits,
    compute_budget_metrics,
    money_value,
    trial_positions_by_budget,
)
from app.strategy.infrastructure.models import TrialBudgetTradeRow
from app.strategy.infrastructure.trial_budget_facts import (
    SqlTrialBudgetFacts,
)
from app.strategy.infrastructure.trial_budget_repository import SqlTrialBudgetRepository
from app.trading.application.orders import cancel_order_locked
from app.trading.domain.models import Account, Order, OrderStatus, Position, Trade
from app.trading.infrastructure.sql_repository import SqlTradingRepository

ZERO = Decimal("0.00")
_CN_OPEN_STATUSES = (OrderStatus.SUBMITTED, OrderStatus.PARTIAL)


def _dec(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if value is None:
        return Decimal(0)
    return Decimal(str(value))


def _money(value: Decimal) -> Decimal:
    """四舍五入到分；允许负数（已实现盈亏/回撤/余额差可以是负的）。"""
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _cn_day(now: datetime) -> Any:
    return (
        now.astimezone(CN_TZ) if now.tzinfo is not None else now.replace(tzinfo=CN_TZ)
    ).date()


def _cn_dt(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=CN_TZ)
    return value.astimezone(CN_TZ)


def _evidence_from_metrics(metrics: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "trade_count": metrics.get("trade_count"),
        "order_count": metrics.get("order_count"),
        "trades_today": metrics.get("trades_today"),
        "closed_trades": metrics.get("closed_trades"),
        "win_rate": metrics.get("win_rate"),
        "expectancy_pct": metrics.get("expectancy_pct"),
        "profit_factor": metrics.get("profit_factor"),
        "realized_pnl": metrics.get("realized_pnl"),
        "realized_pnl_today": metrics.get("realized_pnl_today"),
        "fees_total": metrics.get("fees_total"),
        "daily_loss": metrics.get("daily_loss"),
        "cumulative_loss": metrics.get("cumulative_loss"),
        "unrealized_pnl": metrics.get("unrealized_pnl"),
        "drawdown_pct": metrics.get("drawdown_pct"),
        "open_exposure": metrics.get("open_exposure"),
        "open_exposure_pct": metrics.get("open_exposure_pct"),
        "pending_buy_exposure": metrics.get("pending_buy_exposure"),
        "pending_buy_count": metrics.get("pending_buy_count"),
        "committed_exposure": metrics.get("committed_exposure"),
        "equity_estimate": metrics.get("equity_estimate"),
        "peak_equity": metrics.get("peak_equity"),
        "gaps": list(metrics.get("gaps") or []),
        "as_of": metrics.get("as_of"),
    }


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, UUID):
        return str(value)
    return value


def _budget_id(budget: TrialBudget) -> int:
    if budget.id is None:
        raise InvalidArgument(
            "试验预算尚未持久化，缺少 id", code="strategy.trial_budget.not_persisted"
        )
    return budget.id


class SqlTrialBudgetGuard:
    def __init__(self, session: Any, *, protection_enabled: bool | None = None) -> None:
        self._session = session
        self._repository = SqlTrialBudgetRepository(session)
        self._facts = SqlTrialBudgetFacts(session)
        self._protection_enabled = protection_enabled

    # ------------------------------------------------------------------ 指标

    async def _metrics(self, budget: TrialBudget, now: datetime) -> dict[str, Any]:
        budget_id = _budget_id(budget)
        trades = await self._facts.trial_trades(budget.account_id, budget_id)
        marks = await self._facts.marks_for_account(budget.account_id)
        pending_buys = await self._facts.trial_pending_buys(budget.account_id, budget_id)
        return compute_budget_metrics(
            trades,
            budget=budget,
            today=_cn_day(now),
            now=now,
            marks=marks,
            pending_buys=pending_buys,
        )

    def _protection_flag(self, override: bool | None = None) -> bool:
        if override is not None:
            return bool(override)
        if self._protection_enabled is not None:
            return bool(self._protection_enabled)
        return bool(get_settings().protection_enabled)

    # ------------------------------------------------------------------ 停用

    async def _stop_budget(
        self,
        budget: TrialBudget,
        hit: Mapping[str, Any],
        *,
        now: datetime,
        trigger: str,
        account: Account | None = None,
        prefer_order: Order | None = None,
        protection_enabled: bool | None = None,
    ) -> dict[str, Any]:
        """active → exhausted/expired：行锁 + 条件更新 + 追加事件 + 撤在途买单。"""
        if budget.status != "active":
            return {
                "hit": False,
                "stopped": False,
                "status": budget.status,
                "to_status": None,
                "reason_code": None,
                "reason": None,
                "evidence": {},
                "cancelled_order_ids": [],
            }
        to_status = str(hit.get("to_status") or "exhausted")
        reason_code = str(hit.get("reason_code") or "limit_reached")
        reason = str(hit.get("reason") or "")
        evidence = {
            **dict(hit.get("evidence") or {}),
            "trigger": trigger,
            "reason_code": reason_code,
            "reason": reason,
            "from_status": "active",
            "to_status": to_status,
            "decided_at": now.isoformat(),
        }
        budget_id = _budget_id(budget)
        updated = await self._repository.update_fields(
            budget_id,
            {
                "status": to_status,
                "status_reason": reason,
                "status_changed_at": now,
                "trigger_evidence": _jsonable(evidence),
            },
            now=now,
        )
        if updated is None:
            return {
                "hit": True,
                "stopped": False,
                "status": to_status,
                "to_status": to_status,
                "reason_code": reason_code,
                "reason": reason,
                "evidence": evidence,
                "cancelled_order_ids": [],
            }
        await self._repository.add_event(
            budget_id,
            event_type=to_status,
            from_status="active",
            to_status=to_status,
            reason_code=reason_code,
            reason=reason or None,
            evidence=_jsonable(evidence),
            as_of=now,
            actor_type="system",
            actor_id="trial_budget_guard",
            trace_id=get_trace_id(),
        )
        cancelled = await self.cancel_open_buy_orders(
            account_id=budget.account_id,
            trial_budget_id=budget_id,
            now=now,
            reason=f"trial_budget_{to_status}:{reason_code}",
            protection_enabled=protection_enabled,
            account=account,
            prefer_order=prefer_order,
        )
        return {
            "hit": True,
            "stopped": True,
            "status": to_status,
            "to_status": to_status,
            "reason_code": reason_code,
            "reason": reason,
            "evidence": evidence,
            "cancelled_order_ids": cancelled,
        }

    async def cancel_open_buy_orders(
        self,
        *,
        account_id: UUID,
        trial_budget_id: int,
        now: datetime,
        reason: str,
        protection_enabled: bool | None = None,
        account: Account | None = None,
        prefer_order: Order | None = None,
        only_order_id: int | None = None,
    ) -> list[int]:
        """撤销该预算剩余未成交买单并释放冻结（同事务、复用既有撤单账务）。

        不触碰卖单/保护腿（卖出允许平仓）。`account` 由调用方传入时必须是当前
        事务里已加行锁的账户对象（`place_order`/`settle_fills`/`replace_order`
        持有的同一对象），这样解冻现金反映到同一账户对象上，避免随后被旧值覆盖。

        `prefer_order` 只决定撤单时复用哪个领域对象（并把终态同步回它），
        **不缩小撤销范围**；要把范围收窄到某一条单，用 `only_order_id`
        （A1 第 4 轮 P2-A：`authorize_order` 的暂停/耗尽分支只撤本次请求对应的
        那条在途买单，不批量撤同预算的其它在途买单）。预算整体撤单的责任在
        状态迁移入口：手动 pause/retire（`trial_budgets.py`）、自动停用
        （`_stop_budget`）、到期（`expire_if_due`）、成交前 fail-closed
        （`allow_buy_settlement`），这些仍按预算批量撤。
        """
        trading_repo = SqlTradingRepository(self._session, trial_guard=self)
        if not await trading_repo.try_lock_account(account_id):
            raise Conflict("账户正在记账，稍后重试", code="account.busy")
        account_obj = account
        if account_obj is None:
            account_obj = await trading_repo.get_account_for_update(account_id)
        if account_obj is None:
            return []
        open_orders = await trading_repo.list_open_trial_buy_orders(
            account_id, trial_budget_id
        )
        if not open_orders:
            return []
        cancelled: list[int] = []
        protection_on = self._protection_flag(protection_enabled)
        for candidate in open_orders:
            order_id = candidate.id
            if order_id is None:
                continue
            if only_order_id is not None and order_id != int(only_order_id):
                continue
            fresh = await trading_repo.get_order_for_update(order_id)
            if fresh is None or fresh.trial_budget_id != trial_budget_id:
                continue
            target = prefer_order if prefer_order is not None and prefer_order.id == order_id else fresh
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
            if prefer_order is not None and prefer_order.id == order_id and target is not prefer_order:
                prefer_order.status = target.status
                prefer_order.cancelled_at = target.cancelled_at
                prefer_order.reason = target.reason
        if cancelled:
            await trading_repo.save_account(account_obj)
        return cancelled

    # ------------------------------------------------------------------ 到期

    async def expire_if_due(self, budget_id: int, *, now: datetime) -> bool:
        """惰性到期：active 且 deadline_at<=now → expired + 事件 + 撤在途买单。"""
        budget = await self._repository.get(budget_id)
        if budget is None or budget.status != "active" or budget.deadline_at is None:
            return False
        if _cn_dt(budget.deadline_at) > _cn_dt(now):
            return False
        await self._repository.lock_account(budget.account_id)
        fresh = await self._repository.get_for_update(budget_id)
        if (
            fresh is None
            or fresh.status != "active"
            or fresh.deadline_at is None
            or _cn_dt(fresh.deadline_at) > _cn_dt(now)
        ):
            return False
        metrics = await self._metrics(fresh, now)
        hit = check_limits(fresh, metrics, now=now)
        if not hit["hit"] or hit.get("to_status") != "expired":
            hit = {
                "hit": True,
                "to_status": "expired",
                "reason_code": "deadline_reached",
                "reason": f"试验期限已到（{fresh.deadline_at.isoformat()}）",
                "evidence": {
                    "limit": "deadline_at",
                    "deadline_at": fresh.deadline_at.isoformat(),
                    "as_of": now.isoformat(),
                    "metrics": _evidence_from_metrics(metrics),
                },
            }
        result = await self._stop_budget(fresh, hit, now=now, trigger="expiry")
        return bool(result.get("stopped"))

    # ------------------------------------------------------------------ 买单校验

    async def allow_buy_settlement(
        self,
        *,
        repo: Any = None,
        order: Order,
        account: Account,
        position: Position | None = None,
        now: datetime,
        protection_enabled: bool | None = None,
    ) -> bool:
        """撮合写入成交前检查：预算非 active/达限/缺数据无法求值 → 撤单不成交。"""
        budget_id = order.trial_budget_id
        if budget_id is None:
            return True
        budget = await self._repository.get_for_update(int(budget_id))
        if budget is None or budget.account_id != order.account_id:
            await self.cancel_open_buy_orders(
                account_id=order.account_id,
                trial_budget_id=int(budget_id),
                now=now,
                reason="trial_budget_missing_or_mismatch",
                protection_enabled=protection_enabled,
                account=account,
                prefer_order=order,
            )
            return False
        persisted_id = _budget_id(budget)
        if budget.status != "active":
            await self.cancel_open_buy_orders(
                account_id=budget.account_id,
                trial_budget_id=persisted_id,
                now=now,
                reason=f"trial_budget_{budget.status}",
                protection_enabled=protection_enabled,
                account=account,
                prefer_order=order,
            )
            return False
        metrics = await self._metrics(budget, now)
        hit = check_limits(budget, metrics, now=now)
        if hit["hit"]:
            await self._stop_budget(
                budget,
                hit,
                now=now,
                trigger="pre_settle",
                account=account,
                prefer_order=order,
                protection_enabled=protection_enabled,
            )
            return False
        # 缺数据 fail-closed：无法求出回撤/仓位敞口时不继续成交在途买单
        missing = False
        if budget.max_drawdown_pct is not None and metrics.get("drawdown_pct") is None:
            missing = True
        if budget.max_position_pct is not None and metrics.get("open_exposure") is None:
            missing = True
        if missing:
            await self.cancel_open_buy_orders(
                account_id=budget.account_id,
                trial_budget_id=persisted_id,
                now=now,
                reason="trial_budget_metrics_unavailable",
                protection_enabled=protection_enabled,
                account=account,
                prefer_order=order,
            )
            return False
        # 复核在途/持仓敞口：挂单后行情上涨或持仓变化使合计超 max_position_pct 时，
        # 不能在成交时叠加突破仓位上限；等价于以 0 金额走一遍买入校验（不占新敞口）。
        settled_check = check_buy_order(
            budget, metrics, amount=ZERO, est_fee=ZERO, now=now
        )
        settled_block = settled_check.get("block")
        if settled_block is not None:
            code = str(settled_block.get("code") or "")
            suffix = code.rsplit(".", 1)[-1] or "metrics_unavailable"
            await self.cancel_open_buy_orders(
                account_id=budget.account_id,
                trial_budget_id=persisted_id,
                now=now,
                reason=f"trial_budget_{suffix}",
                protection_enabled=protection_enabled,
                account=account,
                prefer_order=order,
            )
            return False
        return True

    async def authorize_order(
        self,
        *,
        account_id: UUID,
        agent_id: UUID | None,
        side: Any,
        code: str,
        amount: Decimal,
        est_fee: Decimal,
        trial_budget_id: int | None,
        playbook_key: str | None,
        playbook_version: int | None,
        now: datetime,
        account: Account | None = None,
        protection_enabled: bool | None = None,
        current_order: Order | None = None,
    ) -> dict[str, Any]:
        """买入前置校验（在既有硬风控之后）；卖出只解析归属不拦截。

        `current_order`：改单路径传入被改的原单（下单路径尚无订单，传 `None`）。
        预算已暂停/耗尽/退役时，本分支只撤「本次请求对应的那条在途买单」——
        有 `current_order` 就只撤它，没有就一条都不撤；**不再按预算批量撤同账户
        其它在途买单**（A1 第 4 轮 P2-A：一次被拒的改单不该产生跨单撤销副作用，
        之前它还把这些撤销连同 `rejected` 审计一起提交，见
        `app/trading/application/orders.py` 的 `except DomainError` 分支）。
        预算整体撤单仍由状态迁移入口负责：手动 pause/retire、自动停用
        （`_stop_budget`）、到期（`expire_if_due`）、成交前 fail-closed
        （`allow_buy_settlement`），契约见 `tests/test_trial_budget_order_flow_db.py`
        的暂停撤单用例与 `docs/trial-budget.md` §8「停用为什么撤在途买单」。
        """
        if trial_budget_id is None and not any(
            item is not None for item in (playbook_key, playbook_version)
        ):
            return {
                "trial_budget_id": None,
                "playbook_key": playbook_key,
                "playbook_version": playbook_version,
            }
        if trial_budget_id is None:
            return {
                "trial_budget_id": None,
                "playbook_key": playbook_key,
                "playbook_version": playbook_version,
            }
        budget = await self._repository.get_for_update(int(trial_budget_id))
        if budget is None:
            raise InvalidArgument(
                f"试验预算不存在: {trial_budget_id}",
                code="strategy.trial_budget.not_found",
                detail={"budget_id": trial_budget_id},
            )
        persisted_id = _budget_id(budget)
        if budget.account_id != account_id:
            raise Forbidden(
                "试验预算不属于该账户，不能用于下单",
                code="strategy.trial_budget.account_mismatch",
                detail={"budget_id": persisted_id},
            )
        if agent_id is not None and budget.agent_id != agent_id:
            raise Forbidden(
                "试验预算不属于当前 agent",
                code="strategy.trial_budget.agent_mismatch",
                detail={"budget_id": persisted_id},
            )
        if playbook_key is not None and playbook_key != budget.playbook_key:
            raise InvalidArgument(
                "订单打法与试验预算打法不一致",
                code="strategy.trial_budget.playbook_mismatch",
                detail={
                    "budget_id": persisted_id,
                    "budget_playbook_key": budget.playbook_key,
                    "order_playbook_key": playbook_key,
                },
            )
        if (
            playbook_version is not None
            and budget.playbook_version is not None
            and playbook_version != budget.playbook_version
        ):
            raise InvalidArgument(
                "订单打法版本与试验预算打法版本不一致",
                code="strategy.trial_budget.playbook_version_mismatch",
                detail={
                    "budget_id": persisted_id,
                    "budget_playbook_version": budget.playbook_version,
                    "order_playbook_version": playbook_version,
                },
            )
        attribution = {
            "trial_budget_id": persisted_id,
            "playbook_key": budget.playbook_key,
            "playbook_version": budget.playbook_version,
        }
        side_value = str(getattr(side, "value", side)).lower()
        if side_value != "buy":
            # 非买单的归属返回 = 预算行**现值**（本方法组装 attribution 的口径）；
            # `replace_order` 的零剩余收口不调本方法、改为透传订单自身快照，两者
            # 来源不同是有意的（A1 第 6 轮 P3-3，见 `docs/trial-budget.md` §3）。
            return attribution

        metrics = await self._metrics(budget, now)
        if budget.status != "active":
            block = _status_block(budget)
            # 只撤本次请求对应的那条在途买单（改单传入的原单）；下单路径尚无订单，
            # 因此一条都不撤——预算整体撤单归状态迁移入口（见本方法 docstring），
            # 一次被拒的请求不做跨单撤销（A1 第 4 轮 P2-A）。
            cancelled: list[int] = []
            if current_order is not None and current_order.id is not None:
                cancelled = await self.cancel_open_buy_orders(
                    account_id=budget.account_id,
                    trial_budget_id=persisted_id,
                    now=now,
                    reason=f"trial_budget_{budget.status}",
                    protection_enabled=protection_enabled,
                    account=account,
                    prefer_order=current_order,
                    only_order_id=int(current_order.id),
                )
            raise Conflict(
                block["message"],
                code=block["code"],
                detail={**block["detail"], "cancelled_order_ids": cancelled},
            )
        hit = check_limits(budget, metrics, now=now)
        if hit["hit"]:
            stop = await self._stop_budget(
                budget,
                hit,
                now=now,
                trigger="buy_gate",
                account=account,
                protection_enabled=protection_enabled,
            )
            reason_code = str(hit.get("reason_code") or "limit_reached")
            code = (
                f"strategy.trial_budget.{reason_code}"
                if reason_code in LIMIT_REASON_CODES
                else "strategy.trial_budget.exhausted"
            )
            raise Conflict(
                f"试验预算触发上限（{reason_code}），已自动停用该试验",
                code=code,
                detail={
                    "budget_id": budget.id,
                    "to_status": stop.get("to_status"),
                    "status": stop.get("status"),
                    "reason_code": reason_code,
                    "reason": stop.get("reason"),
                    "evidence": _jsonable(stop.get("evidence")),
                    "cancelled_order_ids": stop.get("cancelled_order_ids") or [],
                },
            )
        decision = check_buy_order(
            budget,
            metrics,
            amount=money_value(amount),
            est_fee=money_value(est_fee),
            now=now,
        )
        if decision["exhaust"] is not None and decision["exhaust"].get("hit"):
            hit = decision["exhaust"]
            stop = await self._stop_budget(
                budget,
                hit,
                now=now,
                trigger="buy_gate",
                account=account,
                protection_enabled=protection_enabled,
            )
            reason_code = str(hit.get("reason_code") or "limit_reached")
            code = (
                f"strategy.trial_budget.{reason_code}"
                if reason_code in LIMIT_REASON_CODES
                else "strategy.trial_budget.exhausted"
            )
            raise Conflict(
                f"试验预算触发上限（{reason_code}），已自动停用该试验",
                code=code,
                detail={
                    "budget_id": persisted_id,
                    "to_status": stop.get("to_status"),
                    "status": stop.get("status"),
                    "reason_code": reason_code,
                    "reason": stop.get("reason"),
                    "evidence": _jsonable(stop.get("evidence")),
                    "cancelled_order_ids": stop.get("cancelled_order_ids") or [],
                },
            )
        buy_block = decision.get("block")
        if buy_block is not None:
            raise InvalidArgument(
                buy_block["message"],
                code=buy_block["code"],
                detail=buy_block["detail"],
            )
        return attribution

    # ------------------------------------------------------------------ 成交归属

    async def allocate_trade(
        self, *, order: Order, trade: Trade, now: datetime
    ) -> Decimal:
        """为单笔成交生成试验归属分片（幂等），返回归属本试验的已实现盈亏合计。"""
        trade_id = int(trade.id or 0)
        if trade_id <= 0:
            return ZERO
        existing = await self._facts.trial_allocations_for_trade(trade_id)
        if existing:
            return _money(sum((_dec(row.get("realized_pnl")) for row in existing), ZERO))
        side = str(getattr(trade.side, "value", trade.side)).lower()
        qty = int(trade.qty)
        if qty <= 0:
            return ZERO
        fee_total = _money(_dec(trade.fee.total))
        price = _dec(trade.price)
        traded_at = trade.traded_at or now
        added: list[TrialBudgetTradeRow] = []
        total_realized = ZERO
        if side == "buy":
            if order.trial_budget_id is None:
                return ZERO
            amount = _money(_dec(trade.amount))
            added.append(
                TrialBudgetTradeRow(
                    budget_id=int(order.trial_budget_id),
                    account_id=trade.account_id,
                    trade_id=trade_id,
                    order_id=trade.order_id,
                    code=trade.code,
                    side="buy",
                    qty=qty,
                    price=price,
                    amount=amount,
                    fee=fee_total,
                    cost_basis_removed=ZERO,
                    realized_pnl=ZERO,
                    traded_at=traded_at,
                )
            )
        elif side == "sell":
            allocations = await self._facts.trial_allocations_for_code(
                trade.account_id, trade.code
            )
            positions = trial_positions_by_budget(allocations)
            if order.trial_budget_id is not None:
                budget_id = int(order.trial_budget_id)
                targets = [budget_id] if budget_id in positions else []
            else:
                targets = sorted(
                    positions,
                    key=lambda bid: (
                        positions[bid].get("first_opened_at")
                        or datetime.min.replace(tzinfo=CN_TZ),
                        positions[bid].get("first_ref") or 0,
                        bid,
                    ),
                )
            remaining = qty
            for idx, budget_id in enumerate(targets):
                if remaining <= 0:
                    break
                pos = positions[budget_id]
                available = int(pos["qty"])
                alloc_qty = min(available, remaining)
                if alloc_qty <= 0:
                    continue
                if alloc_qty == qty:
                    fee_alloc = fee_total
                else:
                    fee_alloc = _money(
                        fee_total * Decimal(alloc_qty) / Decimal(qty)
                    )
                amount_alloc = _money(price * Decimal(alloc_qty))
                if alloc_qty >= available:
                    cost_removed = _money(_dec(pos["cost_basis"]))
                else:
                    cost_removed = _money(
                        _dec(pos["cost_basis"]) * Decimal(alloc_qty) / Decimal(available)
                    )
                pnl = _money(amount_alloc - fee_alloc - cost_removed)
                added.append(
                    TrialBudgetTradeRow(
                        budget_id=budget_id,
                        account_id=trade.account_id,
                        trade_id=trade_id,
                        order_id=trade.order_id,
                        code=trade.code,
                        side="sell",
                        qty=alloc_qty,
                        price=price,
                        amount=amount_alloc,
                        fee=fee_alloc,
                        cost_basis_removed=cost_removed,
                        realized_pnl=pnl,
                        traded_at=traded_at,
                    )
                )
                total_realized += pnl
                remaining -= alloc_qty
                _ = idx
        if added:
            for row in added:
                self._session.add(row)
            await self._session.flush()
        return _money(total_realized)

    # ------------------------------------------------------------------ 结算后重算

    async def _settle_budget(
        self,
        budget: TrialBudget,
        *,
        now: datetime,
        account: Account | None,
        order: Order | None,
    ) -> dict[str, Any]:
        persisted_id = _budget_id(budget)
        prefer = (
            order
            if order is not None and order.trial_budget_id == persisted_id
            else None
        )
        if budget.status != "active":
            cancelled = await self.cancel_open_buy_orders(
                account_id=budget.account_id,
                trial_budget_id=persisted_id,
                now=now,
                reason=f"trial_budget_{budget.status}",
                account=account,
                prefer_order=prefer,
            )
            return {
                "hit": False,
                "stopped": False,
                "status": budget.status,
                "cancelled_order_ids": cancelled,
            }
        metrics = await self._metrics(budget, now)
        hit = check_limits(budget, metrics, now=now)
        if not hit["hit"]:
            return {"hit": False, "stopped": False, "status": budget.status}
        return await self._stop_budget(
            budget,
            hit,
            now=now,
            trigger="fill_settle",
            account=account,
            prefer_order=prefer,
        )

    async def on_trades_settled(
        self,
        *,
        order: Order,
        account: Account | None = None,
        trade_ids: Sequence[int] | None = None,
        now: datetime,
    ) -> dict[str, Any]:
        """成交结算后：对受影响预算重算指标并自动停用（同事务、幂等）。"""
        budget_ids: set[int] = set()
        if order.trial_budget_id is not None:
            budget_ids.add(int(order.trial_budget_id))
        for trade_id in trade_ids or ():
            rows = await self._facts.trial_allocations_for_trade(int(trade_id))
            for row in rows:
                budget_ids.add(int(row["budget_id"]))
        results: dict[str, Any] = {}
        for budget_id in sorted(budget_ids):
            budget = await self._repository.get_for_update(budget_id)
            if budget is None:
                results[str(budget_id)] = {
                    "hit": False,
                    "stopped": False,
                    "gap": "trial_budget_missing",
                }
                continue
            if budget.account_id != order.account_id:
                results[str(budget_id)] = {
                    "hit": False,
                    "stopped": False,
                    "gap": "trial_budget_account_mismatch",
                }
                continue
            results[str(budget_id)] = await self._settle_budget(
                budget, now=now, account=account, order=order
            )
        return results

    async def on_order_settled(
        self, *, account_id: UUID, trial_budget_id: int | None, now: datetime
    ) -> dict[str, Any]:
        """兼容旧调用：单预算结算后重算（无成交分片时仍按已归集流水重算）。"""
        if trial_budget_id is None:
            return {"hit": False, "stopped": False}
        budget = await self._repository.get_for_update(int(trial_budget_id))
        if budget is None:
            return {"hit": False, "stopped": False, "gap": "trial_budget_missing"}
        if budget.account_id != account_id:
            return {"hit": False, "stopped": False, "gap": "trial_budget_account_mismatch"}
        result = await self._settle_budget(budget, now=now, account=None, order=None)
        if not result.get("hit") and result.get("stopped") is False:
            result.setdefault("status", budget.status)
        return result

    def effective_playbook(self, attribution: Mapping[str, Any] | None) -> dict[str, Any]:
        attribution = attribution or {}
        key = attribution.get("playbook_key")
        version = attribution.get("playbook_version")
        return {"playbook_key": key, "playbook_version": version}


# 让 sql_repository 的 notify 调用无需关心方法名差异
async def _notify_trial_settled_adapter(
    guard: Any,
    *,
    order: Order,
    account: Account | None,
    trade_ids: Sequence[int] | None,
    now: datetime,
) -> Any:
    callback = getattr(guard, "on_trades_settled", None)
    if callable(callback):
        return await callback(
            order=order, account=account, trade_ids=trade_ids, now=now
        )
    legacy = getattr(guard, "on_order_settled", None)
    if callable(legacy):
        return await legacy(
            account_id=order.account_id,
            trial_budget_id=order.trial_budget_id,
            now=now,
        )
    return None


__all__ = ["SqlTrialBudgetGuard", "_notify_trial_settled_adapter"]
