"""单一价格区间事实源：涨跌停 ∩ 价格笼子。

口径唯一事实来源：`docs/design/execution-chain.md` §9.2 / §16.4、
`docs/trading-rules-reference.md` §3。

- **涨跌停**：`quote.limit_up` / `quote.limit_down`；上市初期无涨跌幅时两者为
  `None`，此时跳过涨跌停约束（缺数据不当 0）。
- **价格笼子**（仅科创/创业）：买 ≤ 基准×102%，卖 ≥ 基准×98%。基准选择沿用
  `matching.price_cage` 的历史口径——买 `ask1 → bid1 → last → prev_close`，
  卖 `bid1 → ask1 → last → prev_close`。
- **有效区间**：非空下沿取 max、非空上沿取 min（交集）。`basis` 记录实际生效的
  笼子基准；只有涨跌停时是 `"limit"`，两者都无时是 `"none"`。
- **缺字段**：相应字段保持 `None` 并记进 `gaps`，不填 0。

本模块是纯函数：不碰数据库、不读时钟，`as_of` 取自行情切片。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Protocol

from app.shared.kernel.trading_rules import Board, Side, board_of, round_price
from app.trading.domain.models import BookView


class QuoteLike(Protocol):
    """`effective_band` 需要的行情切片；`QuoteView` 结构兼容。"""

    @property
    def price(self) -> Decimal | None: ...

    @property
    def prev_close(self) -> Decimal | None: ...

    @property
    def limit_up(self) -> Decimal | None: ...

    @property
    def limit_down(self) -> Decimal | None: ...

    @property
    def as_of(self) -> datetime | None: ...

    @property
    def trade_date(self) -> date | None: ...


@dataclass(frozen=True, slots=True)
class PriceBand:
    """某一时刻、某一方向的有效价格区间（涨跌停 ∩ 笼子）。

    `effective_lo` / `effective_hi` 为 `None` 表示该侧没有已知约束；
    缺数据看 `gaps`，不要把 `None` 当成 0。
    """

    limit_up: Decimal | None
    limit_down: Decimal | None
    cage_lo: Decimal | None
    cage_hi: Decimal | None
    effective_lo: Decimal | None
    effective_hi: Decimal | None
    basis: str
    as_of: datetime | None
    gaps: tuple[str, ...]


def _cage_base(
    side: Side, quote: QuoteLike, book: BookView
) -> tuple[Decimal | None, str | None]:
    """笼子基准价与来源标签，逐字复刻 `matching.price_cage` 的 `or` 链。"""
    if side is Side.BUY:
        base, source = book.ask1, "ask1"
        if not base:
            base, source = book.bid1, "bid1"
    else:
        base, source = book.bid1, "bid1"
        if not base:
            base, source = book.ask1, "ask1"
    if not base:
        base, source = quote.price, "last"
    if not base:
        base, source = quote.prev_close, "prev_close"
    if not base or base <= 0:
        return None, None
    return base, source


def effective_band(
    code: str,
    side: Side,
    quote: QuoteLike,
    book: BookView,
    *,
    skip_cage: bool = False,
) -> PriceBand:
    """涨跌停与价格笼子的交集有效区间；缺字段留 `None` 并记 `gaps`。

    `skip_cage=True` 用于开盘集合竞价：竞价时段不适用 2% 价格笼子（D8=A），
    只校验涨跌停；此时也不要求盘口基准，盘口缺失不再产生 `quote.no_cage_basis`。
    """
    gaps: list[str] = []

    prev_close = quote.prev_close
    if prev_close is None or prev_close <= 0:
        gaps.append("quote.no_prev_close")

    limit_up = quote.limit_up
    limit_down = quote.limit_down
    # 涨跌停只给一侧时无法构成区间：两侧都视为缺失（与 matching.check_price 一致）。
    if (limit_up is None) != (limit_down is None):
        gaps.append("quote.no_limit")
        limit_up = None
        limit_down = None

    cage_lo: Decimal | None = None
    cage_hi: Decimal | None = None
    basis = "limit" if limit_up is not None or limit_down is not None else "none"

    if not skip_cage and board_of(code) in (Board.GEM, Board.STAR):
        base, source = _cage_base(side, quote, book)
        if base is None:
            gaps.append("quote.no_cage_basis")
        elif side is Side.BUY:
            cage_hi = round_price(base * Decimal("1.02"))
            basis = f"{source}={base}×1.02"
        else:
            cage_lo = round_price(base * Decimal("0.98"))
            basis = f"{source}={base}×0.98"

    lower_bounds = [v for v in (limit_down, cage_lo) if v is not None]
    upper_bounds = [v for v in (limit_up, cage_hi) if v is not None]

    return PriceBand(
        limit_up=limit_up,
        limit_down=limit_down,
        cage_lo=cage_lo,
        cage_hi=cage_hi,
        effective_lo=max(lower_bounds) if lower_bounds else None,
        effective_hi=min(upper_bounds) if upper_bounds else None,
        basis=basis,
        as_of=quote.as_of,
        gaps=tuple(dict.fromkeys(gaps)),
    )


def in_limit_band(
    price: Decimal, *, limit_up: Decimal | None, limit_down: Decimal | None
) -> bool:
    """成交价是否落在涨跌停区间内（缺一侧时该侧不做约束，但仍记缺失）。

    撮合兜底用：盘口档位价永远在板内，出板只可能是上游行情错或涨跌停算错，
    宁可漏撮也不能按板外价成交（2026-12-04 600459 事故）。
    """
    if limit_up is not None and price > limit_up:
        return False
    return not (limit_down is not None and price < limit_down)


def check_price(
    code: str,
    side: Side,
    price: Decimal,
    quote: QuoteLike,
    book: BookView,
    *,
    skip_cage: bool = False,
) -> list[str]:
    """只在这里判断越界，返回违规 gap 列表（空 = 合法）。

    涨跌停与笼子同时越界时按历史口径返回两条 `risk.price_out_of_cage`，
    调用方按集合语义处理即可。`skip_cage=True` 见 `effective_band`（竞价时段）。
    """
    band = effective_band(code, side, quote, book, skip_cage=skip_cage)
    gaps: list[str] = []
    if (
        band.limit_up is not None
        and band.limit_down is not None
        and (price < band.limit_down or price > band.limit_up)
    ):
        gaps.append("risk.price_out_of_cage")
    if band.cage_hi is not None and price > band.cage_hi:
        gaps.append("risk.price_out_of_cage")
    if band.cage_lo is not None and price < band.cage_lo:
        gaps.append("risk.price_out_of_cage")
    return gaps
