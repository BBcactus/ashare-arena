"""策略试验预算用例（`docs/trial-budget.md`）。

把「小仓试错、亏损有界、赢了再放大」做成现有模拟账户上的**约束配置 + 状态机**：

- 预算不建资金池、不改账户分配/本金/账本；只按账户 + 打法版本配置上限。
- 默认不自动创建：由 agent（仅自己归属账户）/ 用户（仅自己账户）/ admin 显式创建，
  写操作全部落审计（路由层）并写追加式状态事件（本层）；创建支持幂等键。
- 达到上限只停用该试验（active → exhausted / expired），不影响账户其它打法与正常交易。
- 评价只给建议（continue / scale_up / pause / retire），不自动改预算、不强制交易、
  不按单笔盈亏下结论；数据不足/回放不可用显式进 `gaps`。
"""

from __future__ import annotations

import builtins
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from uuid import UUID

from app.shared.kernel.errors import (
    Conflict,
    DomainError,
    Forbidden,
    InvalidArgument,
)
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.trace import get_trace_id
from app.strategy.application.journal import JournalStats, JournalViewer
from app.strategy.domain.counterfactual import CN_TZ
from app.strategy.domain.errors import (
    PlaybookNotFound,
    TrialBudgetIdempotencyConflict,
    TrialBudgetNotFound,
)
from app.strategy.domain.trial_budget import (
    BUDGET_STATUSES,
    EDITABLE_STATUSES,
    MAX_IDEMPOTENCY_LENGTH,
    TrialBudget,
    compute_budget_metrics,
    validate_budget_fields,
    validate_reason,
    validate_update_fields,
)
from app.strategy.domain.trial_evaluation import (
    EvaluationPolicy,
    build_cash_and_idle_metrics,
    build_logged_playbook_group,
    evaluate_trial,
    parse_policy,
)

EVIDENCE = "strategy.trial_budget（docs/trial-budget.md）"
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
REPLAY_WINDOW_DAYS = 27
MAX_REPLAY_CODES = 20


