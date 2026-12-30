"""风格指纹领域计算（自主成长 Phase 3，纯函数，无 I/O）。

把 agent 在评估窗口内的成交/持仓/权益记录压缩成可比较的行为特征，并给出：

- ``self_consistency``：声明风格（ROLE.md / role.style / role.tags / 契约）与行为指标的
  关键词匹配度。声明了无法从成交观察的维度（宏观/政策/新闻等）不参与打分。
- ``stability``：当前窗口与上一窗口风格向量的归一化相似度（1 - 平均欧氏距离）。
- ``differentiation``：与同窗口其他 agent 风格向量的平均距离（0..1）。
- ``confidence``：由样本量决定；成交笔数不足最小样本时置信度低。
- ``evaluation_status``：``incubating``（未声明/孵化期，不做统一模板打分）/
  ``insufficient_sample``（已声明但样本不足）/ ``evaluated``。

设计原则：**只观察，不指导**；缺失数据保持 ``None``，不拿 0 或猜测值冒充；导师相似度
不在这里计算，必须由服务层确认有可靠映射后才允许出现数值。
"""

from __future__ import annotations

import itertools
import math
from collections import defaultdict, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

EVALUATION_MODES = ("apprentice", "self_created", "hybrid")
INCUBATING_MODE = "incubating"

#: 低于该成交笔数视为低置信（置信度按样本量线性放大，见 sample_confidence）。
DEFAULT_MIN_SAMPLE = 5
#: 置信度达到 1.0 所需的成交笔数下界（与 min_sample 取大者）。
STRONG_SAMPLE_SIZE = 20
#: 换手 / 频率 / 持仓周期在风格向量里的归一化上限。
TURNOVER_VECTOR_CAP = 10.0
FREQUENCY_VECTOR_CAP = 5.0
HOLDING_DAYS_VECTOR_CAP = 20.0
#: 追涨/低吸判定阈值（change_pct 为小数比例：0.05 = +5%，-0.02 = -2%）。
CHASE_PCT_THRESHOLD = 0.05
DIP_BUY_PCT_THRESHOLD = -0.02

#: 可映射到行为指标的风格标签。
STYLE_TAGS = (
    "short_term",
    "limit_up",
    "chase",
    "dip_buy",
    "trend",
    "value",
    "quant",
    "concentrated",
    "diversified",
    "macro",
    "theme",
)

#: 关键词 → 标签（覆盖角色库/ROLE.md 常见说法；大小写不敏感匹配英文别名）。
KEYWORD_TAGS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("短线", ("short_term",)),
    ("超短", ("short_term",)),
    ("短打", ("short_term",)),
    ("快进快出", ("short_term",)),
    ("日内", ("short_term",)),
    ("游资", ("short_term", "chase")),
    ("打板", ("limit_up",)),
    ("涨停", ("limit_up",)),
    ("首板", ("limit_up",)),
    ("连板", ("limit_up",)),
    ("封板", ("limit_up",)),
    ("追涨", ("chase",)),
    ("追高", ("chase",)),
    ("接力", ("chase",)),
    ("半路", ("chase",)),
    ("低吸", ("dip_buy",)),
    ("潜伏", ("dip_buy",)),
    ("回调", ("dip_buy",)),
    ("抄底", ("dip_buy",)),
    ("趋势", ("trend",)),
    ("波段", ("trend",)),
    ("中线", ("trend",)),
    ("价值", ("value",)),
    ("基本面", ("value",)),
    ("长线", ("value",)),
    ("配置", ("value",)),
    ("量化", ("quant",)),
    ("高频", ("quant",)),
    ("重仓", ("concentrated",)),
    ("集中", ("concentrated",)),
    ("分散", ("diversified",)),
    ("均衡", ("diversified",)),
    ("组合", ("diversified",)),
    ("宏观", ("macro",)),
    ("政策", ("macro",)),
    ("周期", ("macro",)),
    ("新闻", ("macro",)),
    ("事件驱动", ("theme",)),
    ("题材", ("theme",)),
    ("short-term", ("short_term",)),
    ("short term", ("short_term",)),
    ("day trade", ("short_term",)),
    ("limit up", ("limit_up",)),
    ("momentum", ("chase",)),
    ("dip", ("dip_buy",)),
    ("trend", ("trend",)),
    ("value", ("value",)),
    ("macro", ("macro",)),
    ("theme", ("theme",)),
    ("quant", ("quant",)),
)


