"""连板数自证：只用日线收盘价 + 涨跌停规则，自己数连板。

背景：`zt_pool.limit_days`（= 上游东财 `lbc`，对外 `board_count`）一直全信上游。
`kline_daily` 已全市场全量，可以按收盘价自己数一遍做交叉校验。本模块只做确定性计算，
不读写任何外部状态，domain / 脚本 / 工具都能直接用。

口径（2026-11-24 真库对拍验证，见 `docs/data-model.md` 的「连板数口径」一节）：

1. **涨停判定**：`close == limit_prices(prev_close, code, name)[0]`，涨跌停价统一走
   `shared.kernel.trading_rules.limit_prices`（沪深创科四舍五入到分；北交所涨停
   向下、跌停向上取整）。涨跌幅限制同样复用 `trading_rules.limit_pct`
   （主板 10% / ST 5% / 创业板·科创板 20% / 北交所 30%）。
2. **除权除息兜底**：除息日交易所按「除权参考价」算涨跌幅，用原始昨收算出来的涨停价
   必然对不上（603040 `XD新坐标` 11-23、002827 11-24 实测）。此时若该日线自带
   `change_pct`（上游按交易所参考价算），且「原始涨幅」与 `change_pct` 明显不符、
   `change_pct` 又已触及涨跌幅限制，则判为涨停，`matched_by="change_pct"`。
3. **停牌不打断连板**：连板按**该股自己的相邻日线**回溯，不要求市场日历相邻。
   真库 002122（11-20 停牌）与 002872（11-23 停牌）都是跳过停牌日继续连板，
   上游同样按 2 板 / 1 板计数。跳过的市场交易日数记进 `BoardDay.skipped_sessions`
   （需要调用方传入全市场交易日序列才非 0）。
4. **取整口径随板块走**：沪深创科是「四舍五入到分」，北交所实测是「涨停向下、
   跌停向上取整到分」。2026-09..11 全市场日线验证：北交所落在涨停价的 12 个
   交易日全部等于向下取整值、0 个等于四舍五入值（920096 27.52×1.3=35.776→35.77，
   920489 9.65×1.3=12.545→12.54）；沪深创科则相反（836 个四舍五入值 vs 0 个向下
   取整值）。2026-11-24 又用交易所行情字段（腾讯 f47/f48）对 60 只北交所样本复核，
   同向零反例。口径已下沉到 `trading_rules.limit_prices`，本模块不再自带实现，
   下单链路与连板自证共用同一套算法。
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from app.shared.kernel.trading_rules import ListingPosition, limit_pct, limit_prices

__all__ = [
    "CHANGE_PCT_TOL",
    "CORPORATE_ACTION_EPS",
    "BoardCountResult",
    "BoardDay",
    "DailyBar",
    "count_consecutive_limit_up",
    "guess_mismatch_cause",
]

# 原始涨幅与上游 change_pct 的正常误差：两者都由「分」为单位的收盘价算出，
# 上游只多一次 4 位小数舍入（<= 0.005%），0.05 个百分点足以区分「除权」与「噪声」。
CORPORATE_ACTION_EPS = Decimal("0.0005")
# change_pct 与涨跌幅限制的容差：低价股涨停价取整会让实际涨幅略超限制。
# 例：昨收 2.69 → 涨停价 2.96，涨幅 10.04%，比 10% 高 0.04 个百分点。
CHANGE_PCT_TOL = Decimal("0.006")

_MATCHED_BY_PRICE = "price"
_MATCHED_BY_CHANGE_PCT = "change_pct"


@dataclass(frozen=True, slots=True)
class DailyBar:
    """连板计算所需的日线最小字段（不复权原始价）。"""

    trade_date: date
    close: Decimal
    change_pct: Decimal | None = None


@dataclass(frozen=True, slots=True)
class BoardDay:
    """连板段里的一天。"""

    trade_date: date
    prev_trade_date: date
    prev_close: Decimal
    close: Decimal
    limit_pct: Decimal
    limit_price: Decimal
    matched_by: str          # "price"（原始价命中）/ "change_pct"（除权日兜底）
    change_pct: Decimal | None
    skipped_sessions: int    # 与前一根本股日线之间跳过的市场交易日数（停牌）


@dataclass(frozen=True, slots=True)
class BoardCountResult:
    """截至 `as_of` 的连板数。

    `break_reason` 说明连板段在哪里停住：
    - `"not_limit_up"`：遇到第一个非涨停日（段是完整的）；
    - `"no_prev_bar"`：数到最早一根日线还没断，历史不足（`count` 可能偏小）；
    - `"no_bar_on_as_of"`：`as_of` 当天没有日线（停牌 / 非交易日 / 未入库），`count=0`。