class TrialBudgetRepositoryPort(Protocol):
    async def create(
        self,
        budget: TrialBudget,
        *,
        actor_type: str,
        actor_id: str,
        trace_id: str | None = None,
    ) -> TrialBudget: ...

    async def get(self, budget_id: int) -> TrialBudget | None: ...

    async def get_for_update(self, budget_id: int) -> TrialBudget | None: ...

    async def find_by_idempotency(
        self, account_id: UUID, idempotency_key: str
    ) -> TrialBudget | None: ...

    async def list(
        self,
        *,
        account_ids: builtins.list[UUID] | None = None,
        account_id: UUID | None = None,
        agent_id: UUID | None = None,
        user_id: UUID | None = None,
        playbook_key: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> builtins.list[TrialBudget]: ...

    async def count(
        self,
        *,
        account_ids: builtins.list[UUID] | None = None,
        account_id: UUID | None = None,
        agent_id: UUID | None = None,
        user_id: UUID | None = None,
        playbook_key: str | None = None,
        status: str | None = None,
    ) -> int: ...

    async def update_fields(
        self, budget_id: int, updates: dict[str, Any], *, now: datetime
    ) -> TrialBudget | None: ...

    async def add_event(
        self,
        budget_id: int,
        *,
        event_type: str,
        from_status: str | None,
        to_status: str,
        reason_code: str | None,
        reason: str | None,
        evidence: dict[str, Any],
        as_of: datetime,
        actor_type: str,
        actor_id: str,
        trace_id: str | None = None,
    ) -> None: ...

    async def list_events(
        self, budget_id: int, *, limit: int = 100
    ) -> builtins.list[dict[str, Any]]: ...

    async def expire_if_due(self, budget_id: int, *, now: datetime) -> bool: ...

    async def expire_due_budgets(
        self,
        *,
        account_ids: builtins.list[UUID] | None = None,
        account_id: UUID | None = None,
        agent_id: UUID | None = None,
        user_id: UUID | None = None,
        playbook_key: str | None = None,
        now: datetime,
    ) -> int: ...

    async def lock_account(self, account_id: UUID) -> bool: ...

    async def cancel_open_buy_orders(
        self,
        *,
        account_id: UUID,
        trial_budget_id: int,
        now: datetime,
        reason: str,
    ) -> builtins.list[int]: ...

    async def rollback(self) -> None: ...


class TrialBudgetFactsPort(Protocol):
    async def account_snapshot(self, account_id: UUID) -> dict[str, Any] | None: ...

    async def marks_for_account(self, account_id: UUID) -> dict[str, float | None]: ...

    async def account_agent_ids(self, account_id: UUID) -> builtins.list[UUID]: ...

    async def account_owned_by_agent(self, account_id: UUID, agent_id: UUID) -> bool: ...

    async def account_owned_by_user(self, account_id: UUID, user_id: UUID) -> bool: ...

    async def agent_owned_by_user(self, agent_id: UUID, user_id: UUID) -> bool: ...

    async def accessible_account_ids(
        self,
        *,
        viewer_kind: str,
        agent_id: UUID | None,
        user_id: UUID | None,
    ) -> builtins.list[UUID] | None: ...

    async def trial_trades(
        self, account_id: UUID, trial_budget_id: int
    ) -> builtins.list[dict[str, Any]]: ...

    async def trial_pending_buys(
        self, account_id: UUID, trial_budget_id: int
    ) -> builtins.list[dict[str, Any]]: ...

    async def equity_curve(
        self, account_id: UUID, *, limit: int = 60
    ) -> builtins.list[dict[str, Any]]: ...

    async def playbook_current_version(self, playbook_key: str) -> int | None: ...

    async def playbook_version_exists(self, playbook_key: str, version: int) -> bool: ...


class ReplayRunnerPort(Protocol):
    async def execute(self, payload: Any) -> ToolResult: ...


# ------------------------------------------------------------------ 权限


async def _can_access(
    budget: TrialBudget, viewer: JournalViewer, facts: TrialBudgetFactsPort
) -> bool:
    if viewer.kind == "admin":
        return True
    if viewer.kind == "agent":
        if viewer.agent_id is None:
            return False
        if budget.agent_id != viewer.agent_id:
            return False
        return await facts.account_owned_by_agent(budget.account_id, viewer.agent_id)
    if viewer.kind == "owner":
        if viewer.user_id is None:
            return False
        if budget.user_id is not None and budget.user_id == viewer.user_id:
            return True
        return await facts.account_owned_by_user(budget.account_id, viewer.user_id)
    return False


def _authorize_resolution(viewer: JournalViewer) -> None:
    if viewer.kind == "agent" and viewer.agent_id is None:
        raise Forbidden("agent 凭证未解析到 agent", code="strategy.trial_budget.forbidden")
    if viewer.kind == "owner" and viewer.user_id is None:
        raise Forbidden("用户凭证未解析到用户", code="strategy.trial_budget.forbidden")
    if viewer.kind not in ("admin", "agent", "owner"):
        raise Forbidden("未知调用者类型", code="strategy.trial_budget.forbidden")


def _actor_type(viewer: JournalViewer) -> str:
    return viewer.kind if viewer.kind in ("admin", "agent", "owner") else "admin"


def _actor_id(viewer: JournalViewer) -> str:
    if viewer.kind == "agent" and viewer.agent_id is not None:
        return str(viewer.agent_id)
    if viewer.kind == "owner" and viewer.user_id is not None:
        return f"user:{viewer.user_id}"
    return viewer.label or viewer.kind


async def _resolve_create_agent(
    viewer: JournalViewer,
    facts: TrialBudgetFactsPort,
    account_id: UUID,
    requested_agent_id: UUID | None,
) -> tuple[UUID, UUID | None]:
    """解析创建归属并校验账户权限；返回 (agent_id, user_id)。"""
    _authorize_resolution(viewer)
    snapshot = await facts.account_snapshot(account_id)
    if snapshot is None:
        raise TrialBudgetNotFound(
            "账户不存在", detail={"account_id": str(account_id)}
        )
    if viewer.kind == "agent":
        assert viewer.agent_id is not None
        if not await facts.account_owned_by_agent(account_id, viewer.agent_id):
            raise Forbidden(
                "只能为自己归属的账户创建试验预算",
                code="strategy.trial_budget.account_forbidden",
                detail={"account_id": str(account_id)},
            )
        agent_id = viewer.agent_id
        if requested_agent_id is not None and requested_agent_id != agent_id:
            raise Forbidden(
                "agent 只能以自己名义创建试验预算",
                code="strategy.trial_budget.agent_forbidden",
                detail={"agent_id": str(requested_agent_id)},
            )
        return agent_id, viewer.user_id
    if viewer.kind == "owner":
        assert viewer.user_id is not None
        if not await facts.account_owned_by_user(account_id, viewer.user_id):
            raise Forbidden(
                "只能为自己名下账户创建试验预算",
                code="strategy.trial_budget.account_forbidden",
                detail={"account_id": str(account_id)},
            )
    account_agents = await facts.account_agent_ids(account_id)
    if requested_agent_id is not None:
        if requested_agent_id not in account_agents:
            raise InvalidArgument(
                "agent 不归属于该账户",
                code="strategy.trial_budget.agent_not_owned",
                detail={"agent_id": str(requested_agent_id)},
            )
        return requested_agent_id, viewer.user_id
    owner_agent = snapshot.get("owner_agent_id")
    if owner_agent is not None and owner_agent in account_agents:
        return owner_agent, viewer.user_id
    if account_agents:
        return account_agents[0], viewer.user_id
    raise InvalidArgument(
        "账户尚未绑定任何 agent，无法归属试验预算",
        code="strategy.trial_budget.account_agent_required",
        detail={"account_id": str(account_id)},
    )


# ------------------------------------------------------------------ 指标


def _cn_now() -> datetime:
    return datetime.now(UTC)


def _cn_date(moment: datetime) -> Any:
    return moment.astimezone(CN_TZ).date()


def _normalize_trades(trades: builtins.list[dict[str, Any]]) -> builtins.list[dict[str, Any]]:
    out: builtins.list[dict[str, Any]] = []
    for trade in trades:
        item = dict(trade)
        traded_at = item.get("traded_at")
        if isinstance(traded_at, datetime) and traded_at.tzinfo is not None:
            item["traded_at"] = traded_at.astimezone(CN_TZ)
        out.append(item)
    return out


async def _metrics_for(
    budget: TrialBudget, facts: TrialBudgetFactsPort, now: datetime
) -> dict[str, Any]:
    assert budget.id is not None
    trades = await facts.trial_trades(budget.account_id, budget.id)
    marks = await facts.marks_for_account(budget.account_id)
    pending_loader = getattr(facts, "trial_pending_buys", None)
    pending = (
        await pending_loader(budget.account_id, budget.id)
        if callable(pending_loader)
        else []
    )
    return compute_budget_metrics(
        _normalize_trades(trades),
        budget=budget,
        today=_cn_date(now),
        now=now,
        marks=marks,
        pending_buys=pending,
    )


async def _expire_if_due(
    repository: TrialBudgetRepositoryPort, budget_id: int, now: datetime
) -> None:
    fn = getattr(repository, "expire_if_due", None)
    if callable(fn):
        await fn(budget_id, now=now)


async def _replay_created(
    existing: TrialBudget, key: str | None, now: datetime
) -> ToolResult:
    return ok(
        {
            "budget": existing.to_payload(),
            "replayed": True,
            "baseline": {
                "equity": float(existing.baseline_equity),
                "as_of": existing.baseline_as_of.isoformat(),
                "source": "account_snapshot",
            },
            "idempotency_key": key,
        },
        evidence=EVIDENCE,
        as_of=now,
    )


def _order_evidence(metrics: Mapping[str, Any]) -> dict[str, Any]:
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
        "pending_buy_exposure": metrics.get("pending_buy_exposure"),
        "pending_buy_count": metrics.get("pending_buy_count"),
        "unrealized_pnl": metrics.get("unrealized_pnl"),
        "equity_estimate": metrics.get("equity_estimate"),
        "gaps": list(metrics.get("gaps") or []),
    }


