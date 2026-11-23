"""情绪指标与连板天梯（纯函数，零依赖）。

按内部研究口径计算（2026-11 版），**数字全部由工具算**（CLAUDE.md 铁律 1），
agent 只读结论。所有比例都是 ratio（0.0512 = +5.12%），金额是元。
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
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


# 单日「昨日涨停股今日平均涨幅」的物理上限是当日涨停板幅度（主板 10% / 创业科创 20% /
# 北交 30%），所以 ratio 口径下 |v| 不可能超过 0.30。超过它的一定是百分数。
PREMIUM_RATIO_MAX = Decimal("0.30")


def normalize_premium_ratio(value: Decimal | None) -> Decimal | None:
    """把 `emotion_daily.premium_avg` 统一成 ratio（0.0769 = +7.69%）。

    为什么需要这个函数（`docs/data-audit-2026-11-23.md` M4）：旧引擎写的是**百分数**
    （-3.4 = -3.4%），2026-11-23 起新引擎写 ratio（0.0769）。历史页直接把库值乘 100 显示，
    于是 -3.4 变成了「-340.00%」。

    判定用**量级**而不是写入日期：库里没有版本列，读路径也可能是脚本执行前的旧库。
    阈值 `PREMIUM_RATIO_MAX = 0.30` 的依据是涨停板幅度上限——ratio 永远到不了 0.30 以上，
    而旧引擎的百分数经常超过（-3.4、1.412、4.91）。`abs(v) > 0.30` → 除 100，其余原样。

    残余边界：旧引擎也写过 |v| ≤ 0.30 的百分数（如 0.118 = 0.118%），量级上与 ratio 无法
    区分，读路径不猜；这类历史行由一次性脚本 `scripts/normalize_pct_columns.py` 按
    「2026-11-23 之前」的日期切分修库（脚本按日期 + 量级判定，跑完幂等）。
    """
    value = _dec(value)
    if value is None:
        return None
    if abs(value) > PREMIUM_RATIO_MAX:
        return value / Decimal(100)
    return value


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
    zt_stocks: Sequence[object] = (),
    zb_stocks: Sequence[object] = (),
    prev_red_rate: Decimal | None = None,
) -> tuple[WeatherCell, ...]:
    """首页 6 格天气卡：只放「前面大卡没有的第二层信息」，红=好、灰=中、绿=差。

    不复述涨停家数/炸板率/跌停家数/最高板/打板溢价/封板强度（这些在情绪大卡与 6 项指标里），
    而是回答「板的质量好不好」：连板厚度、封单厚度、卡位早晚、换手分歧、炸板承接、昨日红盘率。
    """
    def state_of(value: float | None, good: float, bad: float) -> str:
        if value is None:
            return "mid"
        if value >= good:
            return "good"
        if value <= bad:
            return "bad"
        return "mid"

    stocks = [_as_dict(item) for item in zt_stocks]
    broken = [_as_dict(item) for item in zb_stocks]
    total = len(stocks)

    boards = [_int(stock.get("board_count") or stock.get("limit_days")) for stock in stocks]
    lianban = sum(1 for value in boards if value and value >= 2)
    lianban_ratio = (lianban / total) if total else None

    seal_amounts = [_dec(stock.get("seal_amount")) for stock in stocks]
    seal_amounts = [value for value in seal_amounts if value is not None and value > 0]
    avg_seal = sum(seal_amounts) / len(seal_amounts) if seal_amounts else None

    seals = sorted(filter(None, (_minutes(stock.get("first_limit_time")) for stock in stocks)))
    median_seal = seals[(len(seals) - 1) // 2] if seals else None

    turnovers = [_dec(stock.get("turnover_pct")) for stock in stocks]
    turnovers = [value for value in turnovers if value is not None]
    avg_turnover = sum(turnovers) / len(turnovers) if turnovers else None

    gains = [_dec(stock.get("change_pct")) for stock in broken]
    gains = [value for value in gains if value is not None]
    avg_gain = sum(gains) / len(gains) if gains else None

    cells = [
        WeatherCell(
            "lianban",
            "连板厚度",
            f"{lianban}/{total} 只" if total else "—",
            state_of(lianban_ratio, 0.30, 0.12),
            "2 板及以上占比",
        ),
        WeatherCell(
            "seal_amount",
            "平均封单",
            f"{float(avg_seal) / 1e8:.2f} 亿" if avg_seal is not None else "—",
            state_of(float(avg_seal) / 1e8 if avg_seal is not None else None, 1.0, 0.2),
            "封单额均值",
        ),
        WeatherCell(
            "first_seal",
            "首封中位",
            _clock(median_seal) if median_seal is not None else "—",
            "good" if median_seal is not None and median_seal <= 10 * 60 else ("bad" if median_seal is not None and median_seal >= 13 * 60 else "mid"),
            "越早越强",
        ),
        WeatherCell(
            "turnover",
            "涨停均换手",
            f"{float(avg_turnover) * 100:.1f}%" if avg_turnover is not None else "—",
            "good" if avg_turnover is not None and avg_turnover <= Decimal("0.08") else ("bad" if avg_turnover is not None and avg_turnover >= Decimal("0.15") else "mid"),
            "越低越惜筹",
        ),
        WeatherCell(
            "zb_gain",
            "炸板均涨幅",
            f"{float(avg_gain) * 100:+.2f}%" if avg_gain is not None else "—",
            state_of(float(avg_gain) * 100 if avg_gain is not None else None, 2.0, -1.0),
            "炸板后承接",
        ),
        WeatherCell(
            "red_rate",
            "昨涨停红盘率",
            f"{float(prev_red_rate) * 100:.1f}%" if prev_red_rate is not None else "—",
            state_of(float(prev_red_rate) if prev_red_rate is not None else None, 0.60, 0.35),
            "昨日涨停今日收红占比",
        ),
    ]
    return tuple(cells)


def _as_dict(item: object) -> dict:
    if isinstance(item, dict):
        return item
    payload = getattr(item, "to_payload", None)
    if callable(payload):
        return payload()
    return {key: getattr(item, key, None) for key in ("board_count", "limit_days", "seal_amount", "first_limit_time", "turnover_pct", "change_pct")}


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _minutes(value) -> int | None:
    """首封时间（datetime / ISO 字符串 / "09:35:00" / "093500"）→ 当日分钟数（北京时间）。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        moment = value
        if moment.tzinfo is not None:
            moment = moment.astimezone(timezone(timedelta(hours=8)))
        return moment.hour * 60 + moment.minute
    text = str(value).strip()
    if text.isdigit():
        digits = text.zfill(6)
        hour, minute = int(digits[:2]), int(digits[2:4])
        return hour * 60 + minute if hour < 24 else None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        moment = None
    if moment is not None:
        if moment.tzinfo is not None:
            moment = moment.astimezone(timezone(timedelta(hours=8)))
        return moment.hour * 60 + moment.minute
    parts = text.split(":")
    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
        hour, minute = int(parts[0]), int(parts[1])
        return hour * 60 + minute if hour < 24 else None
    return None


def _clock(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"