@dataclass(slots=True)
class TradeRecord:
    """一笔成交（由服务层从 oms_trade + 行情富化后传入）。"""

    code: str
    side: str
    qty: float
    price: float
    amount: float
    traded_at: datetime
    realized_pnl: float | None = None
    sector: str | None = None
    pct_chg: float | None = None
    is_limit_up: bool = False
    is_broken_board: bool = False
    is_limit_down: bool = False


@dataclass(slots=True)
class PositionRecord:
    code: str
    market_value: float = 0.0
    qty: float = 0.0
    sector: str | None = None


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _round(value: float | None, digits: int = 4) -> float | None:
    if value is None:
        return None
    return round(value, digits)


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def parse_role_md(content: str | None) -> dict[str, Any]:
    """从 ROLE.md 解析声明的评估模式（``模式：学徒`` / ``mode: apprentice``）。

    返回 ``{"mode": str|None, "declared_text": content}``；解析不到合法模式时 mode 为 None。
    """
    text = content or ""
    mode: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip().lstrip("#>*- ").strip()
        if not line:
            continue
        lowered = line.lower()
        if "模式" not in line and "mode" not in lowered:
            continue
        if "apprentice" in lowered or "学徒" in line or "模仿" in line:
            mode = "apprentice"
        elif "self_created" in lowered or "self-created" in lowered or "自创" in line or "自定义" in line:
            mode = "self_created"
        elif "hybrid" in lowered or "混合" in line:
            mode = "hybrid"
        if mode is not None:
            break
    return {"mode": mode, "declared_text": text}


def detect_declared_style(
    *,
    texts: Sequence[tuple[str, str | None]] = (),
    labels: Sequence[str | None] = (),
    labels_source: str = "labels",
) -> dict[str, Any]:
    """把声明文本/标签映射成规范化风格标签。

    ``texts`` 是 ``(source, text)`` 列表；``labels`` 是显式标签（中文或规范名）。
    返回 ``declared``（是否声明了可识别标签）、``labels``（规范标签）、``keywords``
    （命中的原文关键词）、``raw_labels``、``source``（第一条命中的来源，否则 none）。
    """
    tags: set[str] = set()
    keywords: list[str] = []
    raw_labels: list[str] = []
    label_source_found: str | None = None
    text_source_found: str | None = None
    for label in labels:
        if not label:
            continue
        raw = str(label).strip()
        if not raw:
            continue
        raw_labels.append(raw)
        lowered = raw.lower()
        matched = False
        if raw in STYLE_TAGS:
            tags.add(raw)
            matched = True
        else:
            for keyword, mapped in KEYWORD_TAGS:
                if keyword.lower() in lowered:
                    tags.update(mapped)
                    if keyword not in keywords:
                        keywords.append(keyword)
                    matched = True
        if matched and label_source_found is None:
            label_source_found = labels_source
    for text_source, text in texts:
        if not text:
            continue
        lowered = text.lower()
        matched_text = False
        for keyword, mapped in KEYWORD_TAGS:
            if keyword.lower() in lowered:
                tags.update(mapped)
                if keyword not in keywords:
                    keywords.append(keyword)
                matched_text = True
        if matched_text and text_source_found is None:
            text_source_found = text_source
    return {
        "declared": bool(tags),
        "labels": sorted(tags),
        "keywords": sorted(keywords),
        "raw_labels": sorted(set(raw_labels)),
        # 显式文本（ROLE.md / role.style）优先于标签列表。
        "source": text_source_found or label_source_found or "none",
    }