def _parse_limit(limit: Any, offset: Any) -> tuple[int, int]:
    try:
        lim = int(limit)
        off = int(offset)
    except (TypeError, ValueError) as exc:
        raise InvalidArgument(
            "limit/offset 需要整数", code="strategy.trial_budget.invalid_pagination"
        ) from exc
    if lim < 1 or lim > MAX_LIMIT or off < 0:
        raise InvalidArgument(
            f"limit 取 1..{MAX_LIMIT}，offset ≥ 0",
            code="strategy.trial_budget.invalid_pagination",
        )
    return lim, off


# ------------------------------------------------------------------ 用例


class CreateTrialBudget:
    """为某账户 + 打法版本新建一笔试验预算（基线权益取账户实时快照，不造数）。"""

    def __init__(self, repository: TrialBudgetRepositoryPort, facts: TrialBudgetFactsPort) -> None:
        self._repository = repository
        self._facts = facts

    async def execute(
        self,
        viewer: JournalViewer,
        *,
        account_id: Any,
        playbook_key: Any,
        name: Any,
        playbook_version: Any = None,
        max_loss_per_trade: Any = None,
        max_daily_loss: Any = None,
        max_cumulative_loss: Any = None,
        max_drawdown_pct: Any = None,
        max_position_pct: Any = None,
        max_trades_total: Any = None,
        max_trades_per_day: Any = None,
        deadline_at: Any = None,
        idempotency_key: Any = None,
        agent_id: Any = None,
        now: datetime | None = None,
    ) -> ToolResult:
        now = now or _cn_now()
        if not isinstance(account_id, UUID):
            try:
                account_id = UUID(str(account_id))
            except (TypeError, ValueError) as exc:
                raise InvalidArgument(
                    "account_id 需要 UUID",
                    code="strategy.trial_budget.invalid_account",
                ) from exc
        requested_agent: UUID | None = None
        if agent_id is not None:
            try:
                requested_agent = (
                    agent_id if isinstance(agent_id, UUID) else UUID(str(agent_id))
                )
            except (TypeError, ValueError) as exc:
                raise InvalidArgument(
                    "agent_id 需要 UUID", code="strategy.trial_budget.invalid_agent"
                ) from exc

        resolved_agent, resolved_user = await _resolve_create_agent(
            viewer, self._facts, account_id, requested_agent
        )

        # 幂等键先于动态校验：相同 key 的重试（即使此刻价格/期限/版本环境已变）
        # 必须返回既有试验重放，而不是报一个校验错误让调用方无所适从。
        key: str | None = None
        if idempotency_key is not None and str(idempotency_key).strip() != "":
            if not isinstance(idempotency_key, str):
                raise InvalidArgument(
                    "idempotency_key 需要字符串",
                    code="strategy.trial_budget.invalid_idempotency_key",
                )
            key = idempotency_key.strip()
            if len(key) > MAX_IDEMPOTENCY_LENGTH:
                raise InvalidArgument(
                    f"idempotency_key 最长 {MAX_IDEMPOTENCY_LENGTH} 字符",
                    code="strategy.trial_budget.invalid_idempotency_key",
                )
        existing = (
            await self._repository.find_by_idempotency(account_id, key) if key else None
        )
        if existing is not None:
            return await _replay_created(existing, key, now)

        fields = validate_budget_fields(
            playbook_key=playbook_key,
            playbook_version=playbook_version,
            name=name,
            max_loss_per_trade=max_loss_per_trade,
            max_daily_loss=max_daily_loss,
            max_cumulative_loss=max_cumulative_loss,
            max_drawdown_pct=max_drawdown_pct,
            max_position_pct=max_position_pct,
            max_trades_total=max_trades_total,
            max_trades_per_day=max_trades_per_day,
            deadline_at=deadline_at,
            now=now,
        )
        # 打法存在性：版本未指定取当前版本；给了版本就校验该版本真实存在。
        current_version = await self._facts.playbook_current_version(fields["playbook_key"])
        if fields["playbook_version"] is None:
            if current_version is None:
                raise PlaybookNotFound(
                    f"打法 {fields['playbook_key']} 不存在",
                    detail={"key": fields["playbook_key"]},
                )
            checked_version = current_version
        else:
            if current_version != fields["playbook_version"] and not await self._facts.playbook_version_exists(
                fields["playbook_key"], fields["playbook_version"]
            ):
                raise InvalidArgument(
                    f"打法 {fields['playbook_key']} 不存在版本 v{fields['playbook_version']}",
                    code="strategy.trial_budget.unknown_playbook_version",
                    detail={
                        "key": fields["playbook_key"],
                        "version": fields["playbook_version"],
                        "current_version": current_version,
                    },
                )
            checked_version = fields["playbook_version"]

        snapshot = await self._facts.account_snapshot(account_id)
        assert snapshot is not None
        if snapshot.get("archived_at") is not None:
            raise InvalidArgument(
                "账户已归档，不能新建试验预算",
                code="strategy.trial_budget.account_archived",
                detail={"account_id": str(account_id)},
            )
        if snapshot.get("unpriced"):
            raise InvalidArgument(
                "账户持仓缺少最新价，无法确定基线权益；请先补全行情后重试",
                code="strategy.trial_budget.account_unpriced",
                detail={"unpriced": list(snapshot["unpriced"])},
            )
        baseline_equity = snapshot.get("equity")
        if baseline_equity is None or float(baseline_equity) <= 0:
            raise InvalidArgument(
                "账户权益无效（≤0 或未知），不能建立试验基线",
                code="strategy.trial_budget.invalid_baseline",
                detail={"equity": baseline_equity},
            )

        from decimal import Decimal

        budget = TrialBudget(
            id=None,
            account_id=account_id,
            agent_id=resolved_agent,
            user_id=resolved_user,
            playbook_key=fields["playbook_key"],
            playbook_version=checked_version,
            name=fields["name"],
            status="active",
            baseline_equity=Decimal(str(baseline_equity)).quantize(Decimal("0.01")),
            baseline_as_of=now,
            max_loss_per_trade=fields["max_loss_per_trade"],
            max_daily_loss=fields["max_daily_loss"],
            max_cumulative_loss=fields["max_cumulative_loss"],
            max_drawdown_pct=fields["max_drawdown_pct"],
            max_position_pct=fields["max_position_pct"],
            max_trades_total=fields["max_trades_total"],
            max_trades_per_day=fields["max_trades_per_day"],
            deadline_at=fields["deadline_at"],
            status_reason=None,
            trigger_evidence={},
            status_changed_at=now,
            idempotency_key=key,
            created_by_type=_actor_type(viewer),
            created_by_id=_actor_id(viewer),
        )
        try:
            saved = await self._repository.create(
                budget,
                actor_type=_actor_type(viewer),
                actor_id=_actor_id(viewer),
                trace_id=get_trace_id(),
            )
        except TrialBudgetIdempotencyConflict:
            rollback = getattr(self._repository, "rollback", None)
            if callable(rollback):
                await rollback()
            concurrent = (
                await self._repository.find_by_idempotency(account_id, key)
                if key
                else None
            )
            if concurrent is not None:
                return await _replay_created(concurrent, key, now)
            raise
        return ok(
            {
                "budget": saved.to_payload(),
                "replayed": False,
                "baseline": {
                    "equity": float(saved.baseline_equity),
                    "as_of": saved.baseline_as_of.isoformat(),
                    "source": "account_snapshot",
                },
                "idempotency_key": key,
            },
            evidence=EVIDENCE,
            as_of=now,
        )


