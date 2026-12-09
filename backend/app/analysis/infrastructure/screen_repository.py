"""选股引擎的 marketdata 读适配器（analysis 域 infrastructure）。

唯一读库层：字段目录里每个 `source.table` 在这里变成一次批量查询，应用层只拿
归一化后的 dict 求值。跨域只读用 `table()` + 最小列投影（不 import 对端 ORM），
类型逐列对齐 `app/shared/infra/columns.py`。

口径：
- universe = `securities.status='active'` 的全部股票。**停牌票也在 universe 内**
  （否则 `is_suspended` 这个 P0 字段永远查不到 true）；它们当日没有 bar，
  价格类字段为 null，DSL 的三值逻辑会自然把它们判成「不命中」并记进 `missing`。
- 价格/涨幅/金额一律转 float；时刻转 `Asia/Shanghai` 的 time；ST 取
  `dim_stock_status_history` 覆盖 trade_date 的区间，缺历史时退回 `securities.is_st`。
- 行业取「成员数最多的那个行业板块」（并列按 board_code 升序）；概念保留全部，
  `in_dynamic_sector` 按 `DYNAMIC_SECTOR_KEYWORDS` 判断。
"""
from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import date
from typing import Any

from sqlalchemy import Date, Integer, column, func, select, table
from sqlalchemy.ext.asyncio import AsyncSession

from app.analysis.application.screen_query import ScreenUniverse
from app.analysis.domain.indicators import MATERIALIZED_SPECS, compute_cross_ranks
from app.analysis.domain.screen_fields import DYNAMIC_SECTOR_KEYWORDS
from app.analysis.infrastructure.indicator_table import FACT_INDICATOR as _FACT_INDICATOR
from app.shared.infra.columns import AMOUNT, ID, PRICE, RATIO, TEXT, TZ
from app.shared.kernel.time import to_cn
from app.shared.kernel.trading_rules import board_of, limit_pct

# 至少要 6 根 bar 才能算 change_pct_5d（t 与 t-5）。
_MIN_LOOKBACK = 6
# 涨跌幅比较容差：Numeric(7,4) 落库四舍五入后与理论涨跌停比例可能差一点。
_LIMIT_TOL = 0.0005

_KLINE = table(
    "kline_daily",
    column("code", TEXT),
    column("trade_date", Date),
    column("open", PRICE),
    column("high", PRICE),
    column("low", PRICE),
    column("close", PRICE),
    column("volume", ID),
    column("amount", AMOUNT),
    column("change_pct", RATIO),
)
_SECURITIES = table(
    "securities",
    column("code", TEXT),
    column("name", TEXT),
    column("status", TEXT),
    column("is_st", Integer),
    column("listed_date", Date),
    column("float_shares", ID),
)
_STATUS_HISTORY = table(
    "dim_stock_status_history",
    column("code", TEXT),
    column("start_date", Date),
    column("end_date", Date),
    column("is_st", Integer),
)
_VALUATION = table(
    "fact_valuation",
    column("code", TEXT),
    column("trade_date", Date),
    column("pe_ttm", RATIO),
    column("pb", RATIO),
    column("volume_ratio", RATIO),
    column("total_cap", AMOUNT),
    column("float_cap", AMOUNT),
)
_FLOW = table(
    "stock_flow",
    column("code", TEXT),
    column("trade_date", Date),
    column("main_net", AMOUNT),
    column("super_net", AMOUNT),
    column("big_net", AMOUNT),
    column("small_net", AMOUNT),
    column("main_pct", RATIO),
    column("super_pct", RATIO),
    column("big_pct", RATIO),
    column("small_pct", RATIO),
)
_ZT_POOL = table(
    "zt_pool",
    column("code", TEXT),
    column("trade_date", Date),
    column("limit_days", Integer),
    column("zt_stat", TEXT),
    column("first_limit_time", TZ),
    column("last_limit_time", TZ),
    column("seal_amount", AMOUNT),
    column("seal_ratio", RATIO),
)
_ZB_POOL = table(
    "zb_pool",
    column("code", TEXT),
    column("trade_date", Date),
    column("open_times", Integer),
)
_DT_POOL = table(
    "dt_pool",
    column("code", TEXT),
    column("trade_date", Date),
)
_SECTOR_MEMBER = table(
    "sector_member",
    column("board_code", TEXT),
    column("code", TEXT),
)
_SECTOR_META = table(
    "sector_meta",
    column("board_code", TEXT),
    column("kind", TEXT),
    column("board_name", TEXT),
)
#: 可选数据源的表名探测：迁移没升到位的库缺表时按「数据源未接入」降级，
#: 不把 `relation ... does not exist` 抛成 500（字段目录里对应字段直接不可用）。
_PG_CLASS = table("pg_class", column("relname", TEXT))

