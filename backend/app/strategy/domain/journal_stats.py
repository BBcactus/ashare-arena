"""交易日志统计归因（纯函数）：按 setup / 打法版本 / 市场阶段 / 板块 / 标的汇总。

口径（`docs/trade-journal.md` §四）：
- 每条日志的结果收益取**事后复盘里保存的反事实快照**（`review.counterfactual`）：
  - `buy` / `hold` → `return_pct`（参考价→窗口末收盘）；
  - `watch` → `opportunity_return_pct`（观望错过的机会收益，正=错过上涨）；
  - `sell` → `avoided_pct`（卖出躲掉的跌幅，正=卖对了）；
  百分比字段统一为「百分点」（5.0 = +5%）。
- 没有复盘 / 快照 unknown / 指标为 None → 计入 `unknown_outcome_count`，**不参与**
  胜率/期望/盈亏比，也不当 0；
- 样本门槛：有效结果（胜+负）< `min_sample`（默认 5）→ `sample_status="insufficient"`，
  **不能当结论**；< 2×`min_sample` → `preliminary`；其余 `ok`；
- `max_drawdown_pct`：按决策时间顺序对组内结果收益做等权累计（算术累加）的最大回撤，
  是复盘口径的「策略回撤」近似，**不是账户净值回撤**；
- `cash_opportunity_cost_pct`：观望（watch）决策里错过的正收益均值（空仓/观望的机会成本）；
- 费用来自真实成交（`actual.fees`），滑点来自反事实的 `slippage_pct`
  （= (实际成交价 / 决策日收盘 - 1) × 100，正=买贵/卖高，方向按决策方向解读）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.strategy.domain.journal import snapshot_field

DIMENSIONS: tuple[str, ...] = (
    "setup",
    "playbook",
    "playbook_version",
    "market_stage",
    "sector",
    "code",
)
MIN_SAMPLE_DEFAULT = 5
MAX_GROUPS = 50


def _f(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    return None


def outcome_return_pct(decision: str, review: dict[str, Any] | None) -> float | None:
    """从复盘保存的反事实快照里取该决策的结果收益（百分点）；取不到返回 None。"""
    if not isinstance(review, dict):
        return None
    cf = review.get("counterfactual")
    if not isinstance(cf, dict) or cf.get("perspective") != "post_hoc":
        return None
    if cf.get("status") not in ("ok", "partial"):
        return None
    if decision == "watch":
        return _f(cf.get("opportunity_return_pct"))
    if decision == "sell":
        return _f(cf.get("avoided_pct"))
    return _f(cf.get("return_pct"))


def _dimension_value(record: dict[str, Any], by: str) -> str:
    if by == "setup":
        value = record.get("setup")
    elif by == "playbook":
        value = record.get("playbook_key")
    elif by == "playbook_version":
        key = record.get("playbook_key")
        version = record.get("playbook_version")
        value = f"{key}@{version}" if key and version is not None else None
    elif by == "market_stage":
        value = snapshot_field(record.get("market_snapshot"), "market_stage")
    elif by == "sector":
        value = record.get("sector")
    elif by == "code":
        value = record.get("code")
    else:
        value = None
    if value is None or (isinstance(value, str) and not value.strip()):
        return "unknown"
    return str(value).strip()


def _max_drawdown_pct(ratios_chronological: list[float]) -> float | None:
    if not ratios_chronological:
        return None
    cumulative = 0.0
    peak = 0.0
    worst = 0.0
    for ratio in ratios_chronological:
        cumulative += ratio
        peak = max(peak, cumulative)
        worst = min(worst, cumulative - peak)
    return round(worst, 4)


def _aggregate_group(key: str, records: list[dict[str, Any]], *, min_sample: int) -> dict[str, Any]:
    ratios: list[float] = []
    sequence: list[tuple[datetime, float]] = []
    wins = losses = flats = 0
    unknown_outcome = 0
    watch_positive: list[float] = []
    watch_count = 0
    fees_total = 0.0
    fees_seen = False
    filled_amount = 0.0
    slippages: list[float] = []
    decisions: dict[str, int] = {}

    for record in records:
        decision = str(record.get("decision") or "")
        decisions[decision] = decisions.get(decision, 0) + 1
        review = record.get("review") if isinstance(record.get("review"), dict) else None
        ratio = outcome_return_pct(decision, review)
        if ratio is None:
            unknown_outcome += 1
        else:
            ratios.append(ratio)
            if ratio > 0:
                wins += 1
            elif ratio < 0:
                losses += 1
            else:
                flats += 1
            at = record.get("decision_at")
            if isinstance(at, datetime):
                sequence.append((at, ratio))
            if decision == "watch":
                watch_count += 1
                if ratio > 0:
                    watch_positive.append(ratio)
        raw_actual = record.get("actual")
        actual: dict[str, Any] = raw_actual if isinstance(raw_actual, dict) else {}
        fee = _f(actual.get("fees"))
        if fee is not None:
            fees_seen = True
            fees_total += fee
        amount = _f(actual.get("filled_amount"))
        if amount is not None:
            filled_amount += amount
        if isinstance(review, dict):
            raw_cf = review.get("counterfactual")
            cf: dict[str, Any] = raw_cf if isinstance(raw_cf, dict) else {}
            slip = _f(cf.get("slippage_pct"))
            if slip is not None:
                slippages.append(slip)

    decided = wins + losses
    win_rate = round(wins / decided, 4) if decided else None
    positive = [r for r in ratios if r > 0]
    negative = [r for r in ratios if r < 0]
    avg_win = round(sum(positive) / len(positive), 4) if positive else None
    avg_loss = round(sum(negative) / len(negative), 4) if negative else None
    payoff = (
        round(avg_win / abs(avg_loss), 4)
        if avg_win is not None and avg_loss is not None and avg_loss != 0
        else None
    )
    expectancy = round(sum(ratios) / len(ratios), 4) if ratios else None
    sequence.sort(key=lambda item: item[0])
    max_dd = _max_drawdown_pct([ratio for _, ratio in sequence])
    fee_impact = (
        round(fees_total / filled_amount * 100.0, 4) if fees_seen and filled_amount > 0 else None
    )
    avg_slip = round(sum(slippages) / len(slippages), 4) if slippages else None
    cash_opp = round(sum(watch_positive) / len(watch_positive), 4) if watch_positive else None

    if decided < min_sample:
        sample_status = "insufficient"
        note = (
            f"样本不足（有效结果 {decided} < {min_sample}，共 {len(records)} 条记录），"
            "只能参考，不能当结论"
        )
    elif decided < min_sample * 2:
        sample_status = "preliminary"
        note = f"样本偏少（有效结果 {decided}），方向可参考，结论需更多交易验证"
    else:
        sample_status = "ok"
        note = None

    return {
        "key": key,
        "count": len(records),
        "decided": decided,
        "wins": wins,
        "losses": losses,
        "flats": flats,
        "unknown_outcome_count": unknown_outcome,
        "win_rate": win_rate,
        "avg_win_pct": avg_win,
        "avg_loss_pct": avg_loss,
        "payoff_ratio": payoff,
        "expectancy_pct": expectancy,
        "fees_total": round(fees_total, 2) if fees_seen else None,
        "filled_amount_total": round(filled_amount, 2) if filled_amount else None,
        "fee_impact_pct": fee_impact,
        "avg_slippage_pct": avg_slip,
        "max_drawdown_pct": max_dd,
        "cash_opportunity_cost_pct": cash_opp,
        "cash_opportunity_count": watch_count,
        "decisions": decisions,
        "sample_status": sample_status,
        "note": note,
    }


def aggregate_journal_stats(
    records: list[dict[str, Any]],
    *,
    by: str = "setup",
    min_sample: int = MIN_SAMPLE_DEFAULT,
) -> dict[str, Any]:
    """分组汇总并生成简洁可行动的摘要。

    `records`：`{decision, decision_at, setup, playbook_key, playbook_version, sector, code,
    market_snapshot, review, actual}`（review/actual 可缺）。
    """
    buckets: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        key = _dimension_value(record, by)
        buckets.setdefault(key, []).append(record)

    all_groups = [
        _aggregate_group(key, items, min_sample=min_sample) for key, items in buckets.items()
    ]
    all_groups.sort(key=lambda g: (-g["count"], g["key"]))
    total_groups = len(all_groups)
    truncated = total_groups > MAX_GROUPS
    groups = all_groups[:MAX_GROUPS] if truncated else all_groups

    # 汇总数字按截断前的全量分组统计，避免 >MAX_GROUPS 时少算。
    total_decided = sum(g["decided"] for g in all_groups)
    insufficient = sum(1 for g in all_groups if g["sample_status"] == "insufficient")
    unknown_total = sum(g["unknown_outcome_count"] for g in all_groups)
    summary: list[str] = []
    group_text = (
        f"共 {total_groups} 组（仅返回前 {MAX_GROUPS} 组）" if truncated else f"{total_groups} 组"
    )
    header = (
        f"按 {by} 分组：{group_text}，共 {len(records)} 条日志"
        f"（有效结果 {total_decided} 条；样本不足 {insufficient} 组，门槛 <{min_sample} 不计结论"
    )
    if unknown_total:
        header += f"；{unknown_total} 条无结果（未复盘/行情缺失），不计入胜率"
    header += "）。"
    summary.append(header)
    usable = [g for g in groups if g["sample_status"] in ("ok", "preliminary")]
    if not usable:
        summary.append("没有达到最低样本量的分组：先继续记录与复盘，不要据此改打法。")
    else:
        for g in usable[:5]:
            parts = [f"{by}={g['key']}：n={g['count']}"]
            if g["win_rate"] is not None:
                parts.append(f"胜率 {g['win_rate'] * 100:.1f}%")
            if g["expectancy_pct"] is not None:
                parts.append(f"期望 {g['expectancy_pct']:+.2f}%")
            if g["payoff_ratio"] is not None:
                parts.append(f"盈亏比 {g['payoff_ratio']:.2f}")
            if g["fee_impact_pct"] is not None:
                parts.append(f"费用影响 {g['fee_impact_pct']:.2f}%")
            if g["sample_status"] == "preliminary":
                parts.append("(样本偏少)")
            summary.append("；".join(parts))
    if truncated:
        summary.append(
            f"分组超过 {MAX_GROUPS} 个：共 {total_groups} 组，仅返回前 {MAX_GROUPS} 组（按样本数排序）；"
            f"汇总数字按全部 {total_groups} 组统计。"
        )

    notes: list[str] = []
    if unknown_total:
        notes.append(
            f"{unknown_total} 条日志没有结果收益（未复盘、行情不足或代码缺失），已排除在胜率/期望之外，未按 0 处理。"
        )
    if any(g["fees_total"] is None for g in groups):
        notes.append("部分分组没有真实成交，费用/滑点影响为空（unknown），不是 0。")

    return {
        "by": by,
        "min_sample": min_sample,
        "total": len(records),
        "group_count": len(groups),
        "groups": groups,
        "summary": summary,
        "notes": notes,
    }


__all__ = [
    "DIMENSIONS",
    "MAX_GROUPS",
    "MIN_SAMPLE_DEFAULT",
    "aggregate_journal_stats",
    "outcome_return_pct",
]
