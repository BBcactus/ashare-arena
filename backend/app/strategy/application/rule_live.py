"""策略规则实盘执行器（item 641 S3，设计 §5.5–§5.8 / §6.2–§6.5）。

由 `StrategyRuleRunner` 注入，在每拍（事务级 advisory lock 单飞）内对每个 `active`
版本调用 `evaluate_version`。本模块承载：

- 发单前五层总闸预检（agent autoexec / 角色交易 / 试验预算 / 账户归档）→ §5.8 自动停用；
- 逐代码评估：与 S2 影子、636 回放同源（`ring.series` + `feature_frame_from_ring_entry`
  + `compute_features` + 633 温度；限价/手数/保护参数走 `rule_intent` 纯函数）；
- 三段式下单（§6.3）：认领短事务 A（`strategy_signal.status='claimed'`）→ 独立事务 B
  （既有 `place_order`，风控/撮合/账本/审计不旁路）→ 回写短事务 C；
- 超时 `claimed` 行恢复（按幂等键查单，查不到记 `claim_unknown` 不重发）；
- 退出（`exit.when` / `exit.time`）按策略归属持仓与可卖数量下单；
- 自动停用（§5.8）：短事务 A 落状态 + 审计 → 独立事务 best-effort 撤未成交 BUY。

只依赖 `trading.application` 公开用例与守卫（注入的仓储/守卫），不 import `trading.infrastructure`。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from app.core.config import Settings
from app.core.config import settings as app_settings
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.kernel.errors import DomainError
from app.shared.kernel.time import to_cn
from app.strategy.domain.rule import StrategyRule, StrategyRuleVersion
from app.strategy.domain.rule_condition import condition_outcome
from app.strategy.domain.rule_execution import (
    CLAIM_UNKNOWN_CODE,
    ORDER_ERROR_CODE,
    ORDER_ERROR_REASON,
    auto_stop_reason_for_reject,
    is_autostop_reject,
    sellable_attributed_qty,
)
from app.strategy.domain.rule_features import (
    compute_features,
    feature_frame_from_ring_entry,
)
from app.strategy.domain.rule_gate import (
    build_market_ctx,
    build_shadow_snapshot,
    feature_payload,
    truncate_skip_sample,
)
from app.strategy.domain.rule_intent import (
    plan_buy_qty,
    plan_sell_qty,
    resolve_limit_price,
    to_protect,
)
from app.strategy.domain.rule_spec import in_entry_window
from app.trading.application.orders import PlaceOrderCommand, place_order
from app.trading.domain.models import Side

logger = logging.getLogger(__name__)

STRATEGY_ORDER_PRIORITY = 50
STRATEGY_SESSION_ACCESS = "held"
STRATEGY_ORIGIN = "strategy"
AUTO_STOP_ACTOR_TYPE = "system"
AUTO_STOP_ACTOR_ID = "strategy-rule-runner"
TEMPERATURE_FEATURES = frozenset(
    {
        "market_temperature_score",
        "sector_temperature_score",
        "stock_microstructure_score",
    }
)
LEG_LABELS = {"b": "入场", "s": "条件退出", "x": "时间退出"}


@dataclass
class LiveStats:
    """一拍实盘路径的可观测计数（runner 把它并入 TickStats）。"""

    versions: int = 0
    evaluations: int = 0
    placed: int = 0
    rejected: int = 0
    auto_stopped: int = 0
    deferred: int = 0
    skipped: dict[str, int] = field(default_factory=dict)

    def skip(self, reason: str, count: int = 1) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + count


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _cn_hhmm(now: datetime) -> str:
    return to_cn(now).strftime("%H:%M")


def _dec(value: Any) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _tick_value(tick: Any, name: str) -> Decimal | None:
    if tick is None:
        return None
    return _dec(getattr(tick, name, None))


def _book_side_price(entry: Any, side_attr: str, fallback: Decimal) -> Decimal:
    """实盘参考价（§4.4）：买用 `best_ask`、卖用 `best_bid`；缺档/无效回退 `tick.price`。"""
    book = getattr(entry, "book", None)
    level: Any = None
    if book is not None:
        level = book.get(side_attr) if isinstance(book, Mapping) else getattr(book, side_attr, None)
    price = _dec(getattr(level, "price", None)) if level is not None else None
    if price is not None and price > 0:
        return price
    return fallback


def _score_for(value: Any, code: str) -> Any:
    if value is None:
        return None
    if isinstance(value, Mapping):
        value = value.get(code)
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (Decimal, float, int)):
        return str(value)
    return value


def _temperature_for_code(
    snapshot: Mapping[str, Any] | None, code: str
) -> dict[str, Any] | None:
    if snapshot is None:
        return None
    return {
        "market_temperature_score": _score_for(
            snapshot.get("market_temperature_score"), code
        ),
        "sector_temperature_score": _score_for(
            snapshot.get("sector_temperature_score"), code
        ),
        "stock_microstructure_score": _score_for(
            snapshot.get("stock_microstructure_score"), code
        ),
    }


def _quote_snapshot(entry: Any) -> dict[str, Any]:
    tick = getattr(entry, "tick", None)
    book = getattr(entry, "book", None)

    def _num(value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, Decimal):
            return str(value)
        return str(Decimal(str(value)))

    bid1 = None
    ask1 = None
    if book is not None:
        best_bid = getattr(book, "best_bid", None)
        best_ask = getattr(book, "best_ask", None)
        if best_bid is not None:
            bid1 = _num(getattr(best_bid, "price", None))
        if best_ask is not None:
            ask1 = _num(getattr(best_ask, "price", None))
    as_of = getattr(entry, "as_of", None) or getattr(tick, "as_of", None)
    ts = getattr(entry, "ts", None)
    return {
        "price": _num(_tick_value(tick, "price")),
        "bid1": bid1,
        "ask1": ask1,
        "limit_up": _num(_tick_value(tick, "limit_up")),
        "limit_down": _num(_tick_value(tick, "limit_down")),
        "pct_chg": _num(_tick_value(tick, "change_pct")),
        "as_of": as_of.isoformat() if isinstance(as_of, datetime) else None,
        "source": getattr(tick, "source", None) or getattr(entry, "source", None),
        "frame_ts": ts.isoformat() if isinstance(ts, datetime) else None,
        "frame_seq": int(getattr(entry, "seq", 0) or 0),
    }


def _asset_as_of(entry: Any, tick: Any, fallback: datetime) -> datetime:
    """信号 as_of 取行情帧自带的采集时点（entry.as_of → tick.as_of → entry.ts），不冒充 now。"""
    for value in (
        getattr(entry, "as_of", None),
        getattr(tick, "as_of", None),
        getattr(entry, "ts", None),
    ):
        if isinstance(value, datetime):
            return _aware(value)
    return fallback


def _missing_temperature_names(features: Mapping[str, Any]) -> list[str]:
    return sorted(
        name
        for name, value in features.items()
        if value is None and name in TEMPERATURE_FEATURES
    )


@dataclass
class _FireResult:
    status: str  # placed / rejected / error / skipped / auto_stopped / deferred
    reject_code: str | None = None
    skip_reason: str | None = None
    order_id: int | None = None


class StrategyRuleLiveExecutor:
    """`active` 版本实盘执行（§6.3 三段式 + §5.8 自动停用）。"""

    def __init__(
        self,
        *,
        session_scope: Callable[[], AbstractAsyncContextManager[Any]],
        trading_scope: Callable[[], AbstractAsyncContextManager[Any]],
        market: Any,
        settings: Settings | None = None,
        clock: Callable[[], datetime] | None = None,
        protection_health: Callable[[], dict[str, Any]] | None = None,
        limit_up_history: Any = None,
        scene_memory: Any = None,
        repo_factory: Callable[[Any], Any] | None = None,
    ) -> None:
        self._session_scope = session_scope
        self._trading_scope = trading_scope
        self._market = market
        self._settings = settings or app_settings
        self._clock = clock or (lambda: datetime.now(UTC))
        self._protection_health = protection_health
        self._limit_up_history = limit_up_history
        self._scene_memory = scene_memory
        self._repo_factory = repo_factory

    # ------------------------------------------------------------------ 基础设施

    def _make_repo(self, session: Any) -> Any:
        if self._repo_factory is not None:
            return self._repo_factory(session)
        from app.strategy.infrastructure.rule_repository import SqlRuleRepository

        return SqlRuleRepository(session)

    # ------------------------------------------------------------------ 预检 / 自动停用

    async def _preflight(
        self, *, facts: Any, rule: StrategyRule, version: StrategyRuleVersion
    ) -> tuple[str, str | None, dict[str, Any] | None]:
        """发单前五层总闸与预算对齐（§5.5 第 4–5 层 + 角色/归档）。

        返回 `("ok", None, None)` / `("auto_stop", reason, detail)` /
        `("skip", reason, sample)`。
        """
        agent = await facts.agent_snapshot(rule.agent_id)
        if agent is None:
            return ("auto_stop", "autoexec_disabled", {"reason": "agent_missing", "agent_id": str(rule.agent_id)})
        if agent.get("deleted_at") is not None:
            return ("auto_stop", "autoexec_disabled", {"reason": "agent_deleted", "agent_id": str(rule.agent_id)})
        if str(agent.get("status") or "") != "active":
            return (
                "auto_stop",
                "autoexec_disabled",
                {"reason": "agent_inactive", "status": agent.get("status")},
            )
        if not bool(agent.get("autoexec_enabled")):
            return ("auto_stop", "autoexec_disabled", {"reason": "autoexec_disabled", "agent_id": str(rule.agent_id)})

        role_check = getattr(facts, "role_can_open", None)
        if callable(role_check):
            can_open, role_code = await role_check(rule.agent_id)
            if can_open is None:
                return (
                    "auto_stop",
                    "autoexec_disabled",
                    {"reason": "role_missing", "code": role_code},
                )
            if not can_open:
                return (
                    "auto_stop",
                    "role_trading_disabled",
                    {"reason": "role_trading_disabled", "code": role_code},
                )

        binding = {
            "trial_budget_id": version.trial_budget_id,
            "playbook_key": version.playbook_key,
            "playbook_version": version.playbook_version,
        }
        if (
            version.trial_budget_id is None
            or version.playbook_key is None
            or version.playbook_version is None
        ):
            return (
                "auto_stop",
                "trial_budget_mismatch",
                {"reason": "binding_missing", "binding": binding},
            )
        budget = await facts.budget_snapshot(version.trial_budget_id)
        if budget is None:
            return (
                "auto_stop",
                "trial_budget_inactive",
                {"reason": "budget_missing", "trial_budget_id": version.trial_budget_id},
            )
        if str(budget.get("status") or "") != "active":
            return (
                "auto_stop",
                "trial_budget_inactive",
                {
                    "reason": "budget_status",
                    "trial_budget_id": version.trial_budget_id,
                    "status": budget.get("status"),
                },
            )
        mismatches: dict[str, Any] = {}
        if str(budget.get("account_id")) != str(rule.account_id):
            mismatches["account_id"] = str(budget.get("account_id"))
        if str(budget.get("agent_id")) != str(rule.agent_id):
            mismatches["agent_id"] = str(budget.get("agent_id"))
        if budget.get("playbook_key") != version.playbook_key:
            mismatches["playbook_key"] = budget.get("playbook_key")
        try:
            budget_ver = int(budget.get("playbook_version") or 0)
        except (TypeError, ValueError):
            budget_ver = 0
        if budget_ver != int(version.playbook_version):
            mismatches["playbook_version"] = budget.get("playbook_version")
        if mismatches:
            return (
                "auto_stop",
                "trial_budget_mismatch",
                {"reason": "binding_mismatch", "trial_budget_id": version.trial_budget_id, "mismatch": mismatches},
            )

        account = await facts.account_snapshot(rule.account_id)
        if account is None:
            return (
                "auto_stop",
                "account_archived",
                {"reason": "account_missing", "account_id": str(rule.account_id)},
            )
        archived_at = account.get("archived_at")
        if archived_at is not None:
            return (
                "auto_stop",
                "account_archived",
                {
                    "reason": "account_archived",
                    "account_id": str(rule.account_id),
                    "archived_at": archived_at.isoformat()
                    if isinstance(archived_at, datetime)
                    else archived_at,
                },
            )
        return ("ok", None, None)

    async def auto_stop(
        self,
        *,
        rule: StrategyRule,
        version: StrategyRuleVersion,
        reason: str,
        detail: Mapping[str, Any] | None,
        now: datetime,
    ) -> bool:
        """§5.8 自动停用：A 短事务落状态 + 审计 → B best-effort 撤未成交 BUY。"""
        stopped: StrategyRuleVersion | None = None
        async with self._session_scope() as session:
            repo = self._make_repo(session)
            stopped = await repo.auto_stop_version(
                version_id=version.id,
                reason=reason,
                detail=dict(detail) if detail is not None else None,
                now=now,
            )
            if stopped is not None:
                await audit_record(
                    session,
                    AuditRecord(
                        actor_type=AUTO_STOP_ACTOR_TYPE,
                        actor_id=AUTO_STOP_ACTOR_ID,
                        action="strategy.rule.auto_stopped",
                        subject_type="strategy_rule_version",
                        subject_id=str(version.id),
                        result="success",
                        detail={
                            "rule_id": rule.id,
                            "rule_key": rule.rule_key,
                            "version": version.version,
                            "status": "auto_stopped",
                            "reason": reason,
                            "auto_stop_detail": dict(detail) if detail is not None else None,
                            "spec_hash": version.spec_hash,
                            "actor_scope": "system",
                        },
                    ),
                )
            await session.commit()
        if stopped is None:
            return False
        logger.warning(
            "strategy.rule.auto_stopped rule_id=%s rule_key=%s version=%s reason=%s detail=%s",
            rule.id,
            rule.rule_key,
            version.version,
            reason,
            detail,
        )
        await self.cancel_open_buys(
            rule=rule,
            version=version,
            now=now,
            reason=f"策略规则 {rule.rule_key} v{version.version} 自动停用（{reason}）",
        )
        return True

    async def cancel_open_buys(
        self,
        *,
        rule: StrategyRule,
        version: StrategyRuleVersion,
        now: datetime,
        reason: str,
    ) -> list[int]:
        """best-effort 撤该版本未成交 BUY（不触碰 SELL / OCO 保护腿）。失败只记 skip 与日志。"""
        try:
            async with self._trading_scope() as trading_repo:
                guard = getattr(trading_repo, "strategy_guard", None)
                cancel = getattr(guard, "cancel_open_buy_orders", None)
                if cancel is None:
                    raise RuntimeError("strategy_guard_unavailable")
                cancelled = await cancel(
                    account_id=rule.account_id,
                    strategy_version_id=version.id,
                    now=now,
                    reason=reason,
                )
                await trading_repo.commit()
                return list(cancelled or [])
        except Exception as exc:
            logger.warning(
                "strategy.rule.auto_stop_cancel_failed rule_id=%s version=%s reason=%s error=%s",
                rule.id,
                version.version,
                reason,
                exc,
                exc_info=True,
            )
            await self._record_skip_stat(
                version_id=version.id,
                now=now,
                reason="auto_stop_cancel_failed",
                sample={"error": str(exc)[:200], "reason": reason},
            )
            return []

    async def _record_skip_stat(
        self,
        *,
        version_id: int,
        now: datetime,
        reason: str,
        count: int = 1,
        trade_date: date | None = None,
        sample: Mapping[str, Any] | None = None,
    ) -> None:
        try:
            async with self._session_scope() as session:
                repo = self._make_repo(session)
                await repo.add_skip_stat(
                    version_id=version_id,
                    trade_date=trade_date or to_cn(now).date(),
                    reason=reason,
                    count=count,
                    first_at=now,
                    last_at=now,
                    sample=truncate_skip_sample(sample),
                    now=now,
                )
                await session.commit()
        except Exception:  # pragma: no cover - 统计失败不影响主流程
            logger.warning(
                "strategy.rule.skip_stat_failed version_id=%s reason=%s",
                version_id,
                reason,
                exc_info=True,
            )

    # ------------------------------------------------------------------ 超时认领恢复

    async def recover_stale(
        self,
        *,
        rule: StrategyRule,
        version: StrategyRuleVersion,
        settings: Settings,
        max_rejects_per_day: int,
        now: datetime,
        stats: Any,
    ) -> bool:
        """恢复超时仍 `claimed` 的信号（§6.3）。返回版本是否仍可继续评估。"""
        timeout = float(settings.strategy_claim_timeout_seconds)
        before = now - timedelta(seconds=timeout)
        async with self._session_scope() as session:
            repo = self._make_repo(session)
            stale = await repo.list_stale_claimed(version_id=version.id, before=before)
            rollback = getattr(session, "rollback", None)
            if callable(rollback):
                await rollback()
        if not stale:
            return True
        for signal in stale:
            order = None
            try:
                async with self._trading_scope() as trading_repo:
                    order = await trading_repo.find_order_by_idempotency(
                        signal.idempotency_key
                    )
            except Exception:  # pragma: no cover - 查询失败留给下一拍再恢复
                logger.warning(
                    "strategy.rule.claim_recover_lookup_failed version_id=%s signal_id=%s",
                    version.id,
                    signal.id,
                    exc_info=True,
                )
                continue
            if order is not None:
                status = "placed"
                reject_code = None
                counts_autostop = False
                order_id = order.id
            else:
                status = "rejected"
                reject_code = CLAIM_UNKNOWN_CODE
                counts_autostop = True
                order_id = None
            daily = None
            async with self._session_scope() as session:
                repo = self._make_repo(session)
                daily = await repo.finalize_live_signal(
                    signal_id=signal.id,
                    status=status,
                    order_id=order_id,
                    reject_code=reject_code,
                    counts_autostop=counts_autostop,
                    now=now,
                )
                await session.commit()
            self._bump(stats, "placed" if status == "placed" else "rejected")
            if status == "rejected":
                logger.warning(
                    "strategy.rule.claim_unknown rule_id=%s version=%s signal_id=%s key=%s",
                    rule.id,
                    version.version,
                    signal.id,
                    signal.idempotency_key,
                )
                rejects = int(daily.rejects_autostop) if daily is not None else 0
                if rejects >= max_rejects_per_day and await self.auto_stop(
                    rule=rule,
                    version=version,
                    reason="rejects_limit",
                    detail={
                        "rejects_autostop": rejects,
                        "max_rejects_per_day": max_rejects_per_day,
                        "reject_code": CLAIM_UNKNOWN_CODE,
                        "signal_id": signal.id,
                    },
                    now=now,
                ):
                    self._bump(stats, "auto_stopped")
                    return False
        return True

    # ------------------------------------------------------------------ 下单（三段式）

    async def _fire(
        self,
        *,
        rule: StrategyRule,
        version: StrategyRuleVersion,
        code: str,
        leg: str,
        spec: Mapping[str, Any],
        features: Mapping[str, Any],
        snapshot: Mapping[str, Any],
        ref_price: Decimal,
        intent_price: Decimal,
        intent_qty: int,
        sizing_pct: Any,
        trade_date: date,
        max_rejects_per_day: int,
        now: datetime,
        as_of: datetime | None = None,
    ) -> _FireResult:
        limits = spec.get("limits") or {}
        entry = spec.get("entry") or {}
        exit_spec = spec.get("exit") or {}
        # ---- A 认领（短事务，独立提交） ----
        signal = None
        reason: str | None = None
        async with self._session_scope() as session:
            repo = self._make_repo(session)
            signal, reason = await repo.claim_live_trigger(
                version_id=version.id,
                rule_id=rule.id,
                account_id=rule.account_id,
                code=code,
                trade_date=trade_date,
                leg=leg,
                now=now,
                max_entries_per_day=int(limits.get("max_entries_per_day") or 1),
                max_entries_per_code_per_day=int(
                    limits.get("max_entries_per_code_per_day") or 1
                ),
                max_orders_per_day=int(limits.get("max_orders_per_day") or 1),
                entry_cooldown_seconds=int(entry.get("cooldown_seconds") or 0),
                exit_cooldown_seconds=int(exit_spec.get("cooldown_seconds") or 0),
                ref_price=ref_price,
                intent_price=intent_price,
                intent_qty=intent_qty,
                sizing_pct=sizing_pct,
                features=feature_payload(features),
                snapshot=snapshot,
                as_of=as_of or now,
            )
            if signal is not None:
                await session.commit()
            else:
                rollback = getattr(session, "rollback", None)
                if callable(rollback):
                    await rollback()
        if signal is None:
            skip_map = {
                "cooldown": "cooldown",
                "daily_limit": "daily_limit",
                "daily_orders_limit": "daily_orders_limit",
                "duplicate": "order_in_flight",
                "version_inactive": "version_inactive",
                "exit_already_sent": "exit_already_sent",
            }
            raw_reason = reason or "claim_skipped"
            return _FireResult(
                status="skipped",
                skip_reason=skip_map.get(raw_reason, raw_reason),
            )

        # ---- B 独立事务下单（既有 place_order；风控/撮合/账本/审计不旁路） ----
        protect_spec = spec.get("protect") if leg == "b" else None
        protect = (
            to_protect(protect_spec, intent_qty)
            if isinstance(protect_spec, Mapping)
            else None
        )
        cmd = PlaceOrderCommand(
            code=code,
            side=str(Side.BUY if leg == "b" else Side.SELL),
            price=intent_price,
            qty=intent_qty,
            reason=f"策略规则 {rule.rule_key} v{version.version} {LEG_LABELS.get(leg, leg)}",
            idempotency_key=signal.idempotency_key,
            agent_id=rule.agent_id,
            account_id=rule.account_id,
            session_access=STRATEGY_SESSION_ACCESS,
            origin=STRATEGY_ORIGIN,
            priority=STRATEGY_ORDER_PRIORITY,
            protect=protect,
            trial_budget_id=version.trial_budget_id,
            playbook_key=version.playbook_key,
            playbook_version=version.playbook_version,
            strategy_rule_id=rule.id,
            strategy_version_id=version.id,
            strategy_signal_id=signal.id,
        )
        order_id: int | None = None
        status = "placed"
        reject_code: str | None = None
        try:
            async with self._trading_scope() as trading_repo:
                result = await place_order(
                    trading_repo,
                    self._market,
                    self._settings,
                    cmd,
                    principal_id=None,
                    now=now,
                    protection_health=self._protection_health,
                    limit_up_history=self._limit_up_history,
                    scene_memory=self._scene_memory,
                    trial_guard=getattr(trading_repo, "trial_guard", None),
                    strategy_guard=getattr(trading_repo, "strategy_guard", None),
                )
                fact = result.fact if isinstance(result.fact, Mapping) else {}
                raw_id = fact.get("id")
                order_id = int(raw_id) if raw_id is not None else None
        except DomainError as exc:
            if exc.code == "account.busy":
                # 可重试锁竞争（非业务拒单）：释放认领、不落终态/不计 rejects/不自动停用，
                # 下一拍用同一幂等键口径重新认领发单。
                await self._release_claim(
                    version_id=version.id, signal_id=signal.id, now=now
                )
                logger.info(
                    "strategy.rule.live_retryable reason=account.busy rule_id=%s version=%s code=%s leg=%s signal_id=%s",
                    rule.id,
                    version.version,
                    code,
                    leg,
                    signal.id,
                )
                return _FireResult(
                    status="deferred",
                    reject_code="account.busy",
                    skip_reason="account_busy",
                    order_id=None,
                )
            status = "rejected"
            reject_code = exc.code or "error.unknown"
        except Exception:
            status = "error"
            reject_code = ORDER_ERROR_CODE
            logger.exception(
                "strategy.rule.order_error rule_id=%s version=%s code=%s leg=%s signal_id=%s",
                rule.id,
                version.version,
                code,
                leg,
                signal.id,
            )

        # ---- C 回写（短事务） ----
        counts_autostop = status != "placed" and is_autostop_reject(reject_code)
        daily = None
        async with self._session_scope() as session:
            repo = self._make_repo(session)
            daily = await repo.finalize_live_signal(
                signal_id=signal.id,
                status=status,
                order_id=order_id,
                reject_code=reject_code,
                counts_autostop=counts_autostop,
                now=now,
            )
            await session.commit()

        if status == "placed":
            return _FireResult(status="placed", order_id=order_id)

        stop_reason = (
            ORDER_ERROR_REASON
            if status == "error"
            else auto_stop_reason_for_reject(reject_code)
        )
        if stop_reason is not None:
            stopped = await self.auto_stop(
                rule=rule,
                version=version,
                reason=stop_reason,
                detail={
                    "reject_code": reject_code,
                    "code": code,
                    "leg": leg,
                    "signal_id": signal.id,
                    "order_id": order_id,
                },
                now=now,
            )
            return _FireResult(
                status="auto_stopped" if stopped else "rejected",
                reject_code=reject_code,
            )

        rejects = int(daily.rejects_autostop) if daily is not None else 0
        if counts_autostop and rejects >= max_rejects_per_day:
            stopped = await self.auto_stop(
                rule=rule,
                version=version,
                reason="rejects_limit",
                detail={
                    "rejects_autostop": rejects,
                    "max_rejects_per_day": max_rejects_per_day,
                    "reject_code": reject_code,
                    "code": code,
                    "leg": leg,
                    "signal_id": signal.id,
                },
                now=now,
            )
            return _FireResult(
                status="auto_stopped" if stopped else "rejected",
                reject_code=reject_code,
            )
        return _FireResult(status=status, reject_code=reject_code, order_id=order_id)

    async def _release_claim(
        self, *, version_id: int, signal_id: int, now: datetime
    ) -> None:
        """释放可重试失败（`account.busy`）的认领；失败只告警（超时恢复会兜底）。"""
        try:
            async with self._session_scope() as session:
                repo = self._make_repo(session)
                release = getattr(repo, "release_live_claim", None)
                if callable(release):
                    await release(
                        version_id=version_id, signal_id=signal_id, now=now
                    )
                await session.commit()
        except Exception:
            logger.exception(
                "strategy.rule.claim_release_failed version_id=%s signal_id=%s",
                version_id,
                signal_id,
            )

    # ------------------------------------------------------------------ 单版本评估

    @staticmethod
    def _bump(stats: Any, name: str, delta: int = 1) -> None:
        current = int(getattr(stats, name, 0) or 0)
        try:
            setattr(stats, name, current + delta)
        except Exception:  # noqa: BLE001 - 统计对象不可写时忽略, pragma: no cover
            logger.debug("strategy_rule.live_stat_unwritable name=%s", name)

    async def evaluate_version(
        self,
        *,
        repo: Any,
        facts: Any,
        rule: StrategyRule,
        version: StrategyRuleVersion,
        ring: Any,
        now: datetime,
        trade_date: date,
        kill_switch: bool,
        account_switch_cache: dict[Any, bool],
        settings: Settings,
        temperature: Mapping[str, Any] | None,
        temperature_gaps: Any,
        lookback: int,
        quote_max_age: float,
        stats: Any,
        deadline: float,
        monotonic: Callable[[], float],
    ) -> LiveStats:
        """评估一个 `active` 版本（§6.2 顺序；返回本版本实盘统计）。"""
        live = LiveStats(versions=1)
        spec = version.spec or {}
        codes = [str(c) for c in ((spec.get("universe") or {}).get("codes") or [])]
        if not codes:
            return live
        version_id = version.id
        codes_n = len(codes)
        started = monotonic()

        # ---- 总闸第 2/3 层 ----
        if kill_switch:
            live.skip("kill_switch", codes_n)
            await repo.add_skip_stat(
                version_id=version_id,
                trade_date=trade_date,
                reason="kill_switch",
                count=codes_n,
                first_at=now,
                last_at=now,
                sample=truncate_skip_sample({"codes": codes_n}),
                now=now,
            )
            return live
        if rule.account_id not in account_switch_cache:
            switch = await repo.get_account_switch(rule.account_id)
            account_switch_cache[rule.account_id] = bool(
                switch is not None and switch.enabled
            )
        if account_switch_cache[rule.account_id]:
            live.skip("account_switch", codes_n)
            await repo.add_skip_stat(
                version_id=version_id,
                trade_date=trade_date,
                reason="account_switch",
                count=codes_n,
                first_at=now,
                last_at=now,
                sample=truncate_skip_sample({"codes": codes_n}),
                now=now,
            )
            # §5.5 第 3 层：best-effort 撤该账户下本版本未成交 BUY（不改版本状态）
            await self.cancel_open_buys(
                rule=rule,
                version=version,
                now=now,
                reason=f"策略规则 {rule.rule_key} v{version.version} 账户开关",
            )
            return live

        # ---- 第 4/5 层预检 ----
        action, reason, detail = await self._preflight(
            facts=facts, rule=rule, version=version
        )
        if action == "auto_stop":
            stopped = await self.auto_stop(
                rule=rule,
                version=version,
                reason=reason or "order_error",
                detail=detail,
                now=now,
            )
            if stopped:
                live.auto_stopped += 1
                self._bump(stats, "auto_stopped")
            return live
        if action == "skip":
            live.skip(reason or "feature_unknown", codes_n)
            await repo.add_skip_stat(
                version_id=version_id,
                trade_date=trade_date,
                reason=reason or "feature_unknown",
                count=codes_n,
                first_at=now,
                last_at=now,
                sample=truncate_skip_sample(detail),
                now=now,
            )
            return live

        limits = spec.get("limits") or {}
        entry = spec.get("entry") or {}
        exit_spec = spec.get("exit") or {}
        entry_when = entry.get("when")
        entry_window = entry.get("window")
        exit_when = exit_spec.get("when") if isinstance(exit_spec, Mapping) else None
        exit_time = exit_spec.get("time") if isinstance(exit_spec, Mapping) else None
        sizing_pct = entry.get("sizing_pct")
        entry_offset = entry.get("price_offset_bps", 0)
        exit_offset = exit_spec.get("price_offset_bps", 0) if isinstance(exit_spec, Mapping) else 0
        hhmm = _cn_hhmm(now)
        in_window = in_entry_window(entry_window, hhmm) if entry_window else False
        exit_time_due = exit_time is not None and hhmm >= str(exit_time)
        max_entries = int(limits.get("max_entries_per_day") or 1)
        max_orders = int(limits.get("max_orders_per_day") or 1)
        max_rejects = int(
            limits.get("max_rejects_per_day")
            or settings.strategy_default_max_rejects_per_day
        )
        eval_budget = float(settings.strategy_rule_runner_eval_budget_seconds)

        # 超时 claimed 恢复（同一 advisory lock 内单飞）
        still_active = await self.recover_stale(
            rule=rule,
            version=version,
            settings=settings,
            max_rejects_per_day=max_rejects,
            now=now,
            stats=stats,
        )
        if not still_active:
            live.auto_stopped += 1
            return live

        daily = await repo.fetch_daily_state(version_id, trade_date)
        entries_today = int(daily.entries) if daily is not None else 0
        orders_today = int(daily.orders) if daily is not None else 0

        evaluations = 0
        evaluated_codes = 0
        gap_ticks = 0
        deferred = False
        stop_version = False

        aggregated_skips: dict[str, int] = {}
        aggregated_samples: dict[str, dict[str, Any]] = {}

        async def _skip(
            skip_reason: str,
            code: str | None = None,
            extra: Mapping[str, Any] | None = None,
            *,
            aggregate: bool = False,
        ) -> None:
            live.skip(skip_reason)
            if aggregate:
                # 日限类按拍聚合写一次 skip 统计，避免逐码重复落库
                aggregated_skips[skip_reason] = aggregated_skips.get(skip_reason, 0) + 1
                sample_agg = aggregated_samples.setdefault(skip_reason, {})
                if code is not None and "code" not in sample_agg:
                    sample_agg["code"] = code
                if extra:
                    for k, v in extra.items():
                        sample_agg.setdefault(k, v)
                return
            sample: dict[str, Any] | None = None
            if code is not None:
                sample = {"code": code}
                if extra:
                    sample.update(extra)
            await repo.add_skip_stat(
                version_id=version_id,
                trade_date=trade_date,
                reason=skip_reason,
                count=1,
                first_at=now,
                last_at=now,
                sample=truncate_skip_sample(sample),
                now=now,
            )

        for code in codes:
            if monotonic() - started > eval_budget or monotonic() > deadline:
                deferred = True
                break
            if stop_version:
                break
            latest = ring.latest(code)
            if latest is None:
                await _skip("no_quote", code)
                continue
            frame_ts = _aware(latest.ts)
            age = (now - frame_ts).total_seconds()
            if age > quote_max_age or age < -quote_max_age:
                gap_ticks += 1
                await _skip("quote_stale", code, {"age_seconds": round(age, 3)})
                continue
            evaluated_codes += 1
            tick = getattr(latest, "tick", None)
            tick_price = _tick_value(tick, "price")
            if tick_price is None or tick_price <= 0:
                await _skip("no_quote", code)
                continue
            # §4.4 实盘参考价分侧：买用 best_ask（回退 tick.price）、卖用 best_bid（回退 tick.price）
            buy_ref = _book_side_price(latest, "best_ask", tick_price)
            sell_ref = _book_side_price(latest, "best_bid", tick_price)
            limit_up = _tick_value(tick, "limit_up")
            limit_down = _tick_value(tick, "limit_down")

            frames = tuple(ring.series(code, limit=lookback) or ())
            feature_frames = [feature_frame_from_ring_entry(item) for item in frames]
            features = compute_features(
                code,
                now,
                feature_frames,
                temperature=_temperature_for_code(temperature, code),
            )
            evaluations += 1
            entry_outcome = (
                condition_outcome(entry_when, features)
                if entry_when is not None
                else "false"
            )
            exit_outcome = (
                condition_outcome(exit_when, features)
                if exit_when is not None
                else "false"
            )
            market_ctx = build_market_ctx(
                temperature=temperature,
                code=code,
                features=features,
                temperature_gaps=temperature_gaps or (),
                frame_lookback_seconds=float(settings.strategy_frame_lookback_seconds),
            )
            quote_snap = _quote_snapshot(latest)
            frame_as_of = _asset_as_of(latest, tick, now)

            # ---- 入场评估（leg b） ----
            if entry_when is not None and not in_window:
                await _skip("window_closed", code)
            elif in_window and entry_outcome == "unknown":
                await _skip(
                    "feature_unknown", code, {"missing": _missing_temperature_names(features)}
                )
            if in_window and entry_when is not None and entry_outcome == "true":
                if entries_today >= max_entries:
                    await _skip(
                        "daily_limit",
                        code,
                        {"entries": entries_today, "max_entries": max_entries},
                        aggregate=True,
                    )
                elif orders_today >= max_orders:
                    await _skip(
                        "daily_orders_limit",
                        code,
                        {"orders": orders_today, "max_orders": max_orders},
                        aggregate=True,
                    )
                elif limit_up is not None and buy_ref >= limit_up:
                    await _skip(
                        "limit_up",
                        code,
                        {"price": str(buy_ref), "limit_up": str(limit_up)},
                    )
                elif await facts.has_open_strategy_order(
                    rule.account_id, version_id, code=code, side="buy"
                ):
                    await _skip("order_in_flight", code)
                else:
                    intent_price = resolve_limit_price(
                        Side.BUY, buy_ref, entry_offset, limit_up, limit_down
                    )
                    if intent_price <= 0:
                        await _skip("limit_up", code)
                    else:
                        account = await facts.account_snapshot(rule.account_id)
                        equity = _dec(account.get("equity")) if account else None
                        available = (
                            _dec(account.get("available_cash")) or Decimal(0)
                            if account
                            else Decimal(0)
                        )
                        qty = plan_buy_qty(
                            equity, intent_price, sizing_pct or 0, code, available
                        )
                        if qty > 0:
                            snapshot = build_shadow_snapshot(
                                quote=quote_snap,
                                features=features,
                                market_ctx=market_ctx,
                                decision={
                                    "leg": "b",
                                    "rule_key": rule.rule_key,
                                    "version": version.version,
                                    "spec_hash": (version.spec_hash or "")[:12],
                                    "entry_window": entry_window,
                                },
                                shadow_mode=False,
                            )
                            result = await self._fire(
                                rule=rule,
                                version=version,
                                code=code,
                                leg="b",
                                spec=spec,
                                features=features,
                                snapshot=snapshot,
                                ref_price=buy_ref,
                                intent_price=intent_price,
                                intent_qty=qty,
                                sizing_pct=sizing_pct,
                                trade_date=trade_date,
                                max_rejects_per_day=max_rejects,
                                now=now,
                                as_of=frame_as_of,
                            )
                            orders_today += (
                                1
                                if result.status not in ("skipped", "deferred")
                                else 0
                            )
                            if result.status == "placed":
                                entries_today += 1
                                live.placed += 1
                                self._bump(stats, "placed")
                            elif result.status == "auto_stopped":
                                self._bump(stats, "rejected")
                                self._bump(stats, "auto_stopped")
                                live.rejected += 1
                                live.auto_stopped += 1
                                stop_version = True
                            elif result.status in ("rejected", "error"):
                                live.rejected += 1
                                self._bump(stats, "rejected")
                            elif result.status == "deferred":
                                live.deferred += 1
                            elif result.status == "skipped":
                                skipped_reason = result.skip_reason or "claim_skipped"
                                live.skip(skipped_reason)
                                await repo.add_skip_stat(
                                    version_id=version_id,
                                    trade_date=trade_date,
                                    reason=skipped_reason,
                                    count=1,
                                    first_at=now,
                                    last_at=now,
                                    sample=truncate_skip_sample({"code": code}),
                                    now=now,
                                )
            if stop_version:
                break

            # ---- 退出评估（leg s 条件退出 / leg x 时间退出） ----
            cond_exit = exit_when is not None and exit_outcome == "true"
            time_exit = exit_time_due and exit_time is not None
            if exit_when is not None and exit_outcome == "unknown" and not time_exit:
                # 条件未知且未到时间退出 → 记 feature_unknown(stage=exit)，不触发退出
                await _skip("feature_unknown", code, {"stage": "exit"})
                continue
            if not (cond_exit or time_exit):
                continue
            leg = "s" if cond_exit else "x"
            position = await repo.fetch_position(version_id, code)
            if position is None or int(position.get("qty") or 0) <= 0:
                await _skip("no_position", code)
                continue
            trading_pos = await facts.trading_position(rule.account_id, code)
            sellable_raw = (
                int(trading_pos.get("sellable_qty") or 0) if trading_pos else 0
            )
            sellable = sellable_attributed_qty(int(position["qty"]), sellable_raw)
            if sellable <= 0:
                await _skip(
                    "t1_locked"
                    if trading_pos is not None and int(trading_pos.get("qty_total") or 0) > 0
                    else "no_position",
                    code,
                )
                continue
            if limit_down is not None and sell_ref <= limit_down:
                await _skip(
                    "limit_down",
                    code,
                    {"price": str(sell_ref), "limit_down": str(limit_down)},
                )
                continue
            if orders_today >= max_orders:
                await _skip(
                    "daily_orders_limit",
                    code,
                    {"orders": orders_today, "max_orders": max_orders},
                    aggregate=True,
                )
                continue
            if await facts.has_open_strategy_order(
                rule.account_id, version_id, code=code, side="sell"
            ):
                await _skip("order_in_flight", code)
                continue
            exit_price = resolve_limit_price(
                Side.SELL, sell_ref, exit_offset, limit_up, limit_down
            )
            exit_qty = plan_sell_qty(int(position["qty"]), sellable)
            if exit_price <= 0 or exit_qty <= 0:
                await _skip("t1_locked", code)
                continue
            snapshot = build_shadow_snapshot(
                quote=quote_snap,
                features=features,
                market_ctx=market_ctx,
                decision={
                    "leg": leg,
                    "rule_key": rule.rule_key,
                    "version": version.version,
                    "spec_hash": (version.spec_hash or "")[:12],
                    "exit_time": exit_time,
                },
                shadow_mode=False,
            )
            result = await self._fire(
                rule=rule,
                version=version,
                code=code,
                leg=leg,
                spec=spec,
                features=features,
                snapshot=snapshot,
                ref_price=sell_ref,
                intent_price=exit_price,
                intent_qty=exit_qty,
                sizing_pct=sizing_pct,
                trade_date=trade_date,
                max_rejects_per_day=max_rejects,
                now=now,
                as_of=frame_as_of,
            )
            if result.status not in ("skipped", "deferred"):
                orders_today += 1
            if result.status == "placed":
                live.placed += 1
                self._bump(stats, "placed")
            elif result.status == "auto_stopped":
                self._bump(stats, "rejected")
                self._bump(stats, "auto_stopped")
                live.rejected += 1
                live.auto_stopped += 1
                stop_version = True
            elif result.status in ("rejected", "error"):
                live.rejected += 1
                self._bump(stats, "rejected")
            elif result.status == "deferred":
                live.deferred += 1
            elif result.status == "skipped":
                skipped_reason = result.skip_reason or "claim_skipped"
                live.skip(skipped_reason)
                await repo.add_skip_stat(
                    version_id=version_id,
                    trade_date=trade_date,
                    reason=skipped_reason,
                    count=1,
                    first_at=now,
                    last_at=now,
                    sample=truncate_skip_sample({"code": code}),
                    now=now,
                )

        for reason, count in aggregated_skips.items():
            if count <= 0:
                continue
            sample_agg = dict(aggregated_samples.get(reason, {}))
            sample_agg["count"] = count
            await repo.add_skip_stat(
                version_id=version_id,
                trade_date=trade_date,
                reason=reason,
                count=count,
                first_at=now,
                last_at=now,
                sample=truncate_skip_sample(sample_agg),
                now=now,
            )
        if deferred:
            live.deferred += 1
            self._bump(stats, "deferred_versions")
        live.evaluations += evaluations
        if evaluated_codes > 0 or gap_ticks > 0:
            elapsed_ms = int(max(0.0, monotonic() - started) * 1000)
            async with self._session_scope() as session:
                repo_s = self._make_repo(session)
                await repo_s.add_live_daily_stats(
                    version_id=version_id,
                    trade_date=trade_date,
                    evaluations=evaluations,
                    evaluated_codes=evaluated_codes,
                    gap_ticks=gap_ticks,
                    duration_ms=elapsed_ms,
                    now=now,
                )
                await session.commit()
        self._bump(stats, "evaluations", evaluations)
        return live


__all__ = [
    "AUTO_STOP_ACTOR_ID",
    "LEG_LABELS",
    "STRATEGY_ORDER_PRIORITY",
    "STRATEGY_ORIGIN",
    "STRATEGY_SESSION_ACCESS",
    "LiveStats",
    "StrategyRuleLiveExecutor",
]