_OPTIONAL_TABLES: tuple[str, ...] = (
    "fact_valuation",
    "stock_flow",
    "zt_pool",
    "zb_pool",
    "dt_pool",
    "dim_stock_status_history",
    "sector_member",
    "sector_meta",
    "fact_indicator_daily",
)


def _as_float(value: Any) -> float | None:
    return None if value is None else float(value)


def _as_int(value: Any) -> int | None:
    return None if value is None else int(value)


def _ratio(numerator: float | None, denominator: float | None) -> float | None:
    if numerator is None or denominator is None or denominator == 0:
        return None
    return numerator / denominator


def _clock(value: Any) -> Any:
    if value is None:
        return None
    return to_cn(value).time()


class SqlScreenMarket:
    """从真库装配一次选股所需的横截面。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def resolve_trade_date(self, requested: date | None) -> date | None:
        query = select(func.max(_KLINE.c.trade_date))
        if requested is not None:
            query = query.where(_KLINE.c.trade_date <= requested)
        return await self._session.scalar(query)

    async def _existing_tables(self) -> set[str]:
        found = await self._session.execute(
            select(_PG_CLASS.c.relname).where(_PG_CLASS.c.relname.in_(_OPTIONAL_TABLES))
        )
        return set(found.scalars().all())

    async def load(self, trade_date: date, *, is_exact_date: bool) -> ScreenUniverse | None:
        dates = list(
            (
                await self._session.execute(
                    select(_KLINE.c.trade_date)
                    .distinct()
                    .where(_KLINE.c.trade_date <= trade_date)
                    .order_by(_KLINE.c.trade_date.desc())
                    .limit(_MIN_LOOKBACK)
                )
            )
            .scalars()
            .all()
        )
        if not dates or dates[0] != trade_date:
            return None
        window_start = dates[-1]

        securities = (
            await self._session.execute(
                select(
                    _SECURITIES.c.code,
                    _SECURITIES.c.name,
                    _SECURITIES.c.is_st,
                    _SECURITIES.c.listed_date,
                    _SECURITIES.c.float_shares,
                ).where(_SECURITIES.c.status == "active")
            )
        ).all()
        if not securities:
            return ScreenUniverse(
                trade_date=trade_date,
                is_exact_date=is_exact_date,
                rows=[],
                availability={"securities": False, "kline_daily": False},
                data_version=_version(trade_date, []),
            )

        codes = [row.code for row in securities]
        bars = (
            await self._session.execute(
                select(
                    _KLINE.c.code,
                    _KLINE.c.trade_date,
                    _KLINE.c.open,
                    _KLINE.c.high,
                    _KLINE.c.low,
                    _KLINE.c.close,
                    _KLINE.c.volume,
                    _KLINE.c.amount,
                    _KLINE.c.change_pct,
                )
                .where(
                    _KLINE.c.code.in_(codes),
                    _KLINE.c.trade_date >= window_start,
                    _KLINE.c.trade_date <= trade_date,
                )
                .order_by(_KLINE.c.code, _KLINE.c.trade_date)
            )
        ).all()
        bars_by_code: dict[str, list[Any]] = {}
        for bar in bars:
            bars_by_code.setdefault(bar.code, []).append(bar)

        existing = await self._existing_tables()
        indicators: dict[str, Any] = {}
        if "fact_indicator_daily" in existing:
            indicators = {
                row.code: row
                for row in (
                    await self._session.execute(
                        select(_FACT_INDICATOR).where(
                            _FACT_INDICATOR.c.trade_date == trade_date
                        )
                    )
                ).all()
            }
        valuation: dict[str, Any] = {}
        if "fact_valuation" in existing:
            valuation = {
                row.code: row
                for row in (
                    await self._session.execute(
                        select(
                            _VALUATION.c.code,
                            _VALUATION.c.pe_ttm,
                            _VALUATION.c.pb,
                            _VALUATION.c.volume_ratio,
                            _VALUATION.c.total_cap,
                            _VALUATION.c.float_cap,
                        ).where(_VALUATION.c.trade_date == trade_date)
                    )
                ).all()
            }
        flows: dict[str, Any] = {}
        if "stock_flow" in existing:
            flows = {
                row.code: row
                for row in (
                    await self._session.execute(
                        select(
                            _FLOW.c.code,
                            _FLOW.c.main_net,
                            _FLOW.c.super_net,
                            _FLOW.c.big_net,
                            _FLOW.c.small_net,
                            _FLOW.c.main_pct,
                            _FLOW.c.super_pct,
                            _FLOW.c.big_pct,
                            _FLOW.c.small_pct,
                        ).where(_FLOW.c.trade_date == trade_date)
                    )
                ).all()
            }
        zt_pool: dict[str, Any] = {}
        if "zt_pool" in existing:
            zt_pool = {
                row.code: row
                for row in (
                    await self._session.execute(
                        select(
                            _ZT_POOL.c.code,
                            _ZT_POOL.c.limit_days,
                            _ZT_POOL.c.zt_stat,
                            _ZT_POOL.c.first_limit_time,
                            _ZT_POOL.c.last_limit_time,
                            _ZT_POOL.c.seal_amount,
                            _ZT_POOL.c.seal_ratio,
                        ).where(_ZT_POOL.c.trade_date == trade_date)
                    )
                ).all()
            }
        zb_pool: dict[str, int | None] = {}
        if "zb_pool" in existing:
            zb_pool = {
                row.code: _as_int(row.open_times)
                for row in (
                    await self._session.execute(
                        select(_ZB_POOL.c.code, _ZB_POOL.c.open_times).where(
                            _ZB_POOL.c.trade_date == trade_date
                        )
                    )
                ).all()
            }
        dt_codes: set[str] = set()
        if "dt_pool" in existing:
            dt_codes = set(
                (
                    await self._session.execute(
                        select(_DT_POOL.c.code).where(_DT_POOL.c.trade_date == trade_date)
                    )
                )
                .scalars()
                .all()
            )
        status_history: dict[str, bool] = {}
        if "dim_stock_status_history" in existing:
            for row in (
                await self._session.execute(
                    select(
                        _STATUS_HISTORY.c.code,
                        _STATUS_HISTORY.c.start_date,
                        _STATUS_HISTORY.c.is_st,
                    )
                    .where(
                        _STATUS_HISTORY.c.start_date <= trade_date,
                        (_STATUS_HISTORY.c.end_date.is_(None))
                        | (_STATUS_HISTORY.c.end_date >= trade_date),
                    )
                    .order_by(_STATUS_HISTORY.c.code, _STATUS_HISTORY.c.start_date)
                )
            ).all():
                status_history[row.code] = bool(row.is_st)

        industry_rows: Sequence[Any] = []
        industry_names: dict[str, str] = {}
        concepts: dict[str, list[str]] = {}
        if {"sector_member", "sector_meta"} <= existing:
            industry_rows = (
                await self._session.execute(
                    select(
                        _SECTOR_MEMBER.c.code,
                        _SECTOR_META.c.board_code,
                        _SECTOR_META.c.board_name,
                    )
                    .select_from(
                        _SECTOR_MEMBER.join(
                            _SECTOR_META,
                            _SECTOR_META.c.board_code == _SECTOR_MEMBER.c.board_code,
                        )
                    )
                    .where(_SECTOR_META.c.kind == "industry")
                )
            ).all()
            industry_names = _primary_industry(industry_rows)
            for concept_row in (
                await self._session.execute(
                    select(_SECTOR_MEMBER.c.code, _SECTOR_META.c.board_name)
                    .select_from(
                        _SECTOR_MEMBER.join(
                            _SECTOR_META,
                            _SECTOR_META.c.board_code == _SECTOR_MEMBER.c.board_code,
                        )
                    )
                    .where(_SECTOR_META.c.kind == "concept")
                )
            ).all():
                concepts.setdefault(concept_row.code, []).append(concept_row.board_name)

        market_has_bar = bool(bars)
        # 「有表但当日没有这只票的记录」是 0（确实没涨停/没炸板），
        # 「整张表不存在」才是 null（数据源未接入）——两者不能混。
        zt_ready = "zt_pool" in existing
        zb_ready = "zb_pool" in existing
        rows = [
            self._build_row(
                security,
                trade_date=trade_date,
                bars=bars_by_code.get(security.code, []),
                valuation=valuation.get(security.code),
                flow=flows.get(security.code),
                zt=zt_pool.get(security.code),
                zt_ready=zt_ready,
                zb_open_times=zb_pool.get(security.code),
                zb_ready=zb_ready,
                is_limit_down_pool=security.code in dt_codes,
                st_from_history=status_history.get(security.code),
                industry=industry_names.get(security.code),
                concepts=tuple(concepts.get(security.code, ())),
                indicator=indicators.get(security.code),
            )
            for security in securities
        ]
        # 截面排名（rank_*/pct_rank_*）依赖当日全市场，查询时算，不落库。
        compute_cross_ranks(rows)
        availability = {
            "securities": True,
            "kline_daily": market_has_bar,
            "fact_valuation": bool(valuation),
            "stock_flow": bool(flows),
            # 池子类数据源按「表在不在」判可用：当天没有涨停/跌停是正常的空集合，
            # 不能因为 0 行就把字段判成「数据源未接入」。
            "zt_pool": zt_ready,
            "zb_pool": zb_ready,
            "dt_pool": "dt_pool" in existing,
            "sector_member": {"sector_member", "sector_meta"} <= existing,
            # 表在 = 字段目录可用；当日有没有物化行由 indicators_ready 单独表达。
            "fact_indicator_daily": "fact_indicator_daily" in existing,
        }
        return ScreenUniverse(
            trade_date=trade_date,
            is_exact_date=is_exact_date,
            rows=rows,
            availability=availability,
            data_version=_version(trade_date, rows),
            indicators_ready=bool(indicators),
        )

    def _build_row(
        self,
        security: Any,
        *,
        trade_date: date,
        bars: list[Any],
        valuation: Any,
        flow: Any,
        zt: Any,
        zt_ready: bool,
        zb_open_times: int | None,
        zb_ready: bool,
        is_limit_down_pool: bool,
        st_from_history: bool | None,
        industry: str | None,
        concepts: tuple[str, ...],
        indicator: Any = None,
    ) -> dict[str, Any]:
        close = _as_float(bars[-1].close) if bars else None
        bars_by_date = {bar.trade_date: bar for bar in bars}
        today = bars_by_date.get(trade_date)
        index = next(
            (i for i, bar in enumerate(bars) if bar.trade_date == trade_date),
            None,
        )
        prev_close = None
        if index is not None and index > 0:
            prev_close = _as_float(bars[index - 1].close)
        elif index is None and bars:
            prev_close = _as_float(bars[-1].close)

        def change_over(span: int) -> float | None:
            if index is None or index - span < 0:
                return None
            base = _as_float(bars[index - span].close)
            if base is None or close is None or base == 0:
                return None
            return close / base - 1

        open_ = _as_float(today.open) if today else None
        high = _as_float(today.high) if today else None
        low = _as_float(today.low) if today else None
        volume = _as_int(today.volume) if today else None
        amount = _as_float(today.amount) if today else None
        change_pct = _as_float(today.change_pct) if today else None
        float_shares = _as_int(security.float_shares)
        is_st = st_from_history if st_from_history is not None else bool(security.is_st)
        board = str(board_of(security.code))
        limit = float(limit_pct(security.code, "ST" if is_st else security.name))
        limit_up = False
        limit_down = False
        if change_pct is not None:
            limit_up = change_pct >= limit - _LIMIT_TOL
            limit_down = change_pct <= -limit + _LIMIT_TOL
        limit_up = limit_up or zt is not None
        limit_down = limit_down or is_limit_down_pool

        row = {
            "code": security.code,
            "name": security.name,
            "board": board,
            "industry": industry,
            "concept": concepts,
            "concept_count": len(concepts) if concepts else 0,
            "in_dynamic_sector": any(
                keyword in name
                for name in concepts
                for keyword in DYNAMIC_SECTOR_KEYWORDS
            ),
            "close": close,
            "open": open_,
            "high": high,
            "low": low,
            "prev_close": prev_close,
            "change_pct_1d": change_pct,
            "change_pct_3d": change_over(3),
            "change_pct_5d": change_over(5),
            "volume": volume,
            "amount": amount,
            "turnover_rate": _ratio(
                float(volume) if volume is not None else None,
                float(float_shares) if float_shares is not None else None,
            ),
            "amplitude": _ratio(
                (high - low) if high is not None and low is not None else None,
                prev_close,
            ),
            "gap_pct": _ratio(
                (open_ - prev_close) if open_ is not None and prev_close is not None else None,
                prev_close,
            ),
            "volume_ratio": _as_float(valuation.volume_ratio) if valuation else None,
            "main_net": _as_float(flow.main_net) if flow else None,
            "super_net": _as_float(flow.super_net) if flow else None,
            "big_net": _as_float(flow.big_net) if flow else None,
            "small_net": _as_float(flow.small_net) if flow else None,
            "main_pct": _as_float(flow.main_pct) if flow else None,
            "super_pct": _as_float(flow.super_pct) if flow else None,
            "big_pct": _as_float(flow.big_pct) if flow else None,
            "small_pct": _as_float(flow.small_pct) if flow else None,
            "pe_ttm": _as_float(valuation.pe_ttm) if valuation else None,
            "pb": _as_float(valuation.pb) if valuation else None,
            "total_cap": _as_float(valuation.total_cap) if valuation else None,
            "float_cap": _as_float(valuation.float_cap) if valuation else None,
            "float_share": float_shares,
            "is_st": is_st,
            "list_days": (trade_date - security.listed_date).days
            if security.listed_date
            else None,
            "is_suspended": today is None,
            "is_limit_up": limit_up,
            "is_limit_down": limit_down,
            "zt_stat": zt.zt_stat if zt is not None else None,
            "board_count": _as_int(zt.limit_days) if zt is not None else (0 if zt_ready else None),
            "break_count": zb_open_times if zb_open_times is not None else (0 if zb_ready else None),
            "first_seal_time": _clock(zt.first_limit_time) if zt is not None else None,
            "last_seal_time": _clock(zt.last_limit_time) if zt is not None else None,
            "seal_amount": _as_float(zt.seal_amount) if zt is not None else None,
            "seal_ratio": _as_float(zt.seal_ratio) if zt is not None else None,
        }
        # P1 指标：物化行缺席（停牌/未物化）一律 null，绝不补 0。
        for spec in MATERIALIZED_SPECS:
            raw = getattr(indicator, spec.id) if indicator is not None else None
            row[spec.id] = _as_int(raw) if spec.dtype == "int" else _as_float(raw)
        return row


def _primary_industry(rows: Sequence[Any]) -> dict[str, str]:
    """一只股票一个主行业：取成员数最多的行业板块，并列按 board_code 升序。"""
    size: dict[str, int] = {}
    for row in rows:
        size[row.board_code] = size.get(row.board_code, 0) + 1
    best: dict[str, tuple[int, str, str]] = {}
    for row in rows:
        key = (-size[row.board_code], row.board_code)
        current = best.get(row.code)
        if current is None or key < current[:2]:
            best[row.code] = (-size[row.board_code], row.board_code, row.board_name)
    return {code: value[2] for code, value in best.items()}


def _version(trade_date: date, rows: list[dict[str, Any]]) -> str:
    """数据版本：同一天同一批数据给同一个短哈希，便于前端缓存与问题复现。"""
    material = "|".join(
        [
            trade_date.isoformat(),
            str(len(rows)),
            ",".join(sorted(str(row.get("code")) for row in rows[:3])),
        ]
    )
    return hashlib.sha1(material.encode("utf-8")).hexdigest()[:16]
