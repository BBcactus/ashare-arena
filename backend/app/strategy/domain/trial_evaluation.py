"""打法/试验评价与晋级/退役建议（纯领域，不自动交易、不强制交易）。

口径见 `docs/trial-budget.md` §四：

- 样本不足（< `min_sample`）只给 `continue`（继续积累样本），**不因单笔或少量盈亏
  下结论**，也不因空仓/保守惩罚 agent。
- 达到样本门槛后，按样本数、实际成交风险调整指标（胜率/期望/盈亏比/回撤）、
  trade_journal 事后复盘与盘中回放（若可用）给出 `scale_up` / `continue` /
  `pause` / `retire`；参数全部可配置（`EvaluationPolicy`）。
- 回放不可用、日志样本缺失、权益曲线不足一律显式进 `gaps`，不造数；
  回放不可用时回退到成交 + 事后复盘口径，并在结果里标注 `basis`。
- 现金拖累 / 空仓 / 错过机会作为可见指标输出，只陈述事实与缺口，不强迫交易。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, cast

from app.shared.kernel.errors import InvalidArgument

RECOMMENDATIONS: tuple[str, ...] = ("continue", "scale_up", "pause", "retire")
IDLE_CASH_WEIGHT_THRESHOLD = 0.9
CASH_WEIGHT_HIGH_THRESHOLD = 0.5
#: 与 `app.strategy.application.journal.JournalStats` 的 min_sample 上限一致。
MAX_JOURNAL_MIN_SAMPLE = 100


@dataclass(frozen=True, slots=True)
class EvaluationPolicy:
    """可配置的评价门槛；API/MCP 可逐字段覆盖，非法值显式 422。"""

    min_sample: int = 10
    scale_min_sample: int = 20
    min_win_rate: float = 0.40
    min_expectancy_pct: float = 0.0
    min_profit_factor: float = 1.2
    max_drawdown_pct: float = 0.15
    retire_max_drawdown_pct: float = 0.25
    retire_expectancy_pct: float = 0.0
    retire_profit_factor: float = 1.0
    replay_retire_return: float = 0.0

    def to_payload(self) -> dict[str, Any]:
        return asdict(self)


_POLICY_RULES: dict[str, tuple[type, float, float]] = {
    # field -> (type, min, max)
    # 与 trade_journal stats 的 `min_sample` 上限 100 对齐（`JournalStats` 只接受 1..100）；
    # 否则会把「参数过大」静默吞成 journal_stats_unavailable（审查 item 20）。
    "min_sample": (int, 1, MAX_JOURNAL_MIN_SAMPLE),
    "scale_min_sample": (int, 1, 5000),
    "min_win_rate": (float, 0.0, 1.0),
    "min_expectancy_pct": (float, -100.0, 100.0),
    "min_profit_factor": (float, 0.0, 100.0),
    "max_drawdown_pct": (float, 0.0, 1.0),
    "retire_max_drawdown_pct": (float, 0.0, 1.0),
    "retire_expectancy_pct": (float, -100.0, 100.0),
    "retire_profit_factor": (float, 0.0, 100.0),
    "replay_retire_return": (float, -1.0, 1.0),
}


def parse_policy(raw: Mapping[str, Any] | None) -> EvaluationPolicy:
    """从部分覆盖字段构造策略；未知字段/越界值显式报错（不静默忽略）。"""
    base = EvaluationPolicy()
    if not raw:
        return base
    values: dict[str, Any] = {}
    for key, value in raw.items():
        if key not in _POLICY_RULES:
            raise InvalidArgument(
                f"未知评价参数: {key}",
                code="strategy.trial_budget.invalid_policy",
                detail={"field": key, "allowed": sorted(_POLICY_RULES)},
            )
        if value is None:
            continue
        kind, low, high = _POLICY_RULES[key]
        if isinstance(value, bool) or not isinstance(value, kind | int | float):
            raise InvalidArgument(
                f"评价参数 {key} 需要数值",
                code="strategy.trial_budget.invalid_policy",
                detail={"field": key},
            )
        if kind is int and not isinstance(value, int):
            raise InvalidArgument(
                f"评价参数 {key} 需要整数",
                code="strategy.trial_budget.invalid_policy",
                detail={"field": key},
            )
        numeric = float(cast(int | float, value))
        if numeric < low or numeric > high:
            raise InvalidArgument(
                f"评价参数 {key} 超出范围 [{low}, {high}]",
                code="strategy.trial_budget.invalid_policy",
                detail={"field": key, "value": numeric, "min": low, "max": high},
            )
        values[key] = value if kind is int else float(cast(int | float, value))
    policy = EvaluationPolicy(**{**asdict(base), **values})
    if policy.scale_min_sample < policy.min_sample:
        raise InvalidArgument(
            "scale_min_sample 不能小于 min_sample",
            code="strategy.trial_budget.invalid_policy",
            detail={
                "min_sample": policy.min_sample,
                "scale_min_sample": policy.scale_min_sample,
            },
        )
    if policy.retire_max_drawdown_pct < policy.max_drawdown_pct:
        raise InvalidArgument(
            "retire_max_drawdown_pct 不能小于 max_drawdown_pct",
            code="strategy.trial_budget.invalid_policy",
            detail={
                "max_drawdown_pct": policy.max_drawdown_pct,
                "retire_max_drawdown_pct": policy.retire_max_drawdown_pct,
            },
        )
    return policy


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    return None


def _round(value: float | None, digits: int = 4) -> float | None:
    return round(value, digits) if value is not None else None


def build_logged_playbook_group(
    stats: Mapping[str, Any] | None,
    *,
    playbook_key: str,
    playbook_version: int | None,
) -> dict[str, Any] | None:
    """从 `aggregate_journal_stats(by="playbook_version")` 取当前打法版本分组。"""
    if not stats:
        return None
    raw_groups = stats.get("groups")
    groups: list[Any] = list(raw_groups) if isinstance(raw_groups, list) else []
    wanted = (
        f"{playbook_key}@{playbook_version}"
        if playbook_version is not None
        else None
    )
    candidates = [
        g
        for g in groups
        if isinstance(g, Mapping) and str(g.get("key", "")) == (wanted or playbook_key)
    ]
    if not candidates:
        # 版本未知/该版本暂无日志时，回退到打法整体（显式标注 version_fallback）
        candidates = [
            g for g in groups if isinstance(g, Mapping) and g.get("key") == playbook_key
        ]
        if candidates and wanted is not None:
            return {"group": dict(candidates[0]), "version_fallback": True}
    if not candidates:
        return None
    return {"group": dict(candidates[0]), "version_fallback": False}


def build_cash_and_idle_metrics(
    *,
    account_snapshot: Mapping[str, Any] | None,
    equity_curve: Sequence[Mapping[str, Any]] | None,
    journal_group: Mapping[str, Any] | None,
    journal_available: bool,
) -> dict[str, Any]:
    """空仓/现金拖累/错过机会可见指标；数据不足显式 gap，不造数。"""
    gaps: list[str] = []
    cash_weight: float | None = None
    idle_now: bool | None = None
    cash: float | None = None
    available_cash: float | None = None
    equity: float | None = None
    if account_snapshot is None:
        gaps.append("account_snapshot_unavailable")
    else:
        cash = _num(account_snapshot.get("cash"))
        available_cash = _num(account_snapshot.get("available_cash"))
        equity = _num(account_snapshot.get("equity"))
        total_cash = _num(account_snapshot.get("cash_total"))
        if cash is not None and total_cash is not None:
            cash = total_cash
        if cash is not None and equity is not None and equity > 0:
            cash_weight = round(cash / equity, 4)
            idle_now = cash_weight >= CASH_WEIGHT_HIGH_THRESHOLD
        else:
            gaps.append("account_equity_or_cash_unknown")

    rows = list(equity_curve or [])
    idle_days: int | None = None
    curve_days: int | None = None
    avg_cash_weight: float | None = None
    high_cash_day_ratio: float | None = None
    if len(rows) < 2:
        gaps.append("equity_curve_insufficient")
    else:
        weights: list[float] = []
        skipped = 0
        for row in sorted(rows, key=lambda r: str(r.get("trade_date") or "")):
            row_equity = _num(row.get("equity_close"))
            row_cash = _num(row.get("cash_close"))
            if row_equity is None or row_cash is None or row_equity <= 0:
                skipped += 1
                continue
            weights.append(row_cash / row_equity)
        if len(weights) < 2:
            gaps.append("equity_curve_incomplete")
        else:
            curve_days = len(weights)
            idle_days = sum(1 for w in weights if w >= IDLE_CASH_WEIGHT_THRESHOLD)
            avg_cash_weight = round(sum(weights) / len(weights), 4)
            high_cash_day_ratio = round(idle_days / len(weights), 4)
        if skipped:
            gaps.append("equity_curve_rows_incomplete")

    opportunity_cost: float | None = None
    missed_count: int | None = None
    watch_decisions: int | None = None
    if not journal_available:
        gaps.append("journal_samples_unavailable")
    elif journal_group is None:
        gaps.append("journal_samples_empty")
    else:
        opportunity_cost = _num(journal_group.get("cash_opportunity_cost_pct"))
        missed_raw = _num(journal_group.get("cash_opportunity_count"))
        missed_count = int(missed_raw) if missed_raw is not None else None
        decisions = journal_group.get("decisions")
        if isinstance(decisions, Mapping):
            watch_decisions = int(decisions.get("watch") or 0)
        if watch_decisions:
            missed_count = int(missed_count or 0)
        elif missed_count is None:
            gaps.append("watch_decisions_unknown")

    return {
        "account_cash": _round(cash, 2),
        "available_cash": _round(available_cash, 2),
        "account_equity": _round(equity, 2),
        "cash_weight": cash_weight,
        "idle_now": idle_now,
        "idle_cash_weight_threshold": IDLE_CASH_WEIGHT_THRESHOLD,
        "equity_curve_days": curve_days,
        "idle_days": idle_days,
        "idle_day_ratio": high_cash_day_ratio,
        "avg_cash_weight": avg_cash_weight,
        "watch_decisions": watch_decisions,
        "missed_opportunity_count": missed_count,
        "missed_opportunity_avg_pct": opportunity_cost,
        "gaps": gaps,
        "notes": [
            "空仓/现金拖累/错过机会只是可见指标，不触发强制交易或对空仓的惩罚。",
            "错过机会取 trade_journal 观望复盘的反事实收益；无复盘样本时显式 gap，不按 0。",
        ],
    }


def evaluate_trial(
    *,
    budget: Mapping[str, Any],
    metrics: Mapping[str, Any],
    journal_group: Mapping[str, Any] | None,
    journal_info: Mapping[str, Any],
    replay: Mapping[str, Any] | None,
    cash_and_idle: Mapping[str, Any],
    policy: EvaluationPolicy,
    now: datetime,
) -> dict[str, Any]:
    """按样本/表现给出建议；`budget`/`metrics` 为序列化字典。不写库、不下单。"""
    gaps: list[str] = []
    status = str(budget.get("status") or "active")
    trial_closed = int(metrics.get("closed_trades") or 0)
    journal_group = journal_group or {}
    journal_decided = int(journal_group.get("decided") or 0)
    journal_count = int(journal_group.get("count") or 0)

    basis = "trial_trades" if trial_closed >= journal_decided else "trade_journal"
    sample_size = max(trial_closed, journal_decided)
    if sample_size >= policy.min_sample * 2:
        sample_status = "ok"
    elif sample_size >= policy.min_sample:
        sample_status = "preliminary"
    else:
        sample_status = "insufficient"
    conclusion_allowed = sample_size >= policy.min_sample

    if basis == "trial_trades":
        win_rate = _num(metrics.get("win_rate"))
        expectancy_pct = _num(metrics.get("expectancy_pct"))
        profit_factor = _num(metrics.get("profit_factor"))
        drawdown_pct = _num(metrics.get("drawdown_pct"))
        avg_win = _num(metrics.get("avg_win"))
        avg_loss = _num(metrics.get("avg_loss"))
        total_return_pct = _num(metrics.get("realized_return_pct"))
        winning_count = int(metrics.get("winning_trades") or 0)
        source_note = "实际成交（oms_trade 归属本试验的卖出已实现盈亏）"
    else:
        win_rate = _num(journal_group.get("win_rate"))
        expectancy_pct = _num(journal_group.get("expectancy_pct"))
        profit_factor = _num(journal_group.get("payoff_ratio"))
        drawdown_pct = _num(journal_group.get("max_drawdown_pct"))
        avg_win = _num(journal_group.get("avg_win_pct"))
        avg_loss = _num(journal_group.get("avg_loss_pct"))
        total_return_pct = expectancy_pct
        winning_count = int(journal_group.get("wins") or 0)
        source_note = "trade_journal 事后复盘（反事实结果收益）"
    if basis == "trial_trades" and trial_closed < policy.min_sample and journal_decided < policy.min_sample:
        gaps.append("sample_insufficient")

    # 回放证据：可用才纳入；不可用 / 样本不足显式标注，不伪造
    replay_payload: dict[str, Any] = {
        "available": False,
        "conclusion_allowed": False,
        "summary": None,
        "gap": None,
    }
    replay_bad = False
    replay_good = False
    if not replay:
        replay_payload["gap"] = "intraday_replay_unavailable"
        gaps.append("intraday_replay_unavailable")
    elif not replay.get("available"):
        replay_payload["gap"] = str(replay.get("gap") or "intraday_replay_unavailable")
        replay_payload["detail"] = replay.get("detail")
        gaps.append(replay_payload["gap"])
    else:
        raw_summary = replay.get("summary")
        summary: Mapping[str, Any] = (
            raw_summary if isinstance(raw_summary, Mapping) else {}
        )
        replay_payload["available"] = True
        replay_payload["summary"] = dict(summary)
        replay_payload["conclusion_allowed"] = bool(summary.get("conclusion_allowed"))
        if not replay_payload["conclusion_allowed"]:
            replay_payload["gap"] = "replay_sample_insufficient"
            replay_payload["note"] = summary.get("reason") or "回放样本不足，不能单独下结论"
            gaps.append("replay_sample_insufficient")
        else:
            rr = _num(summary.get("total_return"))
            re = _num(summary.get("expectancy"))
            replay_bad = rr is not None and rr < policy.replay_retire_return and (
                re is None or re < 0
            )
            replay_good = rr is not None and rr > 0 and (re is None or re > 0)

    reasons: list[dict[str, Any]] = []
    data_recommendation: str
    suggested_multiplier: float | None = None
    if not conclusion_allowed:
        data_recommendation = "continue"
        reasons.append(
            {
                "code": "sample_insufficient",
                "message": (
                    f"有效样本 {sample_size} < 门槛 {policy.min_sample}：继续小仓试错，"
                    "不因单笔/少量盈亏下结论"
                ),
                "data": {
                    "sample_size": sample_size,
                    "min_sample": policy.min_sample,
                    "basis": basis,
                },
            }
        )
    else:
        pf = profit_factor
        retire_hits: list[dict[str, Any]] = []
        if (
            drawdown_pct is not None
            and drawdown_pct >= policy.retire_max_drawdown_pct
        ):
            retire_hits.append(
                {
                    "code": "drawdown_retire_threshold",
                    "message": (
                        f"回撤 {drawdown_pct:.2%} ≥ 退役门槛 "
                        f"{policy.retire_max_drawdown_pct:.2%}"
                    ),
                    "data": {
                        "drawdown_pct": drawdown_pct,
                        "threshold": policy.retire_max_drawdown_pct,
                    },
                }
            )
        if (
            expectancy_pct is not None
            and expectancy_pct < policy.retire_expectancy_pct
            and (pf is None or pf < policy.retire_profit_factor)
        ):
            retire_hits.append(
                {
                    "code": "negative_expectancy",
                    "message": (
                        f"期望 {expectancy_pct:.2f}% < {policy.retire_expectancy_pct:.2f}% "
                        f"且盈亏比 {pf if pf is not None else 'n/a'} < "
                        f"{policy.retire_profit_factor}"
                    ),
                    "data": {
                        "expectancy_pct": expectancy_pct,
                        "profit_factor": pf,
                        "basis": basis,
                    },
                }
            )
        if replay_bad:
            retire_hits.append(
                {
                    "code": "replay_bad",
                    "message": "盘中回放结论允许且收益/期望为负",
                    "data": {
                        "total_return": _num(replay_payload["summary"].get("total_return")),
                        "expectancy": _num(replay_payload["summary"].get("expectancy")),
                    },
                }
            )
        if retire_hits:
            data_recommendation = "retire"
            reasons.extend(retire_hits)
        else:
            pf_ok = (
                True
                if pf is None and winning_count > 0 and (expectancy_pct or 0) > 0
                else (pf is not None and pf >= policy.min_profit_factor)
            )
            dd_ok = drawdown_pct is not None and drawdown_pct <= policy.max_drawdown_pct
            base_ok = (
                win_rate is not None
                and win_rate >= policy.min_win_rate
                and expectancy_pct is not None
                and expectancy_pct > policy.min_expectancy_pct
            )
            scale_ready = (
                sample_size >= policy.scale_min_sample
                and base_ok
                and pf_ok
                and dd_ok
                and not replay_bad
            )
            if scale_ready:
                data_recommendation = "scale_up"
                suggested_multiplier = 2.0
                reasons.append(
                    {
                        "code": "scale_criteria_met",
                        "message": (
                            f"样本 {sample_size} ≥ {policy.scale_min_sample}，胜率 "
                            f"{win_rate:.2%} ≥ {policy.min_win_rate:.2%}，期望 "
                            f"{expectancy_pct:.2f}% > {policy.min_expectancy_pct:.2f}%，"
                            f"回撤 {drawdown_pct:.2%} ≤ {policy.max_drawdown_pct:.2%}："
                            "建议放大仓位上限（不自动执行）"
                        ),
                        "data": {
                            "sample_size": sample_size,
                            "win_rate": win_rate,
                            "expectancy_pct": expectancy_pct,
                            "profit_factor": pf,
                            "drawdown_pct": drawdown_pct,
                            "replay_good": replay_good,
                            "basis": basis,
                        },
                    }
                )
                if not replay_payload["available"]:
                    reasons.append(
                        {
                            "code": "replay_fallback",
                            "message": "盘中回放不可用，按成交/事后复盘口径给出建议",
                            "data": {"gap": replay_payload.get("gap")},
                        }
                    )
            else:
                weak: list[dict[str, Any]] = []
                if win_rate is None or win_rate < policy.min_win_rate:
                    weak.append(
                        {
                            "code": "win_rate_below_threshold",
                            "message": (
                                f"胜率 {win_rate if win_rate is not None else 'n/a'} < "
                                f"{policy.min_win_rate}"
                            ),
                        }
                    )
                if expectancy_pct is None or expectancy_pct <= policy.min_expectancy_pct:
                    weak.append(
                        {
                            "code": "expectancy_not_positive",
                            "message": (
                                f"期望 {expectancy_pct if expectancy_pct is not None else 'n/a'}% "
                                f"≤ {policy.min_expectancy_pct}%"
                            ),
                        }
                    )
                if pf is not None and pf < policy.min_profit_factor:
                    weak.append(
                        {
                            "code": "profit_factor_below_threshold",
                            "message": (
                                f"盈亏比 {pf} < {policy.min_profit_factor}"
                            ),
                        }
                    )
                if drawdown_pct is None or not dd_ok:
                    weak.append(
                        {
                            "code": "drawdown_above_scale_ceiling",
                            "message": (
                                f"回撤 {drawdown_pct if drawdown_pct is not None else 'n/a'} "
                                f"超过放大门槛 {policy.max_drawdown_pct}"
                            ),
                        }
                    )
                if replay_bad:
                    weak.append(
                        {"code": "replay_negative", "message": "回放结果为负"}
                    )
                if sample_size < policy.scale_min_sample:
                    weak.append(
                        {
                            "code": "scale_sample_not_reached",
                            "message": (
                                f"样本 {sample_size} 未达放大门槛 {policy.scale_min_sample}"
                            ),
                        }
                    )
                base_passing = (
                    win_rate is not None
                    and win_rate >= policy.min_win_rate
                    and expectancy_pct is not None
                    and expectancy_pct > policy.min_expectancy_pct
                    and not replay_bad
                    and (pf is None or pf >= 1.0)
                )
                if base_passing:
                    data_recommendation = "continue"
                    reasons.append(
                        {
                            "code": "continue_collect_more",
                            "message": "基本面通过但未达放大门槛：继续当前预算继续观察（不强制交易）",
                            "data": {"weak_points": [w["code"] for w in weak]},
                        }
                    )
                    reasons.extend(weak)
                else:
                    data_recommendation = "pause"
                    reasons.append(
                        {
                            "code": "evidence_weak_pause",
                            "message": "样本已足但证据偏弱：建议暂停该打法版本并复盘（不强制交易）",
                            "data": {"weak_points": [w["code"] for w in weak]},
                        }
                    )
                    reasons.extend(weak)

    # 期限到期：active 但 deadline_at 已过 → 评价口径按 expired（只读，不写库；
    # 实际状态由下单/成交守卫惰性迁移为 expired）。
    deadline_raw = budget.get("deadline_at")
    if status == "active" and deadline_raw:
        try:
            deadline_at = datetime.fromisoformat(str(deadline_raw))
            if deadline_at.tzinfo is None:
                deadline_at = deadline_at.replace(tzinfo=now.tzinfo)
            if deadline_at <= now:
                status = "expired"
                gaps.append("deadline_reached")
        except ValueError:
            gaps.append("deadline_unparsable")

    # 预算状态覆盖：终态/暂停时不会因数据建议放大而自动恢复
    recommendation = data_recommendation
    if status == "retired":
        recommendation = "retire"
        reasons.append(
            {
                "code": "budget_retired",
                "message": "该试验已主动退役",
                "data": {"status_reason": budget.get("status_reason")},
            }
        )
    elif status in ("paused", "exhausted", "expired") and data_recommendation != "retire":
        recommendation = "pause"
        reasons.append(
            {
                "code": f"budget_{status}",
                "message": (
                    f"试验预算当前为 {status}：数据建议为 {data_recommendation}，"
                    "需 resume 或调参/另建预算后才能执行；不自动恢复"
                ),
                "data": {
                    "status": status,
                    "status_reason": budget.get("status_reason"),
                    "data_recommendation": data_recommendation,
                },
            }
        )
    elif status in ("paused", "exhausted", "expired") and data_recommendation == "retire":
        recommendation = "retire"
        reasons.append(
            {
                "code": f"budget_{status}",
                "message": f"试验预算当前为 {status}，且数据证据指向退役",
                "data": {"status": status, "status_reason": budget.get("status_reason")},
            }
        )

    all_gaps: list[str] = list(dict.fromkeys(list(gaps) + list(cash_and_idle.get("gaps") or [])))
    if replay_payload.get("gap") and replay_payload["gap"] not in all_gaps:
        all_gaps.append(replay_payload["gap"])

    return {
        "recommendation": recommendation,
        "effective_status": status,
        "data_recommendation": data_recommendation,
        "sample_status": sample_status,
        "sample_size": sample_size,
        "sample_basis": basis,
        "min_sample": policy.min_sample,
        "conclusion_allowed": conclusion_allowed,
        "closed_trades": trial_closed,
        "journal_decided": journal_decided,
        "journal_records": journal_count,
        "metrics_basis": source_note,
        "metrics": {
            "win_rate": win_rate,
            "expectancy_pct": expectancy_pct,
            "profit_factor": profit_factor,
            "max_drawdown_pct": drawdown_pct,
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            "total_return_pct": total_return_pct,
        },
        "policy": policy.to_payload(),
        "journal": {
            "available": bool(journal_info.get("available")),
            "group": dict(journal_group) if journal_group else None,
            "version_fallback": bool(journal_info.get("version_fallback")),
            "gap": journal_info.get("gap"),
        },
        "replay": replay_payload,
        "cash_and_idle": dict(cash_and_idle),
        "reasons": reasons,
        "suggested_adjustment": (
            {
                "action": "scale_up",
                "max_position_pct_multiplier": suggested_multiplier,
                "max_loss_per_trade_multiplier": suggested_multiplier,
                "apply": "manual",
                "note": "仅建议；不自动修改预算、不下单。需 agent/用户调用 update 并写明原因。",
            }
            if suggested_multiplier is not None and recommendation == "scale_up"
            else None
        ),
        "gaps": all_gaps,
        "no_forced_trading": True,
        "single_trade_conclusion": False,
        "note": (
            "评价只给建议/状态说明，不强制交易、不按空仓惩罚；样本不足或数据缺失时显式标注。"
        ),
        "as_of": now.isoformat(),
    }


__all__ = [
    "CASH_WEIGHT_HIGH_THRESHOLD",
    "IDLE_CASH_WEIGHT_THRESHOLD",
    "MAX_JOURNAL_MIN_SAMPLE",
    "RECOMMENDATIONS",
    "EvaluationPolicy",
    "build_cash_and_idle_metrics",
    "build_logged_playbook_group",
    "evaluate_trial",
    "parse_policy",
]
