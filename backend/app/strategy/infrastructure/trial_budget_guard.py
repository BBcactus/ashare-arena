"""试验预算执行边界：下单校验 + 成交后自动停用（item 635）。

这是叠加在**已有硬风控之后**的一道额外约束，只约束携带 `trial_budget_id` 归属的订单：

- 买单：预算必须属于该账户且属于该 agent；状态非 active 直接拒单；状态 active 时
  先落库「达限即自动停用」（exhausted/expired，条件更新 + 追加事件，天然幂等），
  再按 `check_buy_order` 校验单笔最大亏损与最大仓位（含未定价/缺数据显式拒绝）。
- 卖单（含保护/止损子单）：不受暂停/停用限制（平仓永远允许），只解析/校验归属。
- 成交结算后（`on_order_settled`）：从不可变的 `oms_trade` 流水重算指标；只有
  `active` 预算才可能迁移到终态，且只迁移一次（行锁 + 状态条件 + 追加式事件），
  部分成交/手续费/撤单/重复事件/重启重放不会重复扣减或重复停用。

本模块只做约束与状态记录，**不改动原有风控、熔断、账户规则、T+1 与账务**，也不 commit
（事务边界由调用方 `place_order` / `settle_fills` 决定）。BUDGET_STATUSES 外的状态不存在。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.shared.kernel.errors import Conflict, Forbidden, InvalidArgument
from app.shared.kernel.trace import get_trace_id
from app.strategy.domain.counterfactual import CN_TZ
from app.strategy.domain.trial_budget import (
    check_buy_order,
    check_limits,
    compute_budget_metrics,
)
from app.strategy.infrastructure.trial_budget_facts import SqlTrialBudgetFacts
from app.strategy.infrastructure.trial_budget_repository import SqlTrialBudgetRepository


def _dec(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if value is None:
        return Decimal(0)
    return Decimal(str(value))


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
        "drawdown_pct": metrics.get("drawdown_pct"),
        "open_exposure": metrics.get("open_exposure"),
        "open_exposure_pct": metrics.get("open_exposure_pct"),
        "equity_estimate": metrics.get("equity_estimate"),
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


class SqlTrialBudgetGuard:
    """同一 session 内运行的试验预算执行守卫（不 commit）。"""

    def __init__(self, session: Any) -> None:
        self._session = session
        self._repository = SqlTrialBudgetRepository(session)
        self._facts = SqlTrialBudgetFacts(session)

    async def _metrics(self, budget: Any, now: datetime) -> dict[str, Any]:
        trades = await self._facts.trial_trades(budget.account_id, budget.id)
        marks = await self._facts.marks_for_account(budget.account_id)
        return compute_budget_metrics(
            trades,
            budget=budget,
            today=now.astimezone(CN_TZ).date() if now.tzinfo else now.date(),
            now=now,
            marks=marks,
        )

    async def _auto_stop_if_hit(
        self,
        budget: Any,
        metrics: Mapping[str, Any],
        *,
        now: datetime,
        trigger: str,
    ) -> dict[str, Any]:
        hit = check_limits(budget, metrics, now=now)
        if not hit.get("hit"):
            return hit
        if budget.status != "active":
            return hit
        to_status = hit["to_status"]
        evidence = {
            "trigger": trigger,
            "reason_code": hit["reason_code"],
            "reason": hit["reason"],
            **(hit.get("evidence") or {}),
            "metrics": _evidence_from_metrics(metrics),
        }
        await self._repository.update_fields(
            budget.id,
            {
                "status": to_status,
                "status_reason": hit["reason"],
                "status_changed_at": now,
                "updated_at": now,
                "trigger_evidence": _jsonable(evidence),
            },
            now=now,
        )
        await self._repository.add_event(
            budget.id,
            event_type=to_status,
            from_status="active",
            to_status=to_status,
            reason_code=hit["reason_code"],
            reason=hit["reason"],
            evidence=_jsonable(evidence),
            as_of=now,
            actor_type="system",
            actor_id="trial_budget_guard",
            trace_id=get_trace_id(),
        )
        return {
            **hit,
            "stopped": True,
            "to_status": to_status,
            "status_reason": hit["reason"],
            "trigger_evidence": evidence,
        }

    async def expire_if_due(self, budget_id: int, *, now: datetime) -> bool:
        """期限到期惰性停用（active 且 deadline_at ≤ now → expired）。幂等。"""
        budget = await self._repository.get_for_update(budget_id)
        if budget is None or budget.status != "active" or budget.deadline_at is None:
            return False
        if budget.deadline_at > now:
            return False
        metrics = await self._metrics(budget, now)
        hit = check_limits(budget, metrics, now=now)
        if hit.get("hit"):
            await self._auto_stop_if_hit(budget, metrics, now=now, trigger="expiry")
            return True
        # 到期判定兜底：纯时间阈值直接迁移
        evidence = {
            "trigger": "expiry",
            "reason_code": "deadline_reached",
            "reason": "达到试验期限，自动停用",
            "limit": "deadline_at",
            "threshold": budget.deadline_at,
            "observed": now,
            "as_of": now,
        }
        await self._repository.update_fields(
            budget_id,
            {
                "status": "expired",
                "status_reason": evidence["reason"],
                "status_changed_at": now,
                "updated_at": now,
                "trigger_evidence": _jsonable(evidence),
            },
            now=now,
        )
        await self._repository.add_event(
            budget_id,
            event_type="expired",
            from_status="active",
            to_status="expired",
            reason_code="deadline_reached",
            reason=str(evidence.get("reason") or "试验期限已到"),
            evidence=_jsonable(evidence),
            as_of=now,
            actor_type="system",
            actor_id="trial_budget_guard",
            trace_id=get_trace_id(),
        )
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
    ) -> dict[str, Any]:
        """下单前校验试验归属与边界，返回应写入订单的归属字段。

        - 未携带 trial_budget_id：原样返回（普通单不受影响）。
        - 携带 trial_budget_id：预算必须存在、属于该账户（agent 一致）；
          买单还要在已有硬风控之后再过试验边界；卖单只校验归属，平仓不受限。
        """
        if trial_budget_id is None:
            if playbook_key is not None or playbook_version is not None:
                # 只带打法归属但没绑试验：视为普通单归因，保留归属不拦。
                return {
                    "trial_budget_id": None,
                    "playbook_key": playbook_key,
                    "playbook_version": playbook_version,
                }
            return {"trial_budget_id": None, "playbook_key": None, "playbook_version": None}

        budget = await self._repository.get_for_update(trial_budget_id)
        if budget is None:
            raise InvalidArgument(
                f"试验预算 {trial_budget_id} 不存在",
                code="strategy.trial_budget.not_found",
                detail={"trial_budget_id": trial_budget_id},
            )
        if budget.account_id != account_id:
            raise Forbidden(
                "试验预算不属于该账户，不能挂用",
                code="strategy.trial_budget.account_mismatch",
                detail={
                    "trial_budget_id": trial_budget_id,
                    "account_id": str(account_id),
                },
            )
        if agent_id is not None and budget.agent_id != agent_id:
            raise Forbidden(
                "试验预算不属于该 agent，不能挂用",
                code="strategy.trial_budget.agent_mismatch",
                detail={
                    "trial_budget_id": trial_budget_id,
                    "agent_id": str(agent_id),
                },
            )
        if playbook_key is not None and playbook_key != budget.playbook_key:
            raise InvalidArgument(
                "订单打法归属与试验预算不一致",
                code="strategy.trial_budget.playbook_mismatch",
                detail={
                    "budget_playbook_key": budget.playbook_key,
                    "order_playbook_key": playbook_key,
                },
            )
        if playbook_version is not None and (
            budget.playbook_version is not None
            and playbook_version != budget.playbook_version
        ):
            raise InvalidArgument(
                "订单打法版本与试验预算不一致",
                code="strategy.trial_budget.playbook_version_mismatch",
                detail={
                    "budget_playbook_version": budget.playbook_version,
                    "order_playbook_version": playbook_version,
                },
            )

        attribution = {
            "trial_budget_id": budget.id,
            "playbook_key": budget.playbook_key,
            "playbook_version": budget.playbook_version,
        }
        side_value = str(getattr(side, "value", side)).lower()
        if side_value != "buy":
            # 卖出/平仓不受暂停或停用限制（否则止损保护腿无法离场）。
            return attribution

        # 买单：已有硬风控之后再做试验边界校验。
        metrics = await self._metrics(budget, now)
        hit_before = check_limits(budget, metrics, now=now)
        stopped_status: str | None = None
        if budget.status == "active" and hit_before.get("hit"):
            stopped = await self._auto_stop_if_hit(
                budget, metrics, now=now, trigger="buy_gate"
            )
            stopped_status = stopped.get("to_status")
        effective_status = stopped_status or budget.status
        view_budget = (
            replace(budget, status=effective_status, status_reason=hit_before.get("reason"))
            if effective_status != budget.status
            else budget
        )
        decision = check_buy_order(
            view_budget, metrics, amount=amount, est_fee=est_fee, now=now
        )
        if decision.get("exhaust") or effective_status != "active":
            block = decision.get("block") or {}
            code_out = block.get("code") or "strategy.trial_budget.exhausted"
            raise Conflict(
                block.get("message") or "试验预算已停用，不能继续买入",
                code=code_out,
                detail={
                    "trial_budget_id": trial_budget_id,
                    "status": effective_status,
                    "reason_code": hit_before.get("reason_code"),
                    **(block.get("detail") or {}),
                },
            )
        block = decision.get("block")
        if block:
            raise InvalidArgument(
                block.get("message") or "超出试验预算边界",
                code=block.get("code") or "strategy.trial_budget.limit_exceeded",
                detail={
                    "trial_budget_id": trial_budget_id,
                    **(block.get("detail") or {}),
                },
            )
        return attribution

    def effective_playbook(self, attribution: Mapping[str, Any] | None) -> str | None:
        if not attribution:
            return None
        return attribution.get("playbook_key")

    async def on_order_settled(
        self,
        *,
        account_id: UUID,
        trial_budget_id: int | None,
        now: datetime,
    ) -> dict[str, Any]:
        """成交结算后（同事务）重算指标；active 预算达限则自动停用（只一次）。"""
        if trial_budget_id is None:
            return {"hit": False, "stopped": False}
        budget = await self._repository.get_for_update(trial_budget_id)
        if budget is None:
            # 归属订单的预算不存在属于数据不一致：不伪造、不抛错打断已成交账务。
            return {"hit": False, "stopped": False, "gap": "trial_budget_missing"}
        if budget.account_id != account_id:
            return {"hit": False, "stopped": False, "gap": "trial_budget_account_mismatch"}
        if budget.status != "active":
            return {"hit": False, "stopped": False, "status": budget.status}
        metrics = await self._metrics(budget, now)
        hit = await self._auto_stop_if_hit(budget, metrics, now=now, trigger="fill_settle")
        return {
            "hit": bool(hit.get("hit")),
            "stopped": bool(hit.get("hit")),
            "status": hit.get("to_status") or budget.status,
            "reason_code": hit.get("reason_code"),
        }