class GetTrialBudget:
    """读一笔试验预算 + 实时指标 + 状态事件轨迹（只读，不改状态）。"""

    def __init__(self, repository: TrialBudgetRepositoryPort, facts: TrialBudgetFactsPort) -> None:
        self._repository = repository
        self._facts = facts

    async def execute(
        self,
        viewer: JournalViewer,
        budget_id: int,
        *,
        include_events: bool = True,
        now: datetime | None = None,
    ) -> ToolResult:
        now = now or _cn_now()
        # 期限先惰性生效：到期后即 expired，读接口不能继续呈现 active
        await _expire_if_due(self._repository, budget_id, now)
        budget = await self._repository.get(budget_id)
        if budget is None or not await _can_access(budget, viewer, self._facts):
            raise TrialBudgetNotFound(
                f"试验预算 {budget_id} 不存在，或不属于当前账户范围",
                detail={"budget_id": budget_id},
            )
        metrics = await _metrics_for(budget, self._facts, now)
        events = (
            await self._repository.list_events(budget.id or budget_id, limit=100)
            if include_events
            else []
        )
        payload: dict[str, Any] = {
            "budget": budget.to_payload(),
            "metrics": metrics,
            "gaps": list(metrics.get("gaps") or []),
        }
        if include_events:
            payload["events"] = events
        return ok(payload, evidence=EVIDENCE, as_of=now)