def sample_confidence(sample_size: int, min_sample: int = DEFAULT_MIN_SAMPLE) -> float:
    """样本量置信度：0 笔为 0；达到 ``max(20, min_sample*4)`` 笔封顶 1。"""
    if sample_size <= 0:
        return 0.0
    target = max(STRONG_SAMPLE_SIZE, int(min_sample) * 4)
    return round(_clamp01(float(sample_size) / float(target)), 4)


def compute_style_metrics(
    trades: Sequence[Mapping[str, Any] | TradeRecord],
    *,
    equity_series: Sequence[Any] = (),
    positions: Sequence[Mapping[str, Any] | PositionRecord] = (),
    equity_start: float | None = None,
    window_days: int = 20,
) -> dict[str, Any]:
    """从原始成交/持仓/权益序列计算行为指标字典（缺失字段一律 None）。"""
    normalized: list[dict[str, Any]] = []
    for item in trades:
        ts = _parse_ts(_get(item, "traded_at"))
        side = str(_get(item, "side", "") or "").lower()
        if ts is None or side not in ("buy", "sell"):
            continue
        qty = _num(_get(item, "qty")) or 0.0
        price = _num(_get(item, "price")) or 0.0
        amount = _num(_get(item, "amount"))
        if amount is None:
            amount = qty * price
        normalized.append(
            {
                "code": str(_get(item, "code", "") or ""),
                "side": side,
                "qty": qty,
                "price": price,
                "amount": amount,
                "traded_at": ts,
                "realized_pnl": _num(_get(item, "realized_pnl")),
                "sector": _get(item, "sector"),
                "pct_chg": _num(_get(item, "pct_chg")),
                "is_limit_up": bool(_get(item, "is_limit_up", False)),
                "is_broken_board": bool(_get(item, "is_broken_board", False)),
                "is_limit_down": bool(_get(item, "is_limit_down", False)),
            }
        )
    normalized.sort(key=lambda row: row["traded_at"])
    buys = [row for row in normalized if row["side"] == "buy"]
    sells = [row for row in normalized if row["side"] == "sell"]
    trade_count = len(normalized)
    buy_count = len(buys)
    sell_count = len(sells)

    # FIFO 配对买卖 → 持仓周期与（无 realized_pnl 时的）已实现盈亏。
    open_lots: dict[str, deque[list[float]]] = defaultdict(deque)
    holding_days_weighted = 0.0
    holding_qty_total = 0.0
    computed_closed_pnls: list[float] = []
    provided_closed_pnls: list[float] = []
    for row in normalized:
        code = row["code"]
        qty = row["qty"]
        price = row["price"]
        if row["side"] == "buy":
            if qty > 0:
                open_lots[code].append([row["traded_at"].timestamp(), qty, price])
            continue
        if row["realized_pnl"] is not None:
            provided_closed_pnls.append(row["realized_pnl"])
        remaining = qty
        lot_pnl = 0.0
        matched_qty = 0.0
        lots = open_lots[code]
        while remaining > 1e-9 and lots:
            lot = lots[0]
            take = min(remaining, lot[1])
            days = max(0.0, (row["traded_at"].timestamp() - lot[0]) / 86400.0)
            holding_days_weighted += days * take
            holding_qty_total += take
            lot_pnl += (price - lot[2]) * take
            matched_qty += take
            lot[1] -= take
            remaining -= take
            if lot[1] <= 1e-9:
                lots.popleft()
        if matched_qty > 0:
            computed_closed_pnls.append(lot_pnl)

    closed_pnls = provided_closed_pnls or computed_closed_pnls
    avg_holding_days = (
        holding_days_weighted / holding_qty_total if holding_qty_total > 0 else None
    )
    win_rate = (
        sum(1 for pnl in closed_pnls if pnl > 0) / len(closed_pnls) if closed_pnls else None
    )
    realized_pnl = (
        sum(provided_closed_pnls)
        if provided_closed_pnls
        else (sum(computed_closed_pnls) if computed_closed_pnls else None)
    )

    # 权益曲线：收益 / 波动 / 最大回撤 / 换手基数。
    points: list[tuple[date, float]] = []
    for entry in equity_series:
        if isinstance(entry, Mapping):
            day = entry.get("trade_date", entry.get("date"))
            value = _num(entry.get("equity_close", entry.get("equity")))
        elif isinstance(entry, (tuple, list)) and len(entry) >= 2:
            day, value = entry[0], _num(entry[1])
        else:
            day = _get(entry, "trade_date", _get(entry, "date"))
            value = _num(_get(entry, "equity_close", _get(entry, "equity")))
        if isinstance(day, datetime):
            day = day.date()
        if isinstance(day, date) and value is not None:
            points.append((day, value))
    points.sort(key=lambda pair: pair[0])
    return_pct: float | None = None
    volatility: float | None = None
    max_drawdown: float | None = None
    avg_equity: float | None = None
    latest_equity: float | None = None
    if points:
        latest_equity = points[-1][1]
        avg_equity = sum(value for _, value in points) / len(points)
        if points[0][1] > 0 and len(points) >= 2:
            return_pct = points[-1][1] / points[0][1] - 1.0
        if len(points) >= 2:
            returns: list[float] = []
            peak = points[0][1]
            worst_drawdown = 0.0
            for previous, current in itertools.pairwise(points):
                if previous[1] > 0:
                    returns.append(current[1] / previous[1] - 1.0)
                peak = max(peak, current[1])
                if peak > 0:
                    drawdown = (peak - current[1]) / peak
                    worst_drawdown = max(worst_drawdown, drawdown)
            if len(returns) >= 2:
                mean_return = sum(returns) / len(returns)
                variance = sum((r - mean_return) ** 2 for r in returns) / len(returns)
                volatility = math.sqrt(variance)
            max_drawdown = worst_drawdown
    if avg_equity is None and equity_start is not None and equity_start > 0:
        avg_equity = float(equity_start)
        latest_equity = float(equity_start)

    total_trade_amount = sum(row["amount"] for row in normalized)
    turnover = (
        total_trade_amount / avg_equity if avg_equity and avg_equity > 0 else None
    )

    # 持仓集中度（HHI）与仓位比例（持仓市值 / 最新权益）。
    position_values = [
        max(0.0, _num(_get(item, "market_value")) or 0.0) for item in positions
    ]
    total_mv = sum(position_values)
    concentration: float | None = None
    max_weight: float | None = None
    if total_mv > 0:
        weights = [value / total_mv for value in position_values if value > 0]
        concentration = sum(weight * weight for weight in weights)
        max_weight = max(weights) if weights else None
    position_ratio: float | None = None
    if latest_equity is not None and latest_equity > 0:
        position_ratio = total_mv / latest_equity

    # 板块/题材偏好（按买入金额加权）。
    sector_amount: dict[str, float] = {}
    for row in buys:
        sector = row["sector"]
        if sector:
            sector_amount[str(sector)] = sector_amount.get(str(sector), 0.0) + row["amount"]
    sector_total = sum(sector_amount.values())
    sector_preference: dict[str, float] = {}
    top_sector: str | None = None
    top_sector_share: float | None = None
    if sector_total > 0:
        sector_preference = {
            name: round(amount / sector_total, 4)
            for name, amount in sorted(
                sector_amount.items(), key=lambda pair: pair[1], reverse=True
            )
        }
        top_sector = next(iter(sector_preference))
        top_sector_share = sector_preference[top_sector]

    # 涨跌停/炸板参与与追涨/低吸倾向（买入侧）。
    limit_up_participation: float | None = None
    broken_board_participation: float | None = None
    limit_down_participation: float | None = None
    chasing_score: float | None = None
    dip_buy_score: float | None = None
    if buy_count > 0:
        limit_up_participation = sum(1 for row in buys if row["is_limit_up"]) / buy_count
        broken_board_participation = (
            sum(1 for row in buys if row["is_broken_board"]) / buy_count
        )
        limit_down_participation = (
            sum(1 for row in buys if row["is_limit_down"]) / buy_count
        )
        with_pct = [row for row in buys if row["pct_chg"] is not None]
        if with_pct:
            chasing_score = (
                sum(1 for row in with_pct if row["pct_chg"] >= CHASE_PCT_THRESHOLD)
                / len(with_pct)
            )
            dip_buy_score = (
                sum(1 for row in with_pct if row["pct_chg"] <= DIP_BUY_PCT_THRESHOLD)
                / len(with_pct)
            )

    active_days = len({row["traded_at"].date() for row in normalized})
    return {
        "trade_count": trade_count,
        "buy_count": buy_count,
        "sell_count": sell_count,
        "active_days": active_days,
        "trade_frequency_per_day": _round(trade_count / max(1, int(window_days))) if trade_count else 0.0,
        "total_trade_amount": _round(total_trade_amount, 2),
        "avg_trade_amount": _round(total_trade_amount / trade_count, 2) if trade_count else None,
        "turnover": _round(turnover),
        "return_pct": _round(return_pct, 6),
        "volatility": _round(volatility, 6),
        "max_drawdown": _round(max_drawdown, 6),
        "realized_pnl": _round(realized_pnl, 2),
        "win_rate": _round(win_rate),
        "avg_holding_days": _round(avg_holding_days),
        "position_concentration": _round(concentration),
        "max_position_weight": _round(max_weight),
        "position_ratio": _round(position_ratio),
        "limit_up_participation": _round(limit_up_participation),
        "broken_board_participation": _round(broken_board_participation),
        "limit_down_participation": _round(limit_down_participation),
        "chasing_score": _round(chasing_score),
        "dip_buy_score": _round(dip_buy_score),
        "sector_preference": sector_preference,
        "top_sector": top_sector,
        "top_sector_share": _round(top_sector_share),
    }


