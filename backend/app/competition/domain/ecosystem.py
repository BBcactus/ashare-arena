"""养蛊生态（Phase 4）：配置 schema、风险调整指标与 tier / 孵化池 / 探索配额纯计算。

口径（docs/design/autonomous-agent-growth.md §7）：
- 相对排名，不设绝对收益门槛，不强制交易、不设最低成交笔数淘汰；
- 新报名 / 样本不足的 entry 进入孵化池（pool=incubation），不参与淘汰并保留探索配额；
- 探索配额（exploration_quota）保护新加入的 agent 不被立即 relegated；
- 资源倍率只是「建议值」，本模块不修改真实资金账户。

风险调整分（algorithm_version = ecosystem-v1）：
    risk_adjusted_score = return_pct / (volatility + max_drawdown + 0.01)
其中 return_pct / volatility / max_drawdown 都是 0..1 区间的小数（max_drawdown 取正数）。
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.shared.kernel.errors import InvalidArgument

ECOSYSTEM_CONFIG_KEY = "ecosystem"
ALGORITHM_VERSION = "ecosystem-v1"
ECOSYSTEM_CONFIG_VERSION = 1

POOL_MAIN = "main"
POOL_INCUBATION = "incubation"
POOLS: tuple[str, ...] = (POOL_MAIN, POOL_INCUBATION)

TIER_CORE = "core"
TIER_STANDARD = "standard"
TIER_PROBATION = "probation"
TIER_RELEGATED = "relegated"
TIER_INCUBATION = "incubation"
TIERS: tuple[str, ...] = (
    TIER_CORE,
    TIER_STANDARD,
    TIER_PROBATION,
    TIER_RELEGATED,
    TIER_INCUBATION,
)

DEFAULT_RESOURCE_MULTIPLIERS: dict[str, float] = {
    TIER_CORE: 1.5,
    TIER_STANDARD: 1.0,
    TIER_PROBATION: 0.75,
    TIER_RELEGATED: 0.5,
    TIER_INCUBATION: 0.75,
}

DEFAULT_ECOSYSTEM_CONFIG: dict[str, Any] = {
    "enabled": True,
    "algorithm_version": ALGORITHM_VERSION,
    "evaluation_window_days": 20,
    "min_sample_trades": 3,
    "incubation_days": 30,
    "exploration_quota_ratio": 0.2,
    "promote_top_n": 1,
    "demote_bottom_n": 1,
    "resource_multipliers": dict(DEFAULT_RESOURCE_MULTIPLIERS),
}

#: 风险调整分分母里的稳定项，避免无波动时除零，也让「小收益 + 零回撤」不至于无限大。
RISK_ADJUST_EPSILON = Decimal("0.01")

_QUANT = Decimal("0.000001")
_ZERO = Decimal(0)


def default_ecosystem_config() -> dict[str, Any]:
    """深拷贝一份默认生态配置（避免共享可变 dict）。"""
    return {
        **DEFAULT_ECOSYSTEM_CONFIG,
        "resource_multipliers": dict(DEFAULT_RESOURCE_MULTIPLIERS),
    }


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _invalid(message: str, **detail: Any) -> InvalidArgument:
    return InvalidArgument(
        message,
        code="contest.ecosystem_invalid",
        detail=detail or None,
    )


def normalize_ecosystem_config(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """校验并归一 `contest.params["ecosystem"]`；缺省字段补默认值。"""
    if raw is None:
        return default_ecosystem_config()
    if not isinstance(raw, Mapping):
        raise _invalid("ecosystem 配置必须是对象", got=type(raw).__name__)
    data = dict(raw)
    allowed = set(DEFAULT_ECOSYSTEM_CONFIG)
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise _invalid(
            f"未知 ecosystem 配置项：{'、'.join(unknown)}",
            unknown=unknown,
            allowed=sorted(allowed),
        )

    cfg = default_ecosystem_config()
    if "enabled" in data:
        if not isinstance(data["enabled"], bool):
            raise _invalid("ecosystem.enabled 必须是布尔值")
        cfg["enabled"] = data["enabled"]
    if "algorithm_version" in data:
        version = data["algorithm_version"]
        if not isinstance(version, str) or not version.strip():
            raise _invalid("ecosystem.algorithm_version 必须是非空字符串")
        cfg["algorithm_version"] = version.strip()
    if "evaluation_window_days" in data:
        value = data["evaluation_window_days"]
        if not _is_int(value) or not 1 <= value <= 365:
            raise _invalid("ecosystem.evaluation_window_days 必须是 1..365 的整数")
        cfg["evaluation_window_days"] = int(value)
    if "min_sample_trades" in data:
        value = data["min_sample_trades"]
        if not _is_int(value) or not 0 <= value <= 10000:
            raise _invalid("ecosystem.min_sample_trades 必须是 0..10000 的整数")
        cfg["min_sample_trades"] = int(value)
    if "incubation_days" in data:
        value = data["incubation_days"]
        if not _is_int(value) or not 0 <= value <= 3650:
            raise _invalid("ecosystem.incubation_days 必须是 0..3650 的整数")
        cfg["incubation_days"] = int(value)
    if "exploration_quota_ratio" in data:
        value = data["exploration_quota_ratio"]
        if not _is_number(value) or not 0 <= float(value) <= 1:
            raise _invalid("ecosystem.exploration_quota_ratio 必须在 0..1 之间")
        cfg["exploration_quota_ratio"] = float(value)
    for key in ("promote_top_n", "demote_bottom_n"):
        if key in data:
            value = data[key]
            if not _is_int(value) or not 0 <= value <= 10000:
                raise _invalid(f"ecosystem.{key} 必须是 0..10000 的整数")
            cfg[key] = int(value)
    if "resource_multipliers" in data:
        raw_multipliers = data["resource_multipliers"]
        if not isinstance(raw_multipliers, Mapping):
            raise _invalid("ecosystem.resource_multipliers 必须是对象")
        multipliers = dict(DEFAULT_RESOURCE_MULTIPLIERS)
        bad_keys = sorted(set(raw_multipliers) - set(TIERS))
        if bad_keys:
            raise _invalid(
                f"未知 tier 倍率：{'、'.join(bad_keys)}",
                unknown=bad_keys,
                allowed=list(TIERS),
            )
        for tier, value in raw_multipliers.items():
            if not _is_number(value) or float(value) < 0:
                raise _invalid(
                    f"ecosystem.resource_multipliers.{tier} 必须是 >= 0 的数字"
                )
            multipliers[tier] = float(value)
        cfg["resource_multipliers"] = multipliers
    return cfg


def _q(value: Decimal) -> Decimal:
    return value.quantize(_QUANT, rounding=ROUND_HALF_UP)


def compute_metrics(
    equity_series: Sequence[tuple[date, Decimal | float | int]],
    *,
    trades_count: int,
    fallback_return_pct: Decimal | float | None = None,
) -> dict[str, Decimal]:
    """由权益序列算区间收益 / 波动 / 最大回撤 / 风险调整分。

    空序列或只有 1 个点都合法（无交易 / 新账户），缺失维度按 0 处理：
    - 收益率：>=2 点时 `(末值-初值)/初值`；1 点且有 `fallback_return_pct` 时用它；否则 0；
    - 波动：相邻权益简单收益率的总体标准差（<2 个收益率为 0）；
    - 最大回撤：峰值到谷值的最大跌幅（正数，0..1）；
    - 风险调整分：`return_pct / (volatility + max_drawdown + 0.01)`。
    """
    points = sorted(
        ((day, Decimal(str(equity))) for day, equity in equity_series),
        key=lambda item: item[0],
    )
    if not points:
        return {
            "return_pct": _ZERO.quantize(_QUANT),
            "volatility": _ZERO.quantize(_QUANT),
            "max_drawdown": _ZERO.quantize(_QUANT),
            "risk_adjusted_score": _ZERO.quantize(_QUANT),
        }

    equities = [equity for _, equity in points]
    if len(equities) >= 2 and equities[0] > 0:
        return_pct = (equities[-1] - equities[0]) / equities[0]
    elif fallback_return_pct is not None:
        return_pct = Decimal(str(fallback_return_pct))
    else:
        return_pct = _ZERO

    returns: list[Decimal] = []
    for prev, cur in itertools.pairwise(equities):
        returns.append((cur - prev) / prev if prev > 0 else _ZERO)
    if len(returns) >= 2:
        mean = sum(returns, _ZERO) / Decimal(len(returns))
        variance = sum(((r - mean) ** 2 for r in returns), _ZERO) / Decimal(len(returns))
        volatility = variance.sqrt()
    else:
        volatility = _ZERO

    peak = equities[0]
    max_drawdown = _ZERO
    for equity in equities:
        peak = max(peak, equity)
        if peak > 0:
            drawdown = (peak - equity) / peak
            max_drawdown = max(max_drawdown, drawdown)

    denominator = volatility + max_drawdown + RISK_ADJUST_EPSILON
    score = return_pct / denominator if denominator > 0 else _ZERO
    return {
        "return_pct": _q(return_pct),
        "volatility": _q(volatility),
        "max_drawdown": _q(max_drawdown),
        "risk_adjusted_score": _q(score),
    }


@dataclass(frozen=True)
class EcosystemCandidate:
    """一个 active entry 在评估窗口内的客观指标。"""

    agent_id: str
    account_id: str | None = None
    joined_at: datetime | None = None
    equity_series: tuple[tuple[date, Decimal], ...] = ()
    fallback_return_pct: Decimal | None = None
    equity: Decimal = _ZERO
    trades_count: int = 0
    data_source: str = "none"
    window_start: date | None = None
    window_end: date | None = None

    def metrics(self) -> dict[str, Decimal]:
        return compute_metrics(
            self.equity_series,
            trades_count=self.trades_count,
            fallback_return_pct=self.fallback_return_pct,
        )


@dataclass(frozen=True)
class EcosystemAssignment:
    agent_id: str
    account_id: str | None
    rank: int
    pool: str
    tier: str
    resource_multiplier: Decimal
    exploration_quota: bool
    risk_adjusted_score: Decimal
    return_pct: Decimal
    max_drawdown: Decimal
    volatility: Decimal
    trades_count: int
    reasons: list[str] = field(default_factory=list)


def assign_ecosystem(
    candidates: Sequence[EcosystemCandidate],
    config: Mapping[str, Any] | None,
    *,
    trade_date: date,
) -> list[EcosystemAssignment]:
    """按生态配置给每个 candidate 分配 rank / pool / tier / 倍率 / 探索配额。

    确定性排序键：`(-risk_adjusted_score, -return_pct, -equity, agent_id)`。
    相对排名覆盖全部 active entry；tier 只在 main pool 内分配（孵化池单独 tier=incubation）。
    """
    if not candidates:
        return []
    cfg = normalize_ecosystem_config(config)
    multipliers = cfg["resource_multipliers"]
    min_trades = int(cfg["min_sample_trades"])
    incubation_days = int(cfg["incubation_days"])
    quota_ratio = float(cfg["exploration_quota_ratio"])
    promote_top_n = int(cfg["promote_top_n"])
    demote_bottom_n = int(cfg["demote_bottom_n"])

    from app.shared.kernel.time import to_cn

    rows: list[dict[str, Any]] = []
    for cand in candidates:
        metrics = cand.metrics()
        join_day = None
        if cand.joined_at is not None:
            join_day = to_cn(cand.joined_at).date()
        age_days = (trade_date - join_day).days if join_day is not None else None
        in_incubation_period = (
            age_days is not None and incubation_days > 0 and age_days < incubation_days
        )
        sample_insufficient = cand.trades_count < min_trades
        pool = POOL_INCUBATION if (in_incubation_period or sample_insufficient) else POOL_MAIN
        reasons: list[str] = []
        if in_incubation_period:
            reasons.append(f"孵化期：加入 {age_days} 天 < {incubation_days} 天")
        if sample_insufficient:
            reasons.append(f"样本不足：成交 {cand.trades_count} 笔 < {min_trades} 笔")
        rows.append(
            {
                "candidate": cand,
                "metrics": metrics,
                "pool": pool,
                "joined_day": join_day,
                "reasons": reasons,
            }
        )

    # 相对排名：全部 active entry 统一打分排序（收益率 / 净值作平手判定）
    rows.sort(
        key=lambda row: (
            -row["metrics"]["risk_adjusted_score"],
            -row["metrics"]["return_pct"],
            -row["candidate"].equity,
            row["candidate"].agent_id,
        )
    )
    for index, row in enumerate(rows, start=1):
        row["rank"] = index

    total = len(rows)
    incubation_rows = [row for row in rows if row["pool"] == POOL_INCUBATION]
    main_rows = [row for row in rows if row["pool"] == POOL_MAIN]

    # 探索配额：配额槽位按全量 active entry 向上取整；孵化池行天然占探索配额，
    # 剩余槽位给 main pool 中「最新加入」的 agent，保护它们不被立即 relegated。
    quota_slots = math.ceil(total * quota_ratio) if quota_ratio > 0 and total > 0 else 0
    main_protected_slots = max(0, quota_slots - len(incubation_rows))
    if main_protected_slots > 0 and main_rows:
        by_newest = sorted(
            main_rows,
            key=lambda row: (
                row["joined_day"] is None,
                -(row["joined_day"].toordinal()) if row["joined_day"] else 0,
                row["candidate"].agent_id,
            ),
        )
        protected_ids = {
            row["candidate"].agent_id for row in by_newest[:main_protected_slots]
        }
    else:
        protected_ids = set()

    core_ids: set[str] = set()
    relegated_ids: set[str] = set()
    probation_ids: set[str] = set()
    main_by_rank = sorted(main_rows, key=lambda row: row["rank"])
    for row in main_by_rank[: min(promote_top_n, len(main_by_rank))]:
        core_ids.add(row["candidate"].agent_id)
    rest = [row for row in main_by_rank if row["candidate"].agent_id not in core_ids]
    demote_count = min(demote_bottom_n, len(rest))
    if demote_count > 0:
        for row in rest[-demote_count:]:
            agent_id = row["candidate"].agent_id
            if agent_id in protected_ids:
                probation_ids.add(agent_id)
                row["reasons"].append("探索配额保护：保留名额，不降级为 relegated")
            else:
                relegated_ids.add(agent_id)

    assignments: list[EcosystemAssignment] = []
    for row in rows:
        cand: EcosystemCandidate = row["candidate"]
        metrics = row["metrics"]
        agent_id = cand.agent_id
        if row["pool"] == POOL_INCUBATION:
            tier = TIER_INCUBATION
            exploration_quota = True
            row["reasons"].append("孵化池：不参与淘汰，保留探索名额")
        elif agent_id in core_ids:
            tier = TIER_CORE
            exploration_quota = agent_id in protected_ids
            row["reasons"].append(f"相对排名前 {promote_top_n} → core")
        elif agent_id in relegated_ids:
            tier = TIER_RELEGATED
            exploration_quota = False
            row["reasons"].append(f"相对排名后 {demote_bottom_n} → relegated")
        elif agent_id in probation_ids:
            tier = TIER_PROBATION
            exploration_quota = True
        else:
            tier = TIER_STANDARD
            exploration_quota = agent_id in protected_ids
            if exploration_quota:
                row["reasons"].append("探索配额：保留名额")
        if not row["reasons"]:
            row["reasons"].append("相对排名居中 → standard")
        multiplier = Decimal(str(multipliers[tier])).quantize(
            Decimal("0.001"), rounding=ROUND_HALF_UP
        )
        assignments.append(
            EcosystemAssignment(
                agent_id=agent_id,
                account_id=cand.account_id,
                rank=row["rank"],
                pool=row["pool"],
                tier=tier,
                resource_multiplier=multiplier,
                exploration_quota=exploration_quota,
                risk_adjusted_score=metrics["risk_adjusted_score"],
                return_pct=metrics["return_pct"],
                max_drawdown=metrics["max_drawdown"],
                volatility=metrics["volatility"],
                trades_count=cand.trades_count,
                reasons=row["reasons"],
            )
        )
    return assignments


def metrics_definition() -> dict[str, str]:
    """评估结果里附带的指标口径说明（API / 脚本 / 文档同一份）。"""
    return {
        "return_pct": "区间末权益 / 区间初权益 - 1；权益点不足 2 个时回退 leaderboard_snapshot.return_pct 或 0",
        "volatility": "区间内相邻权益简单收益率的总体标准差；不足 2 个收益率为 0",
        "max_drawdown": "区间内权益从峰值到谷值的最大回撤（正数 0..1）；不足 2 个点为 0",
        "risk_adjusted_score": "return_pct / (volatility + max_drawdown + 0.01)",
        "rank": "按 (risk_adjusted_score, return_pct, equity, agent_id) 降序 1..N，全部 active entry 一起排",
        "tier": "main pool：相对排名前 promote_top_n → core，后 demote_bottom_n → relegated（探索配额保护时降为 probation），其余 standard；孵化池 tier=incubation",
        "pool": f"{POOL_INCUBATION}=加入未满 incubation_days 或成交笔数 < min_sample_trades；否则 {POOL_MAIN}",
        "resource_multiplier": "按 tier 取配置的建议倍率，仅作资源建议，不修改真实 capital_account",
    }