class ListTrialBudgets:
    """按调用者可见范围列试验预算。"""

    def __init__(self, repository: TrialBudgetRepositoryPort, facts: TrialBudgetFactsPort) -> None:
        self._repository = repository
        self._facts = facts

    async def execute(
        self,
        viewer: JournalViewer,
        *,
        account_id: Any = None,
        agent_id: Any = None,
        playbook_key: Any = None,
        status: Any = None,
        limit: Any = DEFAULT_LIMIT,
        offset: Any = 0,
        now: datetime | None = None,
    ) -> ToolResult:
        now = now or _cn_now()
        _authorize_resolution(viewer)
        lim, off = _parse_limit(limit, offset)
        checked_account: UUID | None = None
        if account_id is not None:
            try:
                checked_account = (
                    account_id if isinstance(account_id, UUID) else UUID(str(account_id))
                )
            except (TypeError, ValueError) as exc:
                raise InvalidArgument(
                    "account_id 需要 UUID", code="strategy.trial_budget.invalid_account"
                ) from exc
        checked_agent: UUID | None = None
        if agent_id is not None:
            try:
                checked_agent = agent_id if isinstance(agent_id, UUID) else UUID(str(agent_id))
            except (TypeError, ValueError) as exc:
                raise InvalidArgument(
                    "agent_id 需要 UUID", code="strategy.trial_budget.invalid_agent"
                ) from exc
        checked_key: str | None = None
        if playbook_key is not None and str(playbook_key).strip() != "":
            from app.strategy.domain.models import validate_playbook_key

            checked_key = validate_playbook_key(playbook_key)
        checked_status: str | None = None
        if status is not None and str(status).strip() != "":
            checked_status = str(status).strip()
            if checked_status not in BUDGET_STATUSES:
                raise InvalidArgument(
                    f"status 只支持 {', '.join(BUDGET_STATUSES)}",
                    code="strategy.trial_budget.invalid_status",
                    detail={"status": checked_status},
                )

        account_ids = await self._facts.accessible_account_ids(
            viewer_kind=viewer.kind, agent_id=viewer.agent_id, user_id=viewer.user_id
        )
        if viewer.kind == "agent":
            if viewer.agent_id is None:
                raise Forbidden("agent 凭证未解析到 agent", code="strategy.trial_budget.forbidden")
            if checked_agent is not None and checked_agent != viewer.agent_id:
                raise Forbidden(
                    "agent 只能查看自己的试验预算",
                    code="strategy.trial_budget.forbidden_agent",
                    detail={"agent_id": str(checked_agent)},
                )
            checked_agent = viewer.agent_id
        if viewer.kind == "owner" and checked_agent is not None:
            # owner 的 agent_id 过滤必须落在自己名下的 agent 上，不能越权也不能被忽略
            owns_agent = getattr(self._facts, "agent_owned_by_user", None)
            if callable(owns_agent) and not await owns_agent(checked_agent, viewer.user_id):
                raise Forbidden(
                    "无权按该 agent 过滤试验预算",
                    code="strategy.trial_budget.forbidden_agent",
                    detail={"agent_id": str(checked_agent)},
                )
        if checked_account is not None and account_ids is not None and checked_account not in account_ids:
            raise Forbidden(
                "无权查看该账户的试验预算",
                code="strategy.trial_budget.account_forbidden",
                detail={"account_id": str(checked_account)},
            )
        expire_many = getattr(self._repository, "expire_due_budgets", None)
        if callable(expire_many):
            await expire_many(
                account_ids=account_ids,
                account_id=checked_account,
                agent_id=checked_agent,
                playbook_key=checked_key,
                now=now,
            )
        if account_ids is not None and not account_ids:
            items: list[dict[str, Any]] = []
            total = 0
        else:
            budgets = await self._repository.list(
                account_ids=account_ids,
                account_id=checked_account,
                agent_id=checked_agent,
                playbook_key=checked_key,
                status=checked_status,
                limit=lim,
                offset=off,
            )
            total = await self._repository.count(
                account_ids=account_ids,
                account_id=checked_account,
                agent_id=checked_agent,
                playbook_key=checked_key,
                status=checked_status,
            )
            items = [b.to_payload() for b in budgets]
        return ok(
            {
                "items": items,
                "count": len(items),
                "total": total,
                "limit": lim,
                "offset": off,
                "has_more": off + len(items) < total,
                "scope": {
                    "viewer_kind": viewer.kind,
                    "account_ids": [str(a) for a in account_ids] if account_ids is not None else None,
                },
            },
            evidence=EVIDENCE,
            as_of=now,
        )