def build_style_vector(metrics: Mapping[str, Any]) -> dict[str, float]:
    """把指标压成 0..1 的风格向量（缺失维度不填，避免用 0 冒充）。"""
    vector: dict[str, float] = {}

    def put(key: str, value: float | None) -> None:
        if value is not None:
            vector[key] = round(_clamp01(value), 4)

    turnover = _num(metrics.get("turnover"))
    if turnover is not None:
        put("turnover", turnover / TURNOVER_VECTOR_CAP)
    frequency = _num(metrics.get("trade_frequency_per_day"))
    if frequency is not None and int(metrics.get("trade_count") or 0) > 0:
        put("frequency", frequency / FREQUENCY_VECTOR_CAP)
    holding = _num(metrics.get("avg_holding_days"))
    if holding is not None:
        put("short_holding", 1.0 - min(holding, HOLDING_DAYS_VECTOR_CAP) / HOLDING_DAYS_VECTOR_CAP)
    for key in (
        "position_concentration",
        "position_ratio",
        "limit_up_participation",
        "broken_board_participation",
        "chasing_score",
        "dip_buy_score",
        "win_rate",
    ):
        put(key, _num(metrics.get(key)))
    return vector


def vector_distance(a: Mapping[str, float], b: Mapping[str, float]) -> float | None:
    """两个风格向量的归一化欧氏距离（0..1，仅在共同维度上计算）；无共同维度返回 None。"""
    common = [
        key
        for key in a.keys() & b.keys()
        if _num(a.get(key)) is not None and _num(b.get(key)) is not None
    ]
    if not common:
        return None
    mean_sq = sum((float(a[key]) - float(b[key])) ** 2 for key in common) / len(common)
    return round(math.sqrt(mean_sq), 4)


