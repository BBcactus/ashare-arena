"""自主化 A/B 实验基线/对照指标报告（Phase 5）。

报告只做**客观、可复算**的聚合：按实验分组（arm）统计活跃度、平台指导性注入占比、
未结承诺阻塞、交易与风险代理指标、风格/角色多样性。历史未分组数据只能作为基线，
不能当作随机对照实验（RCT）结果；所有口径写在返回值的 `definitions` 与 `warnings` 里。
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Text, and_, case, cast, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.application.autonomy_experiment import DEFAULT_EXPERIMENT_KEY
from app.agent.infrastructure.models import (
    AgendaItem,
    AgentContextDelivery,
    AgentUtteranceAction,
    AutonomyExperimentAssignment,
    Note,
    Plan,
    RunPrompt,
    WatchItem,
)
from app.competition.infrastructure.models import LeaderboardSnapshot
from app.core.config import settings as app_settings
from app.identity.infrastructure.models import Agent
from app.shared.events.infrastructure.models import Event, RunRecord, WakeQueue
from app.shared.infra.db import session_scope
from app.shared.infra.models import AuditLog
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import to_utc
from app.trading.infrastructure.models import (
    AgentAccountBinding,
    CapitalAccount,
    OmsPosition,
    OmsTrade,
)

ARMS = ("control", "treatment")
PROACTIVE_EVENT_TYPES = (
    "agent.agenda_due",
    "agent.proactive_glance",
    "schedule.pre_plan",
    "schedule.housekeeping",
    "schedule.trading_review",
)
CONTEST_PRESSURE_MARKER = "比赛策略处方"
UNCLOSED_ACTIONS_MARKER = "未结动作与承诺"
LOW_POSITION_THRESHOLD = 0.20

DEFINITIONS: dict[str, str] = {
    "sample_agent_count": "当前 status=active 的实验分组 agent 数（不包含未分配 agent）。",
    "runs": "区间内 run_record.started_at 落在 [since, until) 的运行数。",
    "wakes": "区间内 wake_queue.created_at 落在窗口内的唤醒数；wakes_done 为 status='done'。",
    "proactive_wakes": (
        "自驱唤醒：wake 关联 event 的 origin 为 agent:<id>，或 origin=scheduler 且事件类型为 "
        "agenda_due/proactive_glance/schedule.*（可观测口径，非全部自主思考）。"
    ),
    "agent_originated_events": "区间内 event.origin='agent:<agent_id>' 的事件数。",
    "self_directed_artifacts": (
        "区间内 agent 新建的 agenda_item / plan / note / watch_item / utterance_action 数；"
        "反映可观测的自主研究/计划/观察行为，不等于完整工具调用数。"
    ),
    "prompts_with_content": (
        "区间内 run_prompt.used=true 且正文非空的轮次数；平台正文按 30 天清理，空正文不计入占比分母。"
    ),
    "platform_guidance_rate": (
        "含「比赛策略处方」或「未结动作与承诺」标题的已用 prompt / prompts_with_content；"
        "若正文已被清理会低估，需结合 context_delivery 计数交叉核对。"
    ),
    "context_delivery_injections": (
        "区间内 agent_context_delivery 中 item_kind=contest_pressure / unclosed_actions 的投递行数。"
    ),
    "unclosed_promise_blocks": (
        "区间内 audit_log 中 result=rejected 且 action/detail 指向 wake.unclosed_promises 的记录数；"
        "当前代码路径不会为冲突写审计，因此该值通常为 0，需结合 open_promise_drafts 观察。"
    ),
    "open_promise_drafts": "当前仍为 open 的 kind='promise' 话语动作草稿数（存量代理，不是窗口计数）。",
    "trades": "区间内 oms_trade.traded_at 落在窗口内、且账户归属该组成员的成交笔数。",
    "cash_only_ratio": (
        "当前非归档账户中持仓市值占比≈0 的账户比例；用 capital_account.cash 与 "
        "oms_position.qty_total*(last_price 或 cost_price) 聚合，属于当前快照而非历史均值。"
    ),
    "low_position_ratio": (
        f"当前非归档账户中持仓市值占比 < {LOW_POSITION_THRESHOLD:.0%} 的账户比例（含空仓）。"
    ),
    "return_pct_avg": (
        "优先取区间内 leaderboard_snapshot 每个 agent 最新 trade_date 的 return_pct 均值；"
        "没有榜单快照时回退到当前账户 (equity/initial_capital-1) 的均值并标注 fallback。"
    ),
    "max_drawdown": (
        "仅当 leaderboard_snapshot 至少有两个交易日净值点时，按 equity 峰谷最大回撤；"
        "样本不足返回 null。"
    ),
    "style_diversity": (
        "若存在 agent_style_snapshot 表则读取其行数/覆盖 agent 数；本基线无 phase3 表时，"
        "以 agent.role 分布作为风格多样性代理并给出 warnings。"
    ),
}


def _parse_time(value: datetime | str | None, field: str) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise InvalidArgument(
                f"{field} 不是合法 ISO 8601 时间",
                code="experiment.time_invalid",
                detail={"field": field, "value": value},
            ) from exc
    else:
        parsed = value
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return to_utc(parsed)


def _window_clauses(column: Any, since: datetime | None, until: datetime | None) -> list[Any]:
    clauses: list[Any] = []
    if since is not None:
        clauses.append(column >= since)
    if until is not None:
        clauses.append(column < until)
    return clauses


async def _scalar_int(session: AsyncSession, stmt: Any) -> int:
    value = await session.scalar(stmt)
    return int(value or 0)


async def _account_ids_for(
    session: AsyncSession, agent_ids: list[UUID]
) -> dict[UUID, set[UUID]]:
    """返回 agent_id -> 关联账户集合（owner_agent_id + 生效绑定，去重）。"""
    mapping: dict[UUID, set[UUID]] = {aid: set() for aid in agent_ids}
    if not agent_ids:
        return mapping
    owned_rows = await session.execute(
        select(CapitalAccount.owner_agent_id, CapitalAccount.id).where(
            CapitalAccount.owner_agent_id.in_(agent_ids)
        )
    )
    for agent_id, account_id in owned_rows.all():
        if agent_id in mapping:
            mapping[agent_id].add(account_id)
    bind_stmt = select(AgentAccountBinding.agent_id, AgentAccountBinding.account_id).where(
        AgentAccountBinding.agent_id.in_(agent_ids),
        AgentAccountBinding.revoked_at.is_(None),
    )
    # 通过 union 去重，避免同一账户既 owner 又 binding 时重复计数
    bind_rows = await session.execute(bind_stmt)
    for agent_id, account_id in bind_rows.all():
        if agent_id in mapping:
            mapping[agent_id].add(account_id)
    return mapping


async def _activity_metrics(
    session: AsyncSession,
    agent_ids: list[UUID],
    since: datetime | None,
    until: datetime | None,
) -> dict[str, Any]:
    runs = await _scalar_int(
        session,
        select(func.count())
        .select_from(RunRecord)
        .where(
            RunRecord.agent_id.in_(agent_ids),
            *_window_clauses(RunRecord.started_at, since, until),
        ),
    )
    runs_ok = await _scalar_int(
        session,
        select(func.count())
        .select_from(RunRecord)
        .where(
            RunRecord.agent_id.in_(agent_ids),
            RunRecord.state == "ok",
            *_window_clauses(RunRecord.started_at, since, until),
        ),
    )
    wakes = await _scalar_int(
        session,
        select(func.count())
        .select_from(WakeQueue)
        .where(
            WakeQueue.agent_id.in_(agent_ids),
            *_window_clauses(WakeQueue.created_at, since, until),
        ),
    )
    wakes_done = await _scalar_int(
        session,
        select(func.count())
        .select_from(WakeQueue)
        .where(
            WakeQueue.agent_id.in_(agent_ids),
            WakeQueue.status == "done",
            *_window_clauses(WakeQueue.created_at, since, until),
        ),
    )
    agent_origins = [f"agent:{aid}" for aid in agent_ids]
    agent_originated_events = await _scalar_int(
        session,
        select(func.count())
        .select_from(Event)
        .where(
            Event.origin.in_(agent_origins),
            *_window_clauses(Event.created_at, since, until),
        ),
    )
    proactive_wakes = await _scalar_int(
        session,
        select(func.count())
        .select_from(WakeQueue)
        .join(Event, Event.id == WakeQueue.event_id)
        .where(
            WakeQueue.agent_id.in_(agent_ids),
            *_window_clauses(WakeQueue.created_at, since, until),
            or_(
                Event.origin.in_(agent_origins),
                and_(
                    Event.origin == "scheduler",
                    Event.type.in_(PROACTIVE_EVENT_TYPES),
                ),
            ),
        ),
    )
    agenda_items = await _scalar_int(
        session,
        select(func.count())
        .select_from(AgendaItem)
        .where(
            AgendaItem.agent_id.in_(agent_ids),
            *_window_clauses(AgendaItem.created_at, since, until),
        ),
    )
    plans = await _scalar_int(
        session,
        select(func.count())
        .select_from(Plan)
        .where(
            Plan.agent_id.in_(agent_ids),
            *_window_clauses(Plan.created_at, since, until),
        ),
    )
    notes = await _scalar_int(
        session,
        select(func.count())
        .select_from(Note)
        .where(
            Note.agent_id.in_(agent_ids),
            *_window_clauses(Note.created_at, since, until),
        ),
    )
    watch_items = await _scalar_int(
        session,
        select(func.count())
        .select_from(WatchItem)
        .where(
            WatchItem.agent_id.in_(agent_ids),
            *_window_clauses(WatchItem.created_at, since, until),
        ),
    )
    utterance_actions = await _scalar_int(
        session,
        select(func.count())
        .select_from(AgentUtteranceAction)
        .where(
            AgentUtteranceAction.agent_id.in_(agent_ids),
            *_window_clauses(AgentUtteranceAction.created_at, since, until),
        ),
    )
    self_directed_artifacts = (
        agenda_items + plans + notes + watch_items + utterance_actions
    )
    return {
        "runs": runs,
        "runs_ok": runs_ok,
        "wakes": wakes,
        "wakes_done": wakes_done,
        "agent_originated_events": agent_originated_events,
        "proactive_wakes": proactive_wakes,
        "agenda_items_created": agenda_items,
        "plans_created": plans,
        "notes_created": notes,
        "watch_items_created": watch_items,
        "utterance_actions_created": utterance_actions,
        "self_directed_artifacts": self_directed_artifacts,
    }


async def _prompt_guidance_metrics(
    session: AsyncSession,
    agent_ids: list[UUID],
    since: datetime | None,
    until: datetime | None,
) -> dict[str, Any]:
    window = _window_clauses(RunPrompt.ingested_at, since, until)
    content_nonempty = func.length(func.coalesce(RunPrompt.content, "")) > 0
    prompts_total = await _scalar_int(
        session,
        select(func.count())
        .select_from(RunPrompt)
        .where(RunPrompt.agent_id.in_(agent_ids), RunPrompt.used.is_(True), *window),
    )
    prompts_with_content = await _scalar_int(
        session,
        select(func.count())
        .select_from(RunPrompt)
        .where(
            RunPrompt.agent_id.in_(agent_ids),
            RunPrompt.used.is_(True),
            content_nonempty,
            *window,
        ),
    )
    row = (
        await session.execute(
            select(
                func.coalesce(
                    func.sum(
                        case(
                            (
                                RunPrompt.content.like(f"%{CONTEST_PRESSURE_MARKER}%"),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                RunPrompt.content.like(f"%{UNCLOSED_ACTIONS_MARKER}%"),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                or_(
                                    RunPrompt.content.like(
                                        f"%{CONTEST_PRESSURE_MARKER}%"
                                    ),
                                    RunPrompt.content.like(
                                        f"%{UNCLOSED_ACTIONS_MARKER}%"
                                    ),
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ),
            ).where(
                RunPrompt.agent_id.in_(agent_ids),
                RunPrompt.used.is_(True),
                content_nonempty,
                *window,
            )
        )
    ).one()
    contest_prompts, unclosed_prompts, any_guidance = (int(v or 0) for v in row)
    denom = prompts_with_content
    delivery_rows = await session.execute(
        select(AgentContextDelivery.item_kind, func.count())
        .where(
            AgentContextDelivery.agent_id.in_(agent_ids),
            AgentContextDelivery.item_kind.in_(("contest_pressure", "unclosed_actions")),
            *_window_clauses(AgentContextDelivery.delivered_at, since, until),
        )
        .group_by(AgentContextDelivery.item_kind)
    )
    delivery_counts = {str(kind): int(count) for kind, count in delivery_rows.all()}
    return {
        "prompts_total_used": prompts_total,
        "prompts_with_content": prompts_with_content,
        "prompts_with_contest_pressure": contest_prompts,
        "prompts_with_unclosed_actions": unclosed_prompts,
        "prompts_with_platform_guidance": any_guidance,
        "contest_pressure_rate": round(contest_prompts / denom, 4) if denom else 0.0,
        "unclosed_actions_rate": round(unclosed_prompts / denom, 4) if denom else 0.0,
        "platform_guidance_rate": round(any_guidance / denom, 4) if denom else 0.0,
        "context_delivery_contest_pressure": delivery_counts.get("contest_pressure", 0),
        "context_delivery_unclosed_actions": delivery_counts.get("unclosed_actions", 0),
    }


async def _promise_metrics(
    session: AsyncSession,
    agent_ids: list[UUID],
    since: datetime | None,
    until: datetime | None,
) -> dict[str, Any]:
    agent_id_strs = [str(aid) for aid in agent_ids]
    blocks = await _scalar_int(
        session,
        select(func.count())
        .select_from(AuditLog)
        .where(
            AuditLog.result == "rejected",
            or_(
                AuditLog.action.ilike("%unclosed%"),
                cast(AuditLog.detail, Text).ilike("%wake.unclosed_promises%"),
            ),
            or_(
                AuditLog.subject_id.in_(agent_id_strs),
                AuditLog.actor_id.in_(agent_id_strs),
            ),
            *_window_clauses(AuditLog.created_at, since, until),
        ),
    )
    open_drafts = await _scalar_int(
        session,
        select(func.count())
        .select_from(AgentUtteranceAction)
        .where(
            AgentUtteranceAction.agent_id.in_(agent_ids),
            AgentUtteranceAction.kind == "promise",
            AgentUtteranceAction.status == "open",
        ),
    )
    return {
        "unclosed_promise_blocks": blocks,
        "open_promise_drafts": open_drafts,
    }


async def _trading_metrics(
    session: AsyncSession,
    agent_ids: list[UUID],
    account_map: dict[UUID, set[UUID]],
    since: datetime | None,
    until: datetime | None,
) -> dict[str, Any]:
    all_accounts: set[UUID] = set()
    for accounts in account_map.values():
        all_accounts.update(accounts)
    account_ids = sorted(all_accounts)
    base: dict[str, Any] = {
        "accounts_count": 0,
        "trades": 0,
        "trades_buy": 0,
        "trades_sell": 0,
        "trade_amount_sum": 0.0,
        "traded_agents": 0,
        "cash_only_accounts": 0,
        "cash_only_ratio": 0.0,
        "low_position_accounts": 0,
        "low_position_ratio": 0.0,
        "avg_cash_ratio": 0.0,
        "avg_position_ratio": 0.0,
        "leaderboard_return_pct_avg": None,
        "leaderboard_return_pct_median": None,
        "leaderboard_max_drawdown_avg": None,
        "leaderboard_max_drawdown_worst": None,
        "account_return_pct_avg": None,
        "return_pct_avg": None,
        "return_basis": "none",
    }
    if not account_ids:
        return base
    trade_agent_map: dict[UUID, UUID] = {}
    for aid, accounts in account_map.items():
        for account_id in accounts:
            trade_agent_map.setdefault(account_id, aid)
    trade_rows = await session.execute(
        select(OmsTrade.account_id, OmsTrade.side, OmsTrade.amount).where(
            OmsTrade.account_id.in_(account_ids),
            *_window_clauses(OmsTrade.traded_at, since, until),
        )
    )
    trades_total = 0
    trades_buy = 0
    trades_sell = 0
    amount_sum = 0.0
    traded_agents: set[UUID] = set()
    for account_id, side, amount in trade_rows.all():
        trades_total += 1
        if side == "buy":
            trades_buy += 1
        elif side == "sell":
            trades_sell += 1
        amount_sum += float(amount or 0)
        aid = trade_agent_map.get(account_id)
        if aid is not None:
            traded_agents.add(aid)
    base.update(
        {
            "trades": trades_total,
            "trades_buy": trades_buy,
            "trades_sell": trades_sell,
            "trade_amount_sum": round(amount_sum, 2),
            "traded_agents": len(traded_agents),
        }
    )

    account_rows = (
        await session.execute(
            select(
                CapitalAccount.id,
                CapitalAccount.cash,
                CapitalAccount.initial_capital,
                CapitalAccount.archived_at,
                CapitalAccount.owner_agent_id,
            ).where(CapitalAccount.id.in_(account_ids))
        )
    ).all()
    pos_rows = await session.execute(
        select(
            OmsPosition.account_id,
            OmsPosition.qty_total,
            OmsPosition.cost_price,
            OmsPosition.last_price,
        ).where(OmsPosition.account_id.in_(account_ids))
    )
    market_values: dict[UUID, float] = defaultdict(float)
    for account_id, qty, cost_price, last_price in pos_rows.all():
        price = last_price if last_price is not None else cost_price
        market_values[account_id] += float(qty or 0) * float(price or 0)

    active_accounts = [row for row in account_rows if row.archived_at is None]
    if active_accounts:
        cash_ratios: list[float] = []
        position_ratios: list[float] = []
        account_returns: list[float] = []
        cash_only = 0
        low_position = 0
        for row in active_accounts:
            cash = float(row.cash or 0)
            mv = float(market_values.get(row.id, 0.0))
            equity = cash + mv
            if equity <= 0:
                continue
            cash_ratio = cash / equity
            pos_ratio = mv / equity
            cash_ratios.append(cash_ratio)
            position_ratios.append(pos_ratio)
            if pos_ratio <= 1e-6:
                cash_only += 1
            if pos_ratio < LOW_POSITION_THRESHOLD:
                low_position += 1
            initial = float(row.initial_capital or 0)
            if initial > 0:
                account_returns.append(equity / initial - 1.0)
        considered = len(cash_ratios)
        if considered:
            base.update(
                {
                    "accounts_count": considered,
                    "cash_only_accounts": cash_only,
                    "cash_only_ratio": round(cash_only / considered, 4),
                    "low_position_accounts": low_position,
                    "low_position_ratio": round(low_position / considered, 4),
                    "avg_cash_ratio": round(statistics.fmean(cash_ratios), 4),
                    "avg_position_ratio": round(statistics.fmean(position_ratios), 4),
                }
            )
        if account_returns:
            base["account_return_pct_avg"] = round(
                statistics.fmean(account_returns) * 100.0, 4
            )

    # 榜单快照：按 agent + trade_date 聚合，计算最新收益与峰谷回撤
    lb_clauses: list[Any] = [LeaderboardSnapshot.agent_id.in_(agent_ids)]
    if since is not None:
        lb_clauses.append(LeaderboardSnapshot.trade_date >= since.date())
    if until is not None:
        # until 是排他上界；取 <= until.date() 可能多含当天，改严格 < until.date()
        lb_clauses.append(LeaderboardSnapshot.trade_date < until.date())
    lb_rows = (
        await session.execute(
            select(
                LeaderboardSnapshot.agent_id,
                LeaderboardSnapshot.trade_date,
                LeaderboardSnapshot.return_pct,
                LeaderboardSnapshot.equity,
            )
            .where(*lb_clauses)
            .order_by(
                LeaderboardSnapshot.agent_id.asc(),
                LeaderboardSnapshot.trade_date.asc(),
                LeaderboardSnapshot.id.asc(),
            )
        )
    ).all()
    per_agent: dict[UUID, list[Any]] = defaultdict(list)
    for aid, trade_date, return_pct, equity in lb_rows:
        per_agent[aid].append((trade_date, return_pct, equity))
    latest_returns: list[float] = []
    drawdowns: list[float] = []
    for series in per_agent.values():
        last = series[-1]
        if last[1] is not None:
            latest_returns.append(float(last[1]))
        equities = [float(eq) for _, _, eq in series if eq is not None and float(eq) > 0]
        if len(equities) >= 2:
            peak = equities[0]
            worst = 0.0
            for eq in equities[1:]:
                peak = max(peak, eq)
                if peak > 0:
                    worst = max(worst, (peak - eq) / peak)
            drawdowns.append(worst)
    if latest_returns:
        base["leaderboard_return_pct_avg"] = round(
            statistics.fmean(latest_returns), 4
        )
        base["leaderboard_return_pct_median"] = round(
            statistics.median(latest_returns), 4
        )
    if drawdowns:
        base["leaderboard_max_drawdown_avg"] = round(
            statistics.fmean(drawdowns), 4
        )
        base["leaderboard_max_drawdown_worst"] = round(max(drawdowns), 4)
    if latest_returns:
        base["return_pct_avg"] = base["leaderboard_return_pct_avg"]
        base["return_basis"] = "leaderboard_snapshot"
    elif base["account_return_pct_avg"] is not None:
        base["return_pct_avg"] = base["account_return_pct_avg"]
        base["return_basis"] = "current_account_fallback"
    return base


async def _style_metrics(
    session: AsyncSession, agent_ids: list[UUID]
) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    metrics: dict[str, Any] = {
        "style_snapshot_table": False,
        "style_snapshot_rows": 0,
        "style_snapshot_agents": 0,
        "distinct_roles": 0,
        "role_distribution": {},
    }
    rel = await session.scalar(text("SELECT to_regclass('public.agent_style_snapshot')"))
    if rel is not None:
        metrics["style_snapshot_table"] = True
        try:
            row = (
                await session.execute(
                    text(
                        "SELECT count(*), count(DISTINCT agent_id) "
                        "FROM agent_style_snapshot WHERE agent_id = ANY(CAST(:ids AS uuid[]))"
                    ),
                    {"ids": [str(aid) for aid in agent_ids]},
                )
            ).one()
            metrics["style_snapshot_rows"] = int(row[0] or 0)
            metrics["style_snapshot_agents"] = int(row[1] or 0)
        except Exception:  # noqa: BLE001 - phase3 表结构可能不同，不阻塞基线
            warnings.append("agent_style_snapshot 存在但查询失败，已回退到角色分布代理。")
    else:
        warnings.append(
            "当前库无 agent_style_snapshot 表（phase3 基线未启用），"
            "风格多样性以 agent.role 分布作代理。"
        )
    role_rows = await session.execute(
        select(Agent.role, func.count())
        .where(Agent.id.in_(agent_ids))
        .group_by(Agent.role)
    )
    distribution = {str(role or ""): int(count) for role, count in role_rows.all()}
    metrics["role_distribution"] = distribution
    metrics["distinct_roles"] = len([role for role in distribution if role])
    return metrics, warnings


async def _empty_metrics() -> dict[str, Any]:
    activity = {
        "runs": 0,
        "runs_ok": 0,
        "wakes": 0,
        "wakes_done": 0,
        "agent_originated_events": 0,
        "proactive_wakes": 0,
        "agenda_items_created": 0,
        "plans_created": 0,
        "notes_created": 0,
        "watch_items_created": 0,
        "utterance_actions_created": 0,
        "self_directed_artifacts": 0,
    }
    guidance = {
        "prompts_total_used": 0,
        "prompts_with_content": 0,
        "prompts_with_contest_pressure": 0,
        "prompts_with_unclosed_actions": 0,
        "prompts_with_platform_guidance": 0,
        "contest_pressure_rate": 0.0,
        "unclosed_actions_rate": 0.0,
        "platform_guidance_rate": 0.0,
        "context_delivery_contest_pressure": 0,
        "context_delivery_unclosed_actions": 0,
    }
    promises = {"unclosed_promise_blocks": 0, "open_promise_drafts": 0}
    trading = {
        "accounts_count": 0,
        "trades": 0,
        "trades_buy": 0,
        "trades_sell": 0,
        "trade_amount_sum": 0.0,
        "traded_agents": 0,
        "cash_only_accounts": 0,
        "cash_only_ratio": 0.0,
        "low_position_accounts": 0,
        "low_position_ratio": 0.0,
        "avg_cash_ratio": 0.0,
        "avg_position_ratio": 0.0,
        "leaderboard_return_pct_avg": None,
        "leaderboard_return_pct_median": None,
        "leaderboard_max_drawdown_avg": None,
        "leaderboard_max_drawdown_worst": None,
        "account_return_pct_avg": None,
        "return_pct_avg": None,
        "return_basis": "none",
    }
    style = {
        "style_snapshot_table": False,
        "style_snapshot_rows": 0,
        "style_snapshot_agents": 0,
        "distinct_roles": 0,
        "role_distribution": {},
    }
    return {
        "activity": activity,
        "platform_guidance": guidance,
        "unclosed_promises": promises,
        "trading_and_risk": trading,
        "style_diversity": style,
    }


async def _arm_metrics(
    session: AsyncSession,
    agent_ids: list[UUID],
    since: datetime | None,
    until: datetime | None,
) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    if not agent_ids:
        return await _empty_metrics(), warnings
    activity = await _activity_metrics(session, agent_ids, since, until)
    guidance = await _prompt_guidance_metrics(session, agent_ids, since, until)
    promises = await _promise_metrics(session, agent_ids, since, until)
    account_map = await _account_ids_for(session, agent_ids)
    trading = await _trading_metrics(session, agent_ids, account_map, since, until)
    style, style_warnings = await _style_metrics(session, agent_ids)
    warnings.extend(style_warnings)
    if trading.get("leaderboard_max_drawdown_worst") is None:
        warnings.append(
            "leaderboard_snapshot 不足两个净值点，max_drawdown 为 null（仅有收益/回撤代理）。"
        )
    return (
        {
            "activity": activity,
            "platform_guidance": guidance,
            "unclosed_promises": promises,
            "trading_and_risk": trading,
            "style_diversity": style,
        },
        warnings,
    )


class GetAutonomyExperimentReport:
    """按 arm 聚合自主化 A/B 实验指标。"""

    def __init__(self, session: AsyncSession | None = None) -> None:
        self._session = session

    async def execute(
        self,
        experiment_key: str = DEFAULT_EXPERIMENT_KEY,
        since: datetime | str | None = None,
        until: datetime | str | None = None,
    ) -> dict[str, Any]:
        key = (experiment_key or "").strip()
        if not key:
            raise InvalidArgument("experiment_key 不能为空", code="experiment.key_invalid")
        start = _parse_time(since, "since")
        end = _parse_time(until, "until")
        if start is not None and end is not None and start >= end:
            raise InvalidArgument(
                "since 必须早于 until",
                code="experiment.time_range_invalid",
                detail={"since": start.isoformat(), "until": end.isoformat()},
            )
        if self._session is not None:
            return await self._execute(self._session, key, start, end)
        async with session_scope() as session:
            return await self._execute(session, key, start, end)

    async def _execute(
        self,
        session: AsyncSession,
        experiment_key: str,
        since: datetime | None,
        until: datetime | None,
    ) -> dict[str, Any]:
        rows = (
            await session.execute(
                select(
                    AutonomyExperimentAssignment.arm,
                    AutonomyExperimentAssignment.agent_id,
                )
                .where(
                    AutonomyExperimentAssignment.experiment_key == experiment_key,
                    AutonomyExperimentAssignment.status == "active",
                )
                .order_by(
                    AutonomyExperimentAssignment.arm.asc(),
                    AutonomyExperimentAssignment.agent_id.asc(),
                )
            )
        ).all()
        arm_agents: dict[str, list[UUID]] = {arm: [] for arm in ARMS}
        for arm, agent_id in rows:
            if arm in arm_agents:
                arm_agents[arm].append(agent_id)

        by_arm: dict[str, Any] = {}
        metrics: dict[str, Any] = {}
        warnings: list[str] = []
        for arm in ARMS:
            agent_ids = arm_agents[arm]
            by_arm[arm] = {
                "agent_ids": [str(aid) for aid in agent_ids],
                "sample_size": len(agent_ids),
            }
            arm_metrics, arm_warnings = await _arm_metrics(
                session, agent_ids, since, until
            )
            metrics[arm] = arm_metrics
            for item in arm_warnings:
                warnings.append(f"{arm}: {item}")

        assigned_ids = {aid for ids in arm_agents.values() for aid in ids}
        # 仅统计活跃 agent 总数用于提示未分组规模（不把未分组混入 by_arm）
        active_total = await _scalar_int(
            session,
            select(func.count())
            .select_from(Agent)
            .where(Agent.deleted_at.is_(None), Agent.status == "active"),
        )
        unassigned_active = max(0, active_total - len(assigned_ids))
        sample_sizes = {
            "control": len(arm_agents["control"]),
            "treatment": len(arm_agents["treatment"]),
            "total": len(assigned_ids),
            "unassigned_active_agents": unassigned_active,
        }
        if not rows:
            warnings.append("实验尚无 active 分组；by_arm 指标为空，仅返回结构。")
        if since is None or until is None:
            warnings.append(
                "未同时指定 since/until：报告覆盖全量历史；历史未分组数据只能作基线，"
                "不能当作随机对照（RCT）结果。"
            )
        return {
            "experiment_key": experiment_key,
            "since": since.isoformat() if since else None,
            "until": until.isoformat() if until else None,
            "generated_at": datetime.now(UTC).isoformat(),
            "by_arm": by_arm,
            "sample_sizes": sample_sizes,
            "flags": {
                "global_defaults": {
                    "autonomy_promise_gate_enabled": bool(
                        app_settings.autonomy_promise_gate_enabled
                    ),
                    "autonomy_contest_prescriptions_enabled": bool(
                        app_settings.autonomy_contest_prescriptions_enabled
                    ),
                },
                "arm_effective_flags": {
                    "control": {
                        "autonomy_promise_gate_enabled": True,
                        "autonomy_contest_prescriptions_enabled": True,
                    },
                    "treatment": {
                        "autonomy_promise_gate_enabled": False,
                        "autonomy_contest_prescriptions_enabled": False,
                    },
                    "unassigned": "global_defaults",
                },
            },
            "metrics": metrics,
            "definitions": DEFINITIONS,
            "warnings": warnings,
        }


__all__ = ["DEFINITIONS", "LOW_POSITION_THRESHOLD", "GetAutonomyExperimentReport"]