class UpdateTrialBudget:
    """调整可编辑状态（active/paused）的试验参数；终态不可复活。"""

    def __init__(self, repository: TrialBudgetRepositoryPort, facts: TrialBudgetFactsPort) -> None:
        self._repository = repository
        self._facts = facts

    async def execute(
        self,
        viewer: JournalViewer,
        budget_id: int,
        *,
        reason: Any = None,
        now: datetime | None = None,
        **fields: Any,
    ) -> ToolResult:
        now = now or _cn_now()
        # 到期先生效：过期预算不能再通过 Update 延期或改限复活
        await _expire_if_due(self._repository, budget_id, now)
        budget = await self._repository.get_for_update(budget_id)
        if budget is None or not await _can_access(budget, viewer, self._facts):
            raise TrialBudgetNotFound(
                f"试验预算 {budget_id} 不存在，或不属于当前账户范围",
                detail={"budget_id": budget_id},
            )
        if budget.status not in EDITABLE_STATUSES:
            raise Conflict(
                f"试验预算已处于终态（{budget.status}），不可再调整；请另建新试验",
                code="strategy.trial_budget.not_editable",
                detail={"budget_id": budget_id, "status": budget.status},
            )
        checked_reason = validate_reason(reason) if reason is not None else None
        allowed = {
            "name",
            "max_loss_per_trade",
            "max_daily_loss",
            "max_cumulative_loss",
            "max_drawdown_pct",
            "max_position_pct",
            "max_trades_total",
            "max_trades_per_day",
            "deadline_at",
            "playbook_version",
        }
        unknown = sorted(set(fields) - allowed)
        if unknown:
            raise InvalidArgument(
                f"不支持调整的字段: {', '.join(unknown)}",
                code="strategy.trial_budget.invalid_field",
                detail={"fields": unknown},
            )
        updates = validate_update_fields(now=now, **fields)
        if not updates:
            raise InvalidArgument(
                "至少提供一个要调整的字段", code="strategy.trial_budget.empty_update"
            )
        if "playbook_version" in updates and updates["playbook_version"] is not None:
            version = updates["playbook_version"]
            if await self._facts.playbook_current_version(budget.playbook_key) != version and not await self._facts.playbook_version_exists(
                budget.playbook_key, version
            ):
                raise InvalidArgument(
                    f"打法 {budget.playbook_key} 不存在版本 v{version}",
                    code="strategy.trial_budget.unknown_playbook_version",
                    detail={"key": budget.playbook_key, "version": version},
                )
        # 合并后仍要至少有一条上限（避免把预算改成「无界」而不自知）
        merged = {
            key: updates.get(key, getattr(budget, key))
            for key in (
                "max_loss_per_trade",
                "max_daily_loss",
                "max_cumulative_loss",
                "max_drawdown_pct",
                "max_position_pct",
                "max_trades_total",
                "max_trades_per_day",
                "deadline_at",
            )
        }
        if all(value is None for value in merged.values()):
            raise InvalidArgument(
                "至少保留一条试验上限（金额/回撤/仓位/次数/期限之一）",
                code="strategy.trial_budget.no_limits",
            )
        previous_values = {
            key: _jsonable(getattr(budget, key)) for key in updates
        }
        new_values = {
            key: _jsonable(value) for key, value in updates.items() if key != "updated_at"
        }
        updated = await self._repository.update_fields(
            budget_id, {**updates, "updated_at": now}, now=now
        )
        assert updated is not None
        await self._repository.add_event(
            budget_id,
            event_type="updated",
            from_status=budget.status,
            to_status=updated.status,
            reason_code="manual_update",
            reason=checked_reason,
            evidence={
                "changed_fields": sorted(updates),
                "previous_values": previous_values,
                "new_values": new_values,
            },
            as_of=now,
            actor_type=_actor_type(viewer),
            actor_id=_actor_id(viewer),
            trace_id=get_trace_id(),
        )
        return ok(
            {"budget": updated.to_payload(), "changed_fields": sorted(updates)},
            evidence=EVIDENCE,
            as_of=now,
        )


def _jsonable(value: Any) -> Any:
    from datetime import datetime as _dt
    from decimal import Decimal as _Dec

    if isinstance(value, _dt):
        return value.isoformat()
    if isinstance(value, _Dec):
        return float(value)
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


class PauseTrialBudget:
    """手动暂停试验（active → paused）：可逆，不影响账户其它打法。"""

    def __init__(self, repository: TrialBudgetRepositoryPort, facts: TrialBudgetFactsPort) -> None:
        self._repository = repository
        self._facts = facts

    async def execute(
        self,
        viewer: JournalViewer,
        budget_id: int,
        *,
        reason: Any,
        now: datetime | None = None,
    ) -> ToolResult:
        return await _transition(
            self._repository,
            self._facts,
            viewer,
            budget_id,
            target="paused",
            reason=reason,
            now=now or _cn_now(),
            allowed_from=("active", "paused"),
            event_type="paused",
            reason_code="manual_pause",
        )


class ResumeTrialBudget:
    """恢复暂停的试验（paused → active）。"""

    def __init__(self, repository: TrialBudgetRepositoryPort, facts: TrialBudgetFactsPort) -> None:
        self._repository = repository
        self._facts = facts

    async def execute(
        self,
        viewer: JournalViewer,
        budget_id: int,
        *,
        reason: Any = None,
        now: datetime | None = None,
    ) -> ToolResult:
        return await _transition(
            self._repository,
            self._facts,
            viewer,
            budget_id,
            target="active",
            reason=reason,
            now=now or _cn_now(),
            allowed_from=("paused", "active"),
            event_type="resumed",
            reason_code="manual_resume",
        )


class RetireTrialBudget:
    """手动退役试验（active/paused → retired，终态，写原因）。"""

    def __init__(self, repository: TrialBudgetRepositoryPort, facts: TrialBudgetFactsPort) -> None:
        self._repository = repository
        self._facts = facts

    async def execute(
        self,
        viewer: JournalViewer,
        budget_id: int,
        *,
        reason: Any,
        now: datetime | None = None,
    ) -> ToolResult:
        return await _transition(
            self._repository,
            self._facts,
            viewer,
            budget_id,
            target="retired",
            reason=reason,
            now=now or _cn_now(),
            allowed_from=("active", "paused", "retired"),
            event_type="retired",
            reason_code="manual_retire",
            require_reason=True,
        )