def stability_from_vectors(
    previous_vector: Mapping[str, float] | None,
    current_vector: Mapping[str, float] | None,
) -> float | None:
    """稳定性：与上一窗口的相似度（1 - 距离）；缺向量或无共同维度为 None。"""
    if not previous_vector or not current_vector:
        return None
    distance = vector_distance(previous_vector, current_vector)
    if distance is None:
        return None
    return round(_clamp01(1.0 - distance), 4)


def differentiation_from_vectors(
    current_vector: Mapping[str, float] | None,
    peer_vectors: Sequence[Mapping[str, float]] | None,
) -> float | None:
    """差异化：与同窗口其他 agent 的平均风格距离；没有可比较 peer 返回 None。"""
    if not current_vector or not peer_vectors:
        return None
    distances = [
        distance
        for peer in peer_vectors
        if peer and (distance := vector_distance(current_vector, peer)) is not None
    ]
    if not distances:
        return None
    return round(_clamp01(sum(distances) / len(distances)), 4)


def benchmark_similarity(
    style_vector: Mapping[str, float] | None,
    benchmark_features: Mapping[str, Any] | None,
) -> float | None:
    """风格向量与导师基准特征的相似度（1 - 归一化距离）；无可比维度返回 None。

    只有服务层确认存在可靠映射（confidence 达标）时才可调用，不可伪造数值。
    """
    if not style_vector or not benchmark_features:
        return None
    benchmark_vector: dict[str, float] = {}
    for key, value in benchmark_features.items():
        number = _num(value)
        if number is not None:
            benchmark_vector[str(key)] = _clamp01(number)
    distance = vector_distance(style_vector, benchmark_vector)
    if distance is None:
        return None
    return round(_clamp01(1.0 - distance), 4)