"""

    code: str
    as_of: date
    count: int
    days: tuple[BoardDay, ...]
    break_reason: str | None
    break_detail: str | None
    suspected_corporate_action: bool


def _normalize_bars(bars: Iterable[DailyBar], as_of: date) -> list[DailyBar]:
    """按交易日排序、去重（同日取后者）、截断到 `as_of`。"""
    by_date: dict[date, DailyBar] = {}
    for bar in bars:
        if bar.trade_date <= as_of:
            by_date[bar.trade_date] = bar
    return [by_date[d] for d in sorted(by_date)]


def _route(
    bar: DailyBar,
    prev: DailyBar,
    code: str,
    name: str | None,
    position: ListingPosition,
) -> tuple[bool, str, Decimal | None, Decimal, bool]:
    """判断 `bar` 是否涨停。

    返回 (是否涨停, 判定依据, 涨停价, 涨跌幅限制, 当日是否无涨跌幅)。
    无涨跌幅日（上市初期）不算涨停，`limit_price` 为 `None`。
    """
    pct = limit_pct(code, name)
    limit_price = limit_prices(
        prev.close,
        code,
        name,
        listing_trade_index=position.trade_index,
        listed_date=position.listed_date,
    ).up
    if limit_price is None:
        return False, "", None, pct, True
    if bar.close == limit_price:
        return True, _MATCHED_BY_PRICE, limit_price, pct, False
    if bar.change_pct is not None:
        raw_ratio = bar.close / prev.close - Decimal(1)
        corporate_action = abs(raw_ratio - bar.change_pct) > CORPORATE_ACTION_EPS
        at_limit = abs(bar.change_pct - pct) <= CHANGE_PCT_TOL
        if corporate_action and at_limit:
            return True, _MATCHED_BY_CHANGE_PCT, limit_price, pct, False
    return False, "", limit_price, pct, False


def _count_skipped(prev_date: date, cur_date: date, market_dates: Sequence[date] | None) -> int:
    if not market_dates:
        return 0
    return sum(1 for d in market_dates if prev_date < d < cur_date)


def count_consecutive_limit_up(
    code: str,
    bars: Iterable[DailyBar],
    *,
    as_of: date,
    name: str | None = None,
    market_dates: Sequence[date] | None = None,
    listing: Mapping[date, ListingPosition] | None = None,
) -> BoardCountResult:
    """数截至 `as_of` 的连板数（`as_of` 当天必须是涨停日，否则为 0）。

    - `bars` 可以乱序、可含重复日、可含 `as_of` 之后的日期，内部会排序去重截断；
    - `name` 用于 ST 判定，传**目标日**的名称（历史 ST 变更无法回溯，见文档口径）；
    - `market_dates` 可选，全市场交易日序列，仅用于标注停牌跳过的交易日数，
      不参与连板判定；
    - `listing` 可选，交易日 → 上市位置（上市第 N 个交易日 + 上市日）。上市初期
      无涨跌幅的日子不算涨停；不传 = 全部按有涨跌幅处理（拿不到上市日时的安全默认）。
    """
    ordered = _normalize_bars(bars, as_of)
    if not ordered or ordered[-1].trade_date != as_of:
        return BoardCountResult(
            code=code,
            as_of=as_of,
            count=0,
            days=(),
            break_reason="no_bar_on_as_of",
            break_detail=f"{as_of} 无日线（停牌或未入库）",
            suspected_corporate_action=False,
        )

    days: list[BoardDay] = []
    suspected_corporate_action = False
    for idx in range(len(ordered) - 1, 0, -1):
        cur, prev = ordered[idx], ordered[idx - 1]
        position = (listing or {}).get(cur.trade_date, ListingPosition())
        matched, matched_by, limit_price, pct, no_limit = _route(
            cur, prev, code, name, position
        )
        if not matched:
            raw_ratio = cur.close / prev.close - Decimal(1) if prev.close else Decimal(0)
            corp = (
                cur.change_pct is not None
                and abs(raw_ratio - cur.change_pct) > CORPORATE_ACTION_EPS
            )
            if no_limit:
                detail = (
                    f"{cur.trade_date} 上市第 {position.trade_index} 个交易日，"
                    f"无涨跌幅（上市初期），不计涨停"
                )
            elif corp:
                suspected_corporate_action = True
                detail = (
                    f"{cur.trade_date} 未涨停：原始涨幅 {raw_ratio:.4%} 与 change_pct "
                    f"{cur.change_pct:.4%} 不符（疑似除权除息），change_pct 未触及 "
                    f"{pct:.2%} 限制"
                )
            else:
                detail = (
                    f"{cur.trade_date} 未涨停：收盘 {cur.close} ≠ 涨停价 {limit_price}"
                    f"（昨收 {prev.close} × (1+{pct:.0%})）"
                )
            return BoardCountResult(
                code=code,
                as_of=as_of,
                count=len(days),
                days=tuple(reversed(days)),
                break_reason="not_limit_up",
                break_detail=detail,
                suspected_corporate_action=suspected_corporate_action,
            )
        days.append(
            BoardDay(
                trade_date=cur.trade_date,
                prev_trade_date=prev.trade_date,
                prev_close=prev.close,
                close=cur.close,
                limit_pct=pct,
                limit_price=limit_price,
                matched_by=matched_by,
                change_pct=cur.change_pct,
                skipped_sessions=_count_skipped(prev.trade_date, cur.trade_date, market_dates),
            )
        )

    return BoardCountResult(
        code=code,
        as_of=as_of,
        count=len(days),
        days=tuple(reversed(days)),
        break_reason="no_prev_bar",
        break_detail="数到最早一根日线仍未断板，历史不足，连板数可能偏小",
        suspected_corporate_action=suspected_corporate_action,
    )


def guess_mismatch_cause(upstream: int, result: BoardCountResult) -> str:
    """比对不一致时给出成因猜测（供对拍报告分类统计）。

    只覆盖能从日线证据推出来的几类；推不出来就老实说「未归类」，不硬猜。
    """
    if result.count > upstream:
        return "上游偏低"
    if result.break_reason == "no_bar_on_as_of":
        return "当日无日线（停牌/未入库）"
    if result.break_reason == "no_prev_bar":
        return "历史不足"
    if result.suspected_corporate_action:
        return "除权除息"
    if result.break_reason == "not_limit_up":
        if result.break_detail and "涨跌幅限制" in result.break_detail:
            return "ST/名称变更或板块判定差异"
        return "涨停口径差异"
    return "未归类"