async def _transition(
    repository: TrialBudgetRepositoryPort,
    facts: TrialBudgetFactsPort,
    viewer: JournalViewer,
    budget_id: int,
    *,
    target: str,
    reason: Any,
    now: datetime,
    allowed_from: tuple[str, ...],
    event_type: str,
    reason_code: str,
    require_reason: bool = False,
) -> ToolResult:
    initial = await repository.get(budget_id)
    if initial is None or not await _can_access(initial, viewer, facts):
        raise TrialBudgetNotFound(
            f"试验预算 {budget_id} 不存在，或不属于当前账户范围",
            detail={"budget_id": budget_id},
        )
    # 手动状态迁移与交易冻结/在途买单使用同一账户锁序（advisory → 行锁）
    locker = getattr(repository, "lock_account", None)
    if callable(locker):
        await locker(initial.account_id)
    await _expire_if_due(repository, budget_id, now)
    budget = await repository.get_for_update(budget_id)
    if budget is None or not await _can_access(budget, viewer, facts):
        raise TrialBudgetNotFound(
            f"试验预算 {budget_id} 不存在，或不属于当前账户范围",
            detail={"budget_id": budget_id},
        )
    checked_reason = validate_reason(reason, required=require_reason or event_type == "paused")
    if budget.status == target:
        # 幂等：重复请求不写重复事件；仍补一次在途买单清理（停用类目标）
        cancelled: list[int] = []
        if target in ("paused", "retired"):
            cancel = getattr(repository, "cancel_open_buy_orders", None)
            if callable(cancel):
                cancelled = await cancel(
                    account_id=budget.account_id,
                    trial_budget_id=budget.id or budget_id,
                    now=now,
                    reason=f"trial_budget_{target}:{reason_code}",
                )
        return ok(
            {
                "budget": budget.to_payload(),
                "changed": False,
                "idempotent_replay": True,
                "cancelled_order_ids": cancelled,
            },
            evidence=EVIDENCE,
            as_of=now,
        )
    if budget.status not in allowed_from:
        raise Conflict(
            f"试验预算当前状态 {budget.status} 不能迁移到 {target}",
            code="strategy.trial_budget.invalid_transition",
            detail={
                "budget_id": budget_id,
                "from_status": budget.status,
                "to_status": target,
                "allowed_from": list(allowed_from),
            },
        )
    previous = budget.status
    updated = await repository.update_fields(
        budget_id,
        {
            "status": target,
            "status_reason": checked_reason,
            "status_changed_at": now,
            "updated_at": now,
            "trigger_evidence": {
                "manual": True,
                "from_status": previous,
                "to_status": target,
                "actor_type": _actor_type(viewer),
                "actor_id": _actor_id(viewer),
                "reason": checked_reason,
                "as_of": now.isoformat(),
            },
        },
        now=now,
    )
    assert updated is not None
    await repository.add_event(
        budget_id,
        event_type=event_type,
        from_status=previous,
        to_status=target,
        reason_code=reason_code,
        reason=checked_reason,
        evidence={
            "from_status": previous,
            "to_status": target,
            "actor_type": _actor_type(viewer),
            "actor_id": _actor_id(viewer),
            "reason": checked_reason,
        },
        as_of=now,
        actor_type=_actor_type(viewer),
        actor_id=_actor_id(viewer),
        trace_id=get_trace_id(),
    )
    cancelled = []
    if target in ("paused", "retired"):
        # 停用只停用该试验：同一事务撤销其剩余未成交买单并释放冻结，账户其余交易不受影响
        cancel = getattr(repository, "cancel_open_buy_orders", None)
        if callable(cancel):
            cancelled = await cancel(
                account_id=budget.account_id,
                trial_budget_id=budget.id or budget_id,
                now=now,
                reason=f"trial_budget_{target}:{reason_code}",
            )
    return ok(
        {
            "budget": updated.to_payload(),
            "changed": True,
            "idempotent_replay": False,
            "cancelled_order_ids": cancelled,
        },
        evidence=EVIDENCE,
        as_of=now,
    )