def _pred_short_term(metrics: Mapping[str, Any]) -> bool | None:
    holding = _num(metrics.get("avg_holding_days"))
    if holding is None:
        return None
    return holding <= 3.0


def _pred_limit_up(metrics: Mapping[str, Any]) -> bool | None:
    value = _num(metrics.get("limit_up_participation"))
    if value is None or int(metrics.get("buy_count") or 0) == 0:
        return None
    return value >= 0.3


def _pred_chase(metrics: Mapping[str, Any]) -> bool | None:
    value = _num(metrics.get("chasing_score"))
    return None if value is None else value >= 0.5


def _pred_dip_buy(metrics: Mapping[str, Any]) -> bool | None:
    value = _num(metrics.get("dip_buy_score"))
    return None if value is None else value >= 0.3


def _pred_trend(metrics: Mapping[str, Any]) -> bool | None:
    holding = _num(metrics.get("avg_holding_days"))
    return None if holding is None else holding >= 5.0


def _pred_value(metrics: Mapping[str, Any]) -> bool | None:
    holding = _num(metrics.get("avg_holding_days"))
    return None if holding is None else holding >= 10.0


def _pred_quant(metrics: Mapping[str, Any]) -> bool | None:
    value = _num(metrics.get("trade_frequency_per_day"))
    return None if value is None else value >= 2.0


def _pred_concentrated(metrics: Mapping[str, Any]) -> bool | None:
    value = _num(metrics.get("position_concentration"))
    return None if value is None else value >= 0.5


def _pred_diversified(metrics: Mapping[str, Any]) -> bool | None:
    value = _num(metrics.get("position_concentration"))
    return None if value is None else value <= 0.35


#: 标签 → 行为判据。macro/theme 等无法从成交观察的标签故意不在表里。
SELF_CONSISTENCY_PREDICATES = {
    "short_term": _pred_short_term,
    "limit_up": _pred_limit_up,
    "chase": _pred_chase,
    "dip_buy": _pred_dip_buy,
    "trend": _pred_trend,
    "value": _pred_value,
    "quant": _pred_quant,
    "concentrated": _pred_concentrated,
    "diversified": _pred_diversified,
}


