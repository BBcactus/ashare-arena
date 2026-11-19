"""情绪指标与连板天梯（纯函数，零依赖）。

照搬龙头战法 `compute_emotion` 的口径，但**数字全部由工具算**（CLAUDE.md 铁律 1），
agent 只读结论。所有比例都是 ratio（0.0512 = +5.12%），金额是元。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

ZERO = Decimal(0)
ONE = Decimal(1)
PCT = Decimal("0.0001")


def _dec(value) -> Decimal | None:
    if value is None or value == "":
        return None
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _ratio(value: Decimal | None) -> Decimal | None:
    if value is None:
        return None
    return value.quantize(PCT, rounding=ROUND_HALF_UP)


def _safe_div(a: Decimal | int, b: Decimal | int | None) -> Decimal | None:
    if not b:
        return None
    return Decimal(a) / Decimal(b)


@dataclass(frozen=True, slots=True)
class LadderStock:
    code: str
    name: str
    price: Decimal | None = None
    change_pct: Decimal | None = None
    seal_ratio: Decimal | None = None
    first_limit_time: str | None = None

    def to_payload(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "price": None if self.price is None else str(self.price),
            "change_pct": None if self.change_pct is None else str(self.change_pct),
            "seal_ratio": None if self.seal_ratio is None else str(self.seal_ratio),
            "first_limit_time": self.first_limit_time,
        }


@dataclass(frozen=True, slots=True)
class LadderLevel:
    """一档连板：`days=1` 是首板，`days=3` 是 3 板。"""

    days: int
    count: int
    stocks: tuple[LadderStock, ...]

    def to_payload(self) -> dict:
        return {
            "days": self.days,
            "label": "首板" if self.days <= 1 else f"{self.days}板",
            "count": self.count,
            "stocks": [stock.to_payload() for stock in self.stocks],
        }


@dataclass(frozen=True, slots=True)
class WeatherCell:
    key: str
    label: str
    value: str
    state: str          # good / mid / bad
    hint: str = ""

    def to_payload(self) -> dict:
        return {"key": self.key, "label": self.label, "value": self.value, "state": self.state, "hint": self.hint}


@dataclass(frozen=True, slots=True)
class EmotionBoard:
    """一天的盘面情绪。盘中每小时算一次，收盘后落 `emotion_daily`。"""

    trade_date: date
    zt_count: int
    zb_count: int
    dt_count: int
    max_board: int
    ladder: tuple[LadderLevel, ...]
    zb_rate: Decimal | None = None
    promote_rate: Decimal | None = None
    premium_avg: Decimal | None = None
    sentiment: str = "unknown"
    metrics: dict = field(default_factory=dict)
    weather: tuple[WeatherCell, ...] = ()
    warnings: tuple[str, ...] = ()

    def to_payload(self) -> dict:
        return {
            "trade_date": self.trade_date.isoformat(),
            "zt_count": self.zt_count,
            "zb_count": self.zb_count,
            "dt_count": self.dt_count,
            "max_board": self.max_board,
            "zb_rate": None if self.zb_rate is None else str(self.zb_rate),
            "promote_rate": None if self.promote_rate is None else str(self.promote_rate),
            "premium_avg": None if self.premium_avg is None else str(self.premium_avg),
            "sentiment": self.sentiment,
            "metrics": self.metrics,
            "weather": [cell.to_payload() for cell in self.weather],
            "ladder": [level.to_payload() for level in self.ladder],
            "warnings": list(self.warnings),
        }


def _g(stock, key, default=None):
    """三池既可能是 domain 对象，也可能已被 `to_payload()` 成 dict。"""
    if isinstance(stock, dict):
        return stock.get(key, default)
    return getattr(stock, key, default)


def build_ladder(zt_stocks, *, top_per_level: int = 0) -> tuple[LadderLevel, ...]:
    """按连板数分档。`top_per_level>0` 时每档只留封单比最高的几只。"""
    buckets: dict[int, list[LadderStock]] = {}
    for stock in zt_stocks:
        days = max(1, int(_g(stock, "board_count") or _g(stock, "limit_days") or 1))
        first = _g(stock, "first_limit_time")
        if isinstance(first, datetime):
            first = first.strftime("%H:%M:%S")
        elif isinstance(first, str) and "T" in first:
            first = first.split("T", 1)[1][:8]
        buckets.setdefault(days, []).append(
            LadderStock(
                code=str(_g(stock, "code", "")),
                name=str(_g(stock, "name", "")),
                price=_dec(_g(stock, "price")),
                change_pct=_dec(_g(stock, "change_pct")),
                seal_ratio=_dec(_g(stock, "seal_ratio")),
                first_limit_time=first,
            )
        )
    levels: list[LadderLevel] = []
    for days in sorted(buckets, reverse=True):
        stocks = sorted(
            buckets[days],
            key=lambda s: (s.seal_ratio if s.seal_ratio is not None else ZERO),
            reverse=True,
        )
        if top_per_level:
            stocks = stocks[:top_per_level]
        levels.append(LadderLevel(days=days, count=len(buckets[days]), stocks=tuple(stocks)))
    return tuple(levels)


def build_metrics(
    *,
    zt_count: int,
    zb_count: int,
    dt_count: int,
    max_board: int,
    prev_zt_count: int | None = None,
    seal_ratios: list[Decimal] | None = None,
    promotions: int | None = None,
    ladder_2plus: int | None = None,
    premium: Decimal | None = None,
) -> dict:
    """六项核心指标，全部归一化到 0..1 便于前端画温度条。"""
    zt_growth = None
    if prev_zt_count:
        zt_growth = _ratio((Decimal(zt_count) - Decimal(prev_zt_count)) / Decimal(prev_zt_count))
    ladder_health = None
    if zt_count and ladder_2plus is not None:
        ladder_health = _ratio(Decimal(ladder_2plus) / Decimal(zt_count))
    height = _ratio(min(Decimal(max_board) / Decimal(5), ONE))
    seal_strength = None
    if seal_ratios:
        avg = sum(seal_ratios) / Decimal(len(seal_ratios))
        seal_strength = _ratio(min(avg / Decimal("0.03"), ONE))
    break_heat = _ratio(min(_safe_div(zb_count, zt_count) or ZERO, ONE)) if zt_count else None
    loss_heat = _ratio(min(_safe_div(dt_count, zt_count) or ZERO, ONE)) if zt_count else None
    promote_rate = None
    if promotions is not None and prev_zt_count:
        promote_rate = _ratio(Decimal(promotions) / Decimal(prev_zt_count))
    return {
        "zt_growth": _s(zt_growth),
        "ladder_health": _s(ladder_health),
        "height": _s(height),
        "seal_strength": _s(seal_strength),
        "break_heat": _s(break_heat),
        "loss_heat": _s(loss_heat),
        "promote_rate": _s(promote_rate),
        "premium_avg": _s(premium),
    }


def _s(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def judge_sentiment(metrics: dict) -> str:
    """五档：冰点 / 退潮 / 震荡 / 修复 / 高潮。缺指标按中性处理，不臆造。"""
    def num(key: str, default: float) -> float:
        value = metrics.get(key)
        return float(value) if value is not None else default

    score = 0
    if num("zt_growth", 0) > 0.2:
        score += 2
    elif num("zt_growth", 0) < -0.3:
        score -= 2
    if num("ladder_health", 0.3) > 0.4:
        score += 1
    if num("height", 0.4) >= 0.6:
        score += 1
    if num("break_heat", 0.3) > 0.5:
        score -= 2
    if num("loss_heat", 0) > 0.2:
        score -= 2
    if num("seal_strength", 0.3) > 0.5:
        score += 1
    if num("premium_avg", 0) > 0.02:
        score += 1
    if score >= 4:
        return "高潮"
    if score >= 1:
        return "修复"
    if score <= -3:
        return "冰点"
    if score <= -1:
        return "退潮"
    return "震荡"


def build_weather(
    *,
    zt_count: int,
    zb_count: int,
    dt_count: int,
    max_board: int,
    metrics: dict,
) -> tuple[WeatherCell, ...]:
    """首页 6 格天气卡：红=好、灰=中、绿=差（与个股涨跌色一致）。"""
    def state_of(value: float, good: float, bad: float) -> str:
        if value >= good:
            return "good"
        if value <= bad:
            return "bad"
        return "mid"

    zb_rate = zb_count / zt_count if zt_count else 0.0
    premium = float(metrics.get("premium_avg") or 0)
    cells = [
        WeatherCell("zt", "涨停家数", f"{zt_count} 家", state_of(zt_count, 60, 20), "越多越热"),
        WeatherCell("zb", "炸板率", f"{zb_rate * 100:.1f}%", "bad" if zb_rate > 0.4 else ("good" if zb_rate < 0.2 else "mid"), "越低越好"),
        WeatherCell("height", "最高连板", f"{max_board} 板", "good" if max_board >= 5 else ("mid" if max_board >= 3 else "bad"), "空间高度"),
        WeatherCell("premium", "打板溢价", f"{premium * 100:+.2f}%", "good" if premium > 0.02 else ("bad" if premium < 0 else "mid"), "昨日涨停今日表现"),
        WeatherCell("dt", "跌停家数", f"{dt_count} 家", "bad" if dt_count >= 10 else ("mid" if dt_count >= 3 else "good"), "亏钱效应"),
        WeatherCell("seal", "封板强度", f"{float(metrics.get('seal_strength') or 0) * 100:.0f}", "good" if float(metrics.get("seal_strength") or 0) > 0.60 else ("bad" if float(metrics.get("seal_strength") or 0) < 0.25 else "mid"), "封单额/流通市值"),
    ]
    return tuple(cells)