class EvaluateTrialBudget:
    """按样本/风险调整指标/回测/回撤给出「继续/放大/暂停/退役」建议（只读，不改状态）。"""

    def __init__(
        self,
        repository: TrialBudgetRepositoryPort,
        facts: TrialBudgetFactsPort,
        journal_repository: Any,
        journal_facts: Any,
        replay_runner: ReplayRunnerPort | None = None,
    ) -> None:
        self._repository = repository
        self._facts = facts
        self._journal_repository = journal_repository
        self._journal_facts = journal_facts
        self._replay_runner = replay_runner

    async def execute(
        self,
        viewer: JournalViewer,
        budget_id: int,
        *,
        policy: Mapping[str, Any] | None = None,
        include_replay: bool = True,
        now: datetime | None = None,
    ) -> ToolResult:
        now = now or _cn_now()
        checked_policy: EvaluationPolicy = parse_policy(policy)
        await _expire_if_due(self._repository, budget_id, now)
        budget = await self._repository.get(budget_id)
        if budget is None or not await _can_access(budget, viewer, self._facts):
            raise TrialBudgetNotFound(
                f"试验预算 {budget_id} 不存在，或不属于当前账户范围",
                detail={"budget_id": budget_id},
            )
        metrics = await _metrics_for(budget, self._facts, now)
        trades = _normalize_trades(
            await self._facts.trial_trades(budget.account_id, budget.id or budget_id)
        )

        # trade_journal 复盘统计：固定按该预算归属 agent 的范围取（不越权）
        journal_viewer = JournalViewer(
            kind="agent", agent_id=budget.agent_id, user_id=budget.user_id, label="trial_budget"
        )
        journal_info: dict[str, Any] = {"available": False, "version_fallback": False, "gap": None}
        stats: dict[str, Any] | None = None
        try:
            stats_result = await JournalStats(
                self._journal_repository, self._journal_facts
            ).execute(
                journal_viewer,
                by="playbook_version",
                min_sample=checked_policy.min_sample,
                playbook_key=budget.playbook_key,
            )
            stats = stats_result.fact.get("stats") if isinstance(stats_result.fact, Mapping) else None
            journal_info["available"] = True
        except DomainError as exc:
            journal_info["gap"] = f"journal_stats_unavailable: {exc.code}"
        group_info = (
            build_logged_playbook_group(
                stats,
                playbook_key=budget.playbook_key,
                playbook_version=budget.playbook_version,
            )
            if stats is not None
            else None
        )
        journal_group: dict[str, Any] | None = None
        if group_info is not None:
            journal_group = group_info["group"]
            journal_info["version_fallback"] = bool(group_info.get("version_fallback"))

        snapshot = await self._facts.account_snapshot(budget.account_id)
        curve = await self._facts.equity_curve(budget.account_id, limit=60)
        cash_and_idle = build_cash_and_idle_metrics(
            account_snapshot=snapshot,
            equity_curve=curve,
            journal_group=journal_group,
            journal_available=bool(journal_info["available"]),
        )

        replay: dict[str, Any] | None = None
        if include_replay:
            replay = await self._run_replay(budget, trades, now)

        evaluation = evaluate_trial(
            budget=budget.to_payload(),
            metrics=metrics,
            journal_group=journal_group,
            journal_info=journal_info,
            replay=replay,
            cash_and_idle=cash_and_idle,
            policy=checked_policy,
            now=now,
        )
        return ok(
            {
                "budget": budget.to_payload(),
                "metrics": metrics,
                "evaluation": evaluation,
                "gaps": evaluation.get("gaps", []),
            },
            evidence=EVIDENCE,
            as_of=now,
        )

    async def _run_replay(
        self,
        budget: TrialBudget,
        trades: builtins.list[dict[str, Any]],
        now: datetime,
    ) -> dict[str, Any]:
        if self._replay_runner is None:
            return {
                "available": False,
                "gap": "intraday_replay_unavailable",
                "detail": "盘中回放适配器未启用，评价按成交/事后复盘口径回退",
            }
        codes = sorted({str(t.get("code")) for t in trades if t.get("code")})[:MAX_REPLAY_CODES]
        if not codes:
            return {
                "available": False,
                "gap": "replay_codes_unavailable",
                "detail": "试验尚无成交标的，无法发起盘中回放",
            }
        today = _cn_date(now)
        trade_dates = [
            _cn_date(t["traded_at"])
            for t in trades
            if isinstance(t.get("traded_at"), datetime)
        ]
        start = max(min(trade_dates), today - timedelta(days=REPLAY_WINDOW_DAYS)) if trade_dates else today - timedelta(days=REPLAY_WINDOW_DAYS)
        start = min(start, today)
        payload = {
            "start_date": start.isoformat(),
            "end_date": today.isoformat(),
            "codes": codes,
            "strategy": {"kind": "playbook", "playbook_key": budget.playbook_key},
        }
        try:
            result = await self._replay_runner.execute(payload)
        except Exception as exc:  # noqa: BLE001 - 失败显式标注并回退，不伪造
            return {
                "available": False,
                "gap": "intraday_replay_failed",
                "detail": {
                    "error": getattr(exc, "code", type(exc).__name__),
                    "message": getattr(exc, "message", str(exc)),
                },
            }
        if not getattr(result, "ok", False):
            return {
                "available": False,
                "gap": getattr(result, "gap", None) or "intraday_replay_unavailable",
            }
        fact = result.fact if isinstance(result.fact, Mapping) else {}
        summary = fact.get("summary") if isinstance(fact.get("summary"), Mapping) else {}
        if not summary:
            return {
                "available": False,
                "gap": "intraday_replay_summary_missing",
            }
        return {
            "available": True,
            "summary": dict(summary),
            "gap": None,
            "window": {"start_date": payload["start_date"], "end_date": payload["end_date"]},
            "codes": codes,
        }


__all__ = [
    "EVIDENCE",
    "CreateTrialBudget",
    "EvaluateTrialBudget",
    "GetTrialBudget",
    "ListTrialBudgets",
    "PauseTrialBudget",
    "ReplayRunnerPort",
    "ResumeTrialBudget",
    "RetireTrialBudget",
    "TrialBudgetFactsPort",
    "TrialBudgetRepositoryPort",
    "UpdateTrialBudget",
]