def self_consistency(
    metrics: Mapping[str, Any], labels: Sequence[str]
) -> tuple[float | None, list[str]]:
    """声明标签与行为指标的一致度（可观察标签命中比例）；无可观察标签返回 None。"""
    scores: list[bool] = []
    unobservable: list[str] = []
    undetermined: list[str] = []
    for label in labels:
        predicate = SELF_CONSISTENCY_PREDICATES.get(label)
        if predicate is None:
            unobservable.append(label)
            continue
        result = predicate(metrics)
        if result is None:
            undetermined.append(label)
        else:
            scores.append(bool(result))
    notes: list[str] = []
    if unobservable:
        notes.append(f"声明标签暂无可观察交易维度：{', '.join(sorted(unobservable))}")
    if undetermined and not scores:
        notes.append(f"样本不足以验证声明标签：{', '.join(sorted(undetermined))}")
    if not scores:
        return None, notes
    return round(sum(scores) / len(scores), 4), notes


def evaluate_style(
    trades: Sequence[Mapping[str, Any] | TradeRecord],
    *,
    equity_series: Sequence[Any] = (),
    positions: Sequence[Mapping[str, Any] | PositionRecord] = (),
    equity_start: float | None = None,
    window_days: int = 20,
    declared_style: Mapping[str, Any] | None = None,
    mode: str | None = None,
    min_sample: int = DEFAULT_MIN_SAMPLE,
    previous_vector: Mapping[str, float] | None = None,
    peer_vectors: Sequence[Mapping[str, float]] | None = None,
) -> dict[str, Any]:
    """汇总一次窗口评估：指标 + 向量 + 自洽度/稳定性/差异化/置信度/状态。"""
    resolved_mode = mode if mode in EVALUATION_MODES else INCUBATING_MODE
    metrics = compute_style_metrics(
        trades,
        equity_series=equity_series,
        positions=positions,
        equity_start=equity_start,
        window_days=window_days,
    )
    vector = build_style_vector(metrics)
    sample_size = int(metrics.get("trade_count") or 0)
    declared = dict(declared_style or {"declared": False, "labels": [], "source": "none"})
    declared.setdefault("declared", bool(declared.get("labels")))
    declared.setdefault("labels", [])
    notes: list[str] = []
    self_score: float | None = None
    if resolved_mode == INCUBATING_MODE:
        signature = "incubating"
        notes.append("孵化期/未声明角色：不做统一模板打分，仅记录事实指标")
    elif not declared.get("declared"):
        signature = "incubating"
        notes.append("未声明可识别风格：按孵化期处理，暂不自洽评分")
    elif sample_size == 0:
        signature = "insufficient_sample"
        notes.append("窗口内无成交：样本不足，置信度为 0")
    else:
        self_score, self_notes = self_consistency(metrics, declared.get("labels", []))
        notes.extend(self_notes)
        signature = "evaluated" if sample_size >= max(1, int(min_sample)) else "insufficient_sample"
        if signature == "insufficient_sample":
            notes.append(f"样本量 {sample_size} < 最小样本 {min_sample}：置信度偏低")
    confidence = sample_confidence(sample_size, min_sample)
    stability = stability_from_vectors(previous_vector, vector)
    differentiation = differentiation_from_vectors(vector, peer_vectors)
    return {
        "mode": resolved_mode,
        "sample_size": sample_size,
        "metrics": metrics,
        "style_vector": vector,
        "declared_style": declared,
        "self_consistency": self_score,
        "stability": stability,
        "differentiation": differentiation,
        "confidence": confidence,
        "evaluation_status": signature,
        "notes": notes,
    }


def entropy_from_counts(counts: Mapping[str, int | float]) -> float:
    """分布香农熵（以 2 为底）；空分布或单一取值返回 0.0。"""
    total = sum(float(value) for value in counts.values() if float(value) > 0)
    if total <= 0:
        return 0.0
    entropy = 0.0
    for value in counts.values():
        number = float(value)
        if number <= 0:
            continue
        probability = number / total
        entropy -= probability * math.log2(probability)
    return round(entropy, 4)
