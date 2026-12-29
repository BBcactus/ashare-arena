"""个股相对强度 RS（vs 板块 / vs 指数）——纯计算，零框架依赖（item 176）。

口径（`docs/relative-strength.md`，实现与文档必须逐字一致）：

- **窗口**按交易日数，不是自然日：`window=20` 取「最新交易日往前第 20 个交易日」。
  锚点日由 `WindowClosesSnapshot.anchors` 给出（仓储从 `kline_daily` 的
  distinct 交易日历算），本模块只吃日期，不自己推日历。
- **区间收益** `r = close_T / close_anchor - 1`（比例，0.0512 = +5.12%，quantize 到
  4 位小数，与 `kline_daily.change_pct` 同口径）。停牌股取「≤ 锚点日的最后一根收盘」
  （前向填充），不是跳过。
- **板块基准** = 成分股区间收益的**等权平均**（算术平均，不做市值加权）。成员里当日
  无日线（停牌）或窗口不足的**不进平均**，只计数（`benchmark_missing`）——把停牌股按
  0 收益摊进去会稀释板块涨幅，是错的。
- **指数基准** = 指数自身区间收益（`index_kline`）。
- **RS** = `stock_return - benchmark_return`，即**超额收益**（比例差，0.05 = 跑赢
  5 个百分点）。用差不用比值：基准收益接近 0 时比值会炸成天文数字，差永远可解释。
- **分位** = 同一窗口 + 同一基准下，全市场（或指定板块内）有效 RS 的经验 CDF：
  `count(rs_i <= rs) / N`，取值 0..1；`rank` 是 RS 降序位次（1 = 最强），与排序方向无关。
- **盘中实时**（item 490）：连续竞价且实时源新鲜时，`close_T` 取实时价、指数基准取实时
  点位；锚点仍取历史日线。没有实时价的停牌股回退最后一根日线并标 `stale`，**不参与**
  板块等权、分位与位次。盘后/非交易时段/实时源不可用一律保持日线截面。
- 缺值一律 `None`（进 gap），绝不填 0。
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

from app.marketdata.domain.models import PRICE, RATIO

#: 文档推荐的两档回看窗口（交易日）。接口允许 1..MAX_WINDOW，这两档只是常用值。
RS_WINDOWS: tuple[int, ...] = (20, 60)
#: 窗口上限：约一年交易日，再长就该走月线/回测，不该在日线读路径上现算。
MAX_WINDOW = 250
#: 收益/RS/分位的量化位数：与 change_pct（RATIO 4 位）一致，1bp 粒度。
RATIO_QUANT = Decimal("0.0001")
PERCENTILE_QUANT = Decimal("0.0001")


@dataclass(frozen=True, slots=True)
class WindowCloses:
    """一只股票在某个锚点快照里的收盘价：`closes[window]` = 锚点日（或之前最后一根）收盘。"""

    code: str
    name: str | None
    close_now: PRICE
    trade_date: date
    ingested_at: datetime
    closes: Mapping[int, PRICE | None]
    #: 实时截面里该股没有可用实时价（停牌/上游未返回），`close_now` 回退最后一根日线。
    #: 日线截面恒为 False；实时截面里 stale 行不参与板块等权、分位与位次。
    stale: bool = False


@dataclass(frozen=True, slots=True)
class WindowClosesSnapshot:
    """一次取数的截面：`trade_date` 是事实交易日，`anchors[window]` 是各窗口锚点日。"""

    trade_date: date
    anchors: Mapping[int, date]
    rows: list[WindowCloses]
    #: True = 盘中实时截面（`close_now` 是实时价，`trade_date` 是当天）；False = 日线截面。
    realtime: bool = False
    #: 实时截面的报价时点（全市场最晚的 as_of）；日线截面为 None。
    as_of: datetime | None = None


def normalize_windows(windows: Iterable[int]) -> tuple[int, ...]:
    """窗口入参：去重、保序、校验 1..MAX_WINDOW。"""
    out: list[int] = []
    for raw in windows:
        window = int(raw)
        if not 1 <= window <= MAX_WINDOW:
            raise ValueError(f"window 必须在 1..{MAX_WINDOW}，收到 {window}")
        if window not in out:
            out.append(window)
    if not out:
        raise ValueError("windows 不能为空")
    return tuple(out)


def period_return(close_now: PRICE | None, close_anchor: PRICE | None) -> RATIO | None:
    """区间收益 `close_now / close_anchor - 1`；任一价缺失或锚点价非正 → None。"""
    if close_now is None or close_anchor is None or close_anchor <= 0:
        return None
    return ((Decimal(close_now) / Decimal(close_anchor)) - 1).quantize(
        RATIO_QUANT, rounding=ROUND_HALF_UP
    )


def equal_weight_return(returns: Iterable[RATIO | None]) -> RATIO | None:
    """等权平均；`None` 不参与平均（停牌/窗口不足不按 0 摊入）。全 None → None。"""
    values = [Decimal(r) for r in returns if r is not None]
    if not values:
        return None
    return (sum(values, Decimal(0)) / len(values)).quantize(
        RATIO_QUANT, rounding=ROUND_HALF_UP
    )


def excess_return(stock_return: RATIO | None, benchmark_return: RATIO | None) -> RATIO | None:
    """RS = 个股收益 − 基准收益（百分点差）；基准缺失时 RS 不可算，返回 None。"""
    if stock_return is None or benchmark_return is None:
        return None
    return (Decimal(stock_return) - Decimal(benchmark_return)).quantize(
        RATIO_QUANT, rounding=ROUND_HALF_UP
    )


def percentile_ranks(values: Mapping[str, RATIO | None]) -> dict[str, RATIO]:
    """经验 CDF：`count(<= rs_i) / N`（0..1，4 位小数），只算非 None 的。

    批量而不是逐行：全市场 5576 只逐行扫样本是 O(n²)（实测 3s+）；这里排序一次再
    `bisect_right`，O(n log n)。
    """
    population = sorted(Decimal(v) for v in values.values() if v is not None)
    if not population:
        return {}
    total = Decimal(len(population))
    return {
        code: (Decimal(bisect_right(population, Decimal(value))) / total).quantize(
            PERCENTILE_QUANT, rounding=ROUND_HALF_UP
        )
        for code, value in values.items()
        if value is not None
    }


def rank_positions(values: Mapping[str, RATIO | None]) -> dict[str, int]:
    """RS 降序位次（1 = 最强，同值按 code 升序稳定）；None 不进榜。"""
    ordered = sorted(
        ((Decimal(value), code) for code, value in values.items() if value is not None),
        key=lambda pair: (-pair[0], pair[1]),
    )
    return {code: position for position, (_, code) in enumerate(ordered, 1)}


def pick_primary_board(
    board_codes: Sequence[str], board_sizes: Mapping[str, int]
) -> str | None:
    """所属板块 = 成分最多的那个（一级行业），并列取 board_code 最小。

    为什么不用最细行业：东财行业板块是申万三级口径，最细一级可能只有 1 只股票，
    基准就退化成「个股自己」，RS 恒为 0；也不按名字里的 Ⅱ/Ⅲ 后缀判断——上游命名
    并不统一（`房地产综合服务` 就是三级却没有后缀）。成分数是最可靠的口径。
    """
    if not board_codes:
        return None
    return min(board_codes, key=lambda code: (-int(board_sizes.get(code, 0)), code))
