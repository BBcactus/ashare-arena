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
- 板块聚合（`sector_*`）：默认取命中概念板块里当日涨幅最高的那个（找发酵）；
  `sector_kind` / `sector_name` 可锁定具体板块。历史日期用
  `sector_member_snapshot` 里 <= trade_date 的最新一批成分算，避免用今天的成分
  回溯（未来函数）；完全没有快照的早期日期才回落当前名单并打 fallback 标记。
"""
from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime
from typing import Any

from sqlalchemy import Boolean, Date, Integer, column, func, select, table, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.analysis.application.screen_query import ScreenUniverse, SectorScope
from app.analysis.domain.indicators import (
    INDICATOR_BY_NAME,
    MATERIALIZED_SPECS,
    Bar,
    compute_cross_ranks,
    compute_indicators,
    rank_values,
)
from app.analysis.domain.screen_dsl import override_key
from app.analysis.domain.screen_fields import (
    DYNAMIC_SECTOR_KEYWORDS,
    FIELD_BY_NAME,
    LHB_FIELD_SPECS,
    LHB_WINDOWS,
)
from app.analysis.infrastructure.indicator_table import FACT_INDICATOR as _FACT_INDICATOR
from app.analysis.infrastructure.repository import lhb_partial_open_exists
from app.marketdata.application.sector_flow_local import (
    WATER_HISTORY_DAYS,
    aggregate_sector_flow,
    live_capture_usable,
    share_ratio,
)

# 选主判据取 domain 纯函数（第 3 轮评审 P2：infra 读侧 import 另一域的
# application 转口是反向依赖，转口只留给 application 调用方）。
from app.marketdata.domain.lhb_primary import select_primary_trade_id
from app.marketdata.domain.models import FlowTick
from app.shared.infra.columns import AMOUNT, ID, PRICE, RATIO, TEXT, TZ
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.lhb import INVESTOR_CATEGORY_SEAT_CODES
from app.shared.kernel.time import to_cn
from app.shared.kernel.trading_rules import board_of, limit_pct, normalize_code

# 至少要 6 根 bar 才能算 change_pct_5d（t 与 t-5）。
_MIN_LOOKBACK = 6
# live 模式要现算最长的 P1 窗口（60 日）：需要截至 T-1 的 60 根历史 Bar。
LIVE_HISTORY_BARS = 60
# 涨跌幅比较容差：Numeric(7,4) 落库四舍五入后与理论涨跌停比例可能差一点。
_LIMIT_TOL = 0.0005
# 板块拥挤度 = 当日成交占比 / 前 5 个已收盘交易日成交占比均值；口径常量在
# `sector_flow_local.WATER_HISTORY_DAYS`（收盘/盘中/选股共用同一个）。
# 板块自身水位 = 当日成交占比 / 前 30 个已收盘交易日成交占比均值（S 板块水位片）。
_SHARE_BASELINE_DAYS = 30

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
logger = logging.getLogger(__name__)

_LHB_RECORD = table(
    "lhb_record",
    column("trade_date", Date),
    column("trade_id", TEXT),
    column("code", TEXT),
    column("is_primary", Boolean),
    column("net_buy", AMOUNT),
)
_LHB_SEAT = table(
    "lhb_seat",
    column("trade_date", Date),
    column("trade_id", TEXT),
    column("seat_name", TEXT),
    column("seat_code", TEXT),
    column("seat_type", TEXT),
    column("buy", AMOUNT),
    column("sell", AMOUNT),
    column("net", AMOUNT),
)
_LHB_SEAT_STATS = table(
    "lhb_seat_stats",
    column("seat_code", TEXT),
    column("as_of_date", Date),
    column("grade", TEXT),
)
#: 活跃席位评级：与 `marketdata/infrastructure/sync_repository.ACTIVE_SEAT_GRADES` 同口径。
_ACTIVE_SEAT_GRADES: tuple[str, ...] = ("S", "A", "B")
_LHB_MAX_WINDOW = max(LHB_WINDOWS)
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
_SECTOR_DAILY = table(
    "sector_daily",
    column("board_code", TEXT),
    column("trade_date", Date),
    column("share", RATIO),
    column("crowd", RATIO),
    column("main_net", AMOUNT),
)
_SECTOR_FLOW = table(
    "sector_flow_daily",
    column("board_code", TEXT),
    column("trade_date", Date),
    column("change_pct", RATIO),
    column("main_net", AMOUNT),
)
_SECTOR_SNAPSHOT = table(
    "sector_member_snapshot",
    column("board_code", TEXT),
    column("snapshot_date", Date),
    column("code", TEXT),
)
#: 盘中逐只资金流快照（`sector-flow-live` 每 5 分钟一拍）；`sector_flow_daily`
#: 15:40 才定格，之前查「今天」用它现算板块涨幅/主力净额。
_SECTOR_TICK = table(
    "sector_flow_tick",
    column("captured_at", TZ),
    column("code", TEXT),
    column("trade_date", Date),
    column("change_pct", RATIO),
    column("main_net", AMOUNT),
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
    "sector_daily",
    "sector_flow_daily",
    "sector_flow_tick",
    "sector_member_snapshot",
    "fact_indicator_daily",
    "lhb_record",
    "lhb_seat",
    "lhb_seat_stats",
)


def _as_float(value: Any) -> float | None:
    return None if value is None else float(value)


def _as_int(value: Any) -> int | None:
    return None if value is None else int(value)


def _ratio(numerator: float | None, denominator: float | None) -> float | None:
    if numerator is None or denominator is None or denominator == 0:
        return None
    return numerator / denominator


def _box_days_lookback(caps: Mapping[str, float] | None) -> int:
    """自定义箱体振幅要多回看的交易日数（箱体窗口 + 扫描日）。"""
    if not caps:
        return 0
    windows = [FIELD_BY_NAME[field].window or 0 for field in caps if field in FIELD_BY_NAME]
    return max(windows, default=0) + 1


def _bar_series(bars: Sequence[Any]) -> list[Bar] | None:
    """日线行 → 指标注册表要的 `Bar` 列表；任一根缺价量就整段不可算（返回 None）。"""
    series: list[Bar] = []
    for bar in bars:
        high = _as_float(bar.high)
        low = _as_float(bar.low)
        close = _as_float(bar.close)
        volume = _as_float(bar.volume)
        if high is None or low is None or close is None or volume is None:
            return None
        series.append(Bar(bar.trade_date, high, low, close, volume))
    return series


def _box_days_with_cap(field: str, amp_cap: float, bars: list[Bar]) -> int | None:
    """按自定义振幅上限重算箱体天数（与物化用同一份 `_compute`，口径不分叉）。"""
    spec = INDICATOR_BY_NAME.get(field)
    if spec is None or "amp_cap" not in spec.params or not bars:
        return None
    capped = replace(spec, params={**spec.params, "amp_cap": amp_cap})
    return _as_int(compute_indicators(bars, specs=[capped]).get(field))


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

    async def load(
        self,
        trade_date: date,
        *,
        is_exact_date: bool,
        sector: SectorScope | None = None,
        box_days_caps: Mapping[str, float] | None = None,
        _min_lookback: int = 0,
        _capture_history: bool = False,
    ) -> ScreenUniverse | None:
        lookback = max(_MIN_LOOKBACK + _box_days_lookback(box_days_caps), _min_lookback)
        dates = list(
            (
                await self._session.execute(
                    select(_KLINE.c.trade_date)
                    .distinct()
                    .where(_KLINE.c.trade_date <= trade_date)
                    .order_by(_KLINE.c.trade_date.desc())
                    .limit(max(lookback, _LHB_MAX_WINDOW))
                )
            )
            .scalars()
            .all()
        )
        if not dates or dates[0] != trade_date:
            return None
        lhb_dates = dates[:_LHB_MAX_WINDOW]
        window_start = dates[min(lookback, len(dates)) - 1]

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
        lhb, lhb_availability = await _load_lhb(self._session, lhb_dates, existing)
        lhb_gap_windows = lhb.gap_windows if lhb is not None else frozenset()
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
                lhb=lhb,
                box_days_caps=box_days_caps,
            )
            for security in securities
        ]
        # 截面排名（rank_*/pct_rank_*）依赖当日全市场，查询时算，不落库。
        compute_cross_ranks(rows)
        sector_fallback = False
        if sector is not None:
            sector_values, sector_fallback = await self._load_sector(
                trade_date, sector, existing
            )
            blanks = _sector_blanks(sector.kind)
            for built in rows:
                built.update(sector_values.get(built["code"], blanks))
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
            "sector_daily": "sector_daily" in existing,
            "sector_flow_daily": "sector_flow_daily" in existing,
            # 表在 = 字段目录可用；当日有没有物化行由 indicators_ready 单独表达。
            "fact_indicator_daily": "fact_indicator_daily" in existing,
            **lhb_availability,
        }
        history_bars: dict[str, tuple[Bar, ...]] = {}
        if _capture_history:
            for code, code_bars in bars_by_code.items():
                series = _bar_series(code_bars)
                if series:
                    history_bars[code] = tuple(series)
        return ScreenUniverse(
            trade_date=trade_date,
            is_exact_date=is_exact_date,
            rows=rows,
            availability=availability,
            data_version=_version(trade_date, rows),
            indicators_ready=bool(indicators),
            sector_membership_fallback=sector_fallback,
            lhb_gap_windows=lhb_gap_windows,
            history_bars=history_bars,
        )

    async def load_live_base(
        self,
        live_day: date,
        prev_trade_date: date,
        *,
        sector: SectorScope | None = None,
        box_days_caps: Mapping[str, float] | None = None,
        now: datetime | None = None,
    ) -> ScreenUniverse | None:
        """盘中实时选股的历史底座：T-1 横截面 + 截至 T-1 的 60 根 Bar。

        只读日线历史/主数据/板块快照；**不读当日 fact_indicator_daily**（盘中尚未
        物化）也**不写任何日线事实表**。今日板块聚合用 `sector_flow_tick` 最后一拍，
        并用 `live_capture_usable` 判新鲜：过期拍不参与聚合，留待应用层标 stale。
        """
        universe = await self.load(
            prev_trade_date,
            is_exact_date=True,
            sector=None,
            box_days_caps=None,
            _min_lookback=LIVE_HISTORY_BARS,
            _capture_history=True,
        )
        if universe is None:
            return None
        sector_fallback = False
        sector_status: str | None = None
        sector_as_of: datetime | None = None
        if sector is not None:
            existing = await self._existing_tables()
            sector_values, sector_fallback = await self._load_sector(
                live_day,
                sector,
                existing,
                tick_now=now,
            )
            blanks = _sector_blanks(sector.kind)
            for built in universe.rows:
                built.update(sector_values.get(built["code"], blanks))
            sector_status, sector_as_of = await self._live_sector_status(
                live_day, existing, sector_values, now
            )
        universe.trade_date = live_day
        universe.is_exact_date = True
        universe.sector_membership_fallback = sector_fallback
        universe.live_sector_status = sector_status
        universe.live_sector_as_of = sector_as_of
        return universe

    async def _live_sector_status(
        self,
        live_day: date,
        existing: set[str],
        sector_values: Mapping[str, Mapping[str, Any]],
        now: datetime | None,
    ) -> tuple[str, datetime | None]:
        """板块实时来源状态：tick（新鲜现算）/daily（当日定格）/stale/missing。"""
        latest: datetime | None = None
        if "sector_flow_tick" in existing:
            latest = await self._session.scalar(
                select(func.max(_SECTOR_TICK.c.captured_at)).where(
                    _SECTOR_TICK.c.trade_date == live_day
                )
            )
            if latest is not None:
                latest = to_cn(latest)
        sources = {
            str(value.get("_sector_source"))
            for value in sector_values.values()
            if value.get("_sector_source") is not None
        }
        if "tick" in sources:
            return "tick", latest
        if "sector_flow_daily" in sources:
            return "daily", None
        if latest is not None:
            usable = now is None or live_capture_usable(captured_at=latest, now=now)
            return ("missing" if usable else "stale"), latest
        return "missing", None

    async def _load_sector(
        self,
        trade_date: date,
        sector: SectorScope,
        existing: set[str],
        *,
        tick_now: datetime | None = None,
    ) -> tuple[dict[str, dict[str, Any]], bool]:
        """每只股票「所属板块」的聚合字段（`sector_*`）。

        - 多概念默认取当日涨幅最高的板块（找发酵）；显式 `sector_name` 锁定时只算
          那一个板块，锁定的名字在对应 kind 下不存在 → `indicator.sector_ambiguous`。
        - 成分按扫描日的快照算（见 `_sector_membership`），返回值第二项表示是否
          回落到了「当前名单」（是则应用层会打 `sector.membership_as_of_today`）。
        - 板块行情全空时字段为 None（应用层记 `sector_missing` 进 missing），不补 0。
        """
        if not {"sector_member", "sector_meta", "sector_flow_daily"} <= existing:
            return {}, False
        names = {
            row.board_code: row.board_name
            for row in (
                await self._session.execute(
                    select(_SECTOR_META.c.board_code, _SECTOR_META.c.board_name).where(
                        _SECTOR_META.c.kind == sector.kind
                    )
                )
            ).all()
        }
        if sector.name is not None:
            names = {code: name for code, name in names.items() if name == sector.name}
            if not names:
                found = sorted(
                    {
                        row
                        for row in (
                            await self._session.execute(
                                select(_SECTOR_META.c.kind)
                                .where(_SECTOR_META.c.board_name == sector.name)
                                .distinct()
                            )
                        )
                        .scalars()
                        .all()
                        if row
                    }
                )
                raise InvalidArgument(
                    f"板块 {sector.name!r} 在 kind={sector.kind} 下不存在"
                    "（indicator.sector_ambiguous）",
                    code="indicator.sector_ambiguous",
                    detail={
                        "sector_name": sector.name,
                        "sector_kind": sector.kind,
                        "found_kinds": found,
                    },
                )
        boards = set(names)
        if not boards:
            return {}, False

        membership, fallback = await self._sector_membership(trade_date, boards, existing)
        metrics = await self._sector_board_metrics(
            trade_date,
            sector.kind,
            existing,
            board_names=names,
            membership=membership,
            membership_fallback=fallback,
            tick_now=tick_now,
        )
        boards_by_code: dict[str, set[str]] = {}
        for member in membership:
            boards_by_code.setdefault(member.code, set()).add(member.board_code)

        # 涨停家数 = zt_pool ∩ 当日 **PIT 成分**现算。`sector_daily.zt_count` 虽然
        # 已落库，但写路径按「当前 `sector_member` 名单」计数；历史扫描日的 PIT 名单
        # 可能不同，直接读列会让历史结果混进今天才有的成分（未来函数），故不切列。
        if "zt_pool" in existing:
            zt_codes = set(
                (
                    await self._session.execute(
                        select(_ZT_POOL.c.code).where(_ZT_POOL.c.trade_date == trade_date)
                    )
                )
                .scalars()
                .all()
            )
            for code, member_boards in boards_by_code.items():
                if code not in zt_codes:
                    continue
                for board_code in member_boards:
                    item = metrics.setdefault(board_code, _board_metrics())
                    item["zt_count"] = (item["zt_count"] or 0) + 1
            for board_code in boards:
                item = metrics.setdefault(board_code, _board_metrics())
                item["zt_count"] = item["zt_count"] or 0

        values: dict[str, dict[str, Any]] = {}
        for code, member_boards in boards_by_code.items():
            chosen = _pick_sector(sorted(member_boards), metrics)
            item = metrics.get(chosen, _board_metrics()) if chosen else _board_metrics()
            board_name = names.get(chosen) if chosen else None
            values[code] = {
                "sector_change_pct": item["change_pct"],
                "sector_zt_count": item["zt_count"],
                "sector_main_net": item["main_net"],
                "sector_crowd": item["crowd"],
                "sector_water_30": item["water_30"],
                "sector_rank": item["rank"],
                "_sector_kind": sector.kind,
                "_sector_name": board_name,
                "_sector_dynamic": _is_dynamic_sector(board_name),
                "_sector_source": item["source"],
            }
        return values, fallback

    async def _sector_membership(
        self, trade_date: date, boards: set[str], existing: set[str]
    ) -> tuple[list[Any], bool]:
        """扫描日的板块成分：`sector_member_snapshot` 里 <= trade_date 的最新一批。

        没有快照的早期日期才回落 `sector_member`（当前名单）并返回 `fallback=True`
        ——历史成分不可知时必须显式告诉调用方，而不是静默假装名单没变。
        """
        if "sector_member_snapshot" in existing:
            latest = await self._session.scalar(
                select(func.max(_SECTOR_SNAPSHOT.c.snapshot_date)).where(
                    _SECTOR_SNAPSHOT.c.snapshot_date <= trade_date
                )
            )
            if latest is not None:
                rows = (
                    await self._session.execute(
                        select(_SECTOR_SNAPSHOT.c.board_code, _SECTOR_SNAPSHOT.c.code).where(
                            _SECTOR_SNAPSHOT.c.snapshot_date == latest,
                            _SECTOR_SNAPSHOT.c.board_code.in_(boards),
                        )
                    )
                ).all()
                return list(rows), False
        rows = (
            await self._session.execute(
                select(_SECTOR_MEMBER.c.board_code, _SECTOR_MEMBER.c.code).where(
                    _SECTOR_MEMBER.c.board_code.in_(boards)
                )
            )
        ).all()
        return list(rows), True

    async def _sector_board_metrics(
        self,
        trade_date: date,
        kind: str,
        existing: set[str],
        *,
        board_names: Mapping[str, str],
        membership: Sequence[Any],
        membership_fallback: bool,
        tick_now: datetime | None = None,
    ) -> dict[str, dict[str, Any]]:
        """同 kind 全部板块当日的行情：涨幅 / 主力净额 / 拥挤度 / 涨幅名次。

        涨幅/主力净额优先 `sector_flow_daily`（15:40 收盘定格，`source=sector_flow_daily`）；
        当天该表还没有这个 kind 的行（15:40 前查「今天」）时，整批回落到
        `sector_flow_tick` 现算（`source=tick`）。按**日期**二选一，同一板块不会
        半截收盘值 + 半截盘中值混用。

        `crowd` 历史交易日直接读 `sector_daily.crowd`（item 486 落库），当天盘中
        列未刷新时由 `_fill_share_baselines` 按同一口径现算回落。
        """
        metrics: dict[str, dict[str, Any]] = {}

        def slot(board_code: str) -> dict[str, Any]:
            return metrics.setdefault(board_code, _board_metrics())

        daily_rows = 0
        if "sector_flow_daily" in existing:
            for row in (
                await self._session.execute(
                    select(
                        _SECTOR_FLOW.c.board_code,
                        _SECTOR_FLOW.c.change_pct,
                        _SECTOR_FLOW.c.main_net,
                    )
                    .select_from(
                        _SECTOR_FLOW.join(
                            _SECTOR_META,
                            _SECTOR_META.c.board_code == _SECTOR_FLOW.c.board_code,
                        )
                    )
                    .where(
                        _SECTOR_FLOW.c.trade_date == trade_date,
                        _SECTOR_META.c.kind == kind,
                    )
                )
            ).all():
                daily_rows += 1
                item = slot(row.board_code)
                item["change_pct"] = _as_float(row.change_pct)
                item["main_net"] = _as_float(row.main_net)
                item["source"] = "sector_flow_daily"
        if not daily_rows and "sector_flow_tick" in existing:
            await self._fill_sector_metrics_from_ticks(
                trade_date,
                kind,
                board_names,
                membership,
                membership_fallback,
                slot,
                now=tick_now,
            )
        if "sector_daily" in existing:
            for row in (
                await self._session.execute(
                    select(
                        _SECTOR_DAILY.c.board_code,
                        _SECTOR_DAILY.c.crowd,
                        _SECTOR_DAILY.c.main_net,
                    )
                    .select_from(
                        _SECTOR_DAILY.join(
                            _SECTOR_META,
                            _SECTOR_META.c.board_code == _SECTOR_DAILY.c.board_code,
                        )
                    )
                    .where(
                        _SECTOR_DAILY.c.trade_date == trade_date,
                        _SECTOR_META.c.kind == kind,
                    )
                )
            ).all():
                item = slot(row.board_code)
                if item["main_net"] is None:
                    item["main_net"] = _as_float(row.main_net)
                    if item["source"] is None:
                        item["source"] = "sector_daily"
                item["crowd"] = _as_float(row.crowd)
            await self._fill_share_baselines(trade_date, kind, slot)

        for board_code, rank in rank_values(
            {
                board_code: item["change_pct"]
                for board_code, item in metrics.items()
                if item["change_pct"] is not None
            }
        ).items():
            metrics[board_code]["rank"] = rank
        return metrics

    async def _fill_sector_metrics_from_ticks(
        self,
        trade_date: date,
        kind: str,
        board_names: Mapping[str, str],
        membership: Sequence[Any],
        membership_fallback: bool,
        slot: Callable[[str], dict[str, Any]],
        *,
        now: datetime | None = None,
    ) -> None:
        """用当日最后一拍 `sector_flow_tick` 现算板块涨幅/主力净额（盘中回落）。

        口径不另起一套：直接复用 `aggregate_sector_flow`（成分股 f3 等权均值、
        f62 求和、缺数据不计入）。成分用 `_sector_membership` 的 PIT 快照——
        当日新进/退出的成分不会串味；快照都不存在、只能回落当前名单时不信任
        动态板块（`pit_members=False`），与采集侧口径一致。
        """
        captured_at = await self._session.scalar(
            select(func.max(_SECTOR_TICK.c.captured_at)).where(
                _SECTOR_TICK.c.trade_date == trade_date
            )
        )
        if captured_at is None:
            return
        if now is not None and not live_capture_usable(
            captured_at=to_cn(captured_at), now=now
        ):
            return
        rows = (
            await self._session.execute(
                select(
                    _SECTOR_TICK.c.code,
                    _SECTOR_TICK.c.change_pct,
                    _SECTOR_TICK.c.main_net,
                ).where(_SECTOR_TICK.c.captured_at == captured_at)
            )
        ).all()
        if not rows:
            return
        ticks = {
            row.code: FlowTick(change_pct=row.change_pct, main_net=row.main_net)
            for row in rows
        }
        members: dict[str, list[str]] = {}
        for member in membership:
            members.setdefault(member.board_code, []).append(member.code)
        aggregates = aggregate_sector_flow(
            members=members,
            board_names=board_names,
            board_kinds={board_code: kind for board_code in members},
            ticks=ticks,
            pit_members=not membership_fallback,
        )
        for board_code, aggregate in aggregates.items():
            if aggregate.change_pct is None and aggregate.main_net is None:
                continue
            item = slot(board_code)
            item["change_pct"] = _as_float(aggregate.change_pct)
            item["main_net"] = _as_float(aggregate.main_net)
            item["source"] = "tick"

    async def _fill_share_baselines(
        self, trade_date: date, kind: str, slot: Callable[[str], dict[str, Any]]
    ) -> None:
        """`sector_daily` 的 crowd 已落列，`water_30` 仍按 share 现算。

        全项目唯一口径（`sector_flow_local.share_ratio`，crowd 只是 window=5 的特例），两条硬约束：
        - **历史不含当天**：当天的实时 share 不能进分母，否则比值恒等于 1；
        - **不足窗口给 None**：crowd 要 5 个、`water_30` 要 30 个已收盘交易日，
          缺就当缺（不拿更短窗口凑数，也不把缺数据当 0）。

        item 486 起 `sector_daily.crowd` 已回填：历史已收盘交易日直接读列；只有列是
        NULL（当天盘中尚未跑 15:25 刷新）才现算回落。`water_30` 未落列，照旧现算。
        一次查询同时取两个窗口：`dates` 取最近 30 个已收盘交易日，
        前 5 个只用于 crowd 回落，全部 30 个算 water_30。
        """
        dates = list(
            (
                await self._session.execute(
                    select(_SECTOR_DAILY.c.trade_date)
                    .distinct()
                    .where(_SECTOR_DAILY.c.trade_date < trade_date)
                    .order_by(_SECTOR_DAILY.c.trade_date.desc())
                    .limit(_SHARE_BASELINE_DAYS)
                )
            )
            .scalars()
            .all()
        )
        if not dates:
            return
        shares: dict[str, dict[date, float]] = {}
        for row in (
            await self._session.execute(
                select(
                    _SECTOR_DAILY.c.board_code,
                    _SECTOR_DAILY.c.trade_date,
                    _SECTOR_DAILY.c.share,
                )
                .select_from(
                    _SECTOR_DAILY.join(
                        _SECTOR_META,
                        _SECTOR_META.c.board_code == _SECTOR_DAILY.c.board_code,
                    )
                )
                .where(
                    _SECTOR_DAILY.c.trade_date.in_([trade_date, *dates]),
                    _SECTOR_META.c.kind == kind,
                )
            )
        ).all():
            share = _as_float(row.share)
            if share is not None:
                shares.setdefault(row.board_code, {})[row.trade_date] = share
        for board_code, by_date in shares.items():
            today_share = by_date.get(trade_date)
            item = slot(board_code)
            # crowd 列优先：历史已收盘交易日直接读库；NULL 说明当天盘中未刷新，
            # 按同一口径现算回落。
            if item.get("crowd") is None:
                crowd = share_ratio(
                    today_share,
                    [by_date[day] for day in dates[:WATER_HISTORY_DAYS] if day in by_date],
                    window=WATER_HISTORY_DAYS,
                )
                if crowd is not None:
                    item["crowd"] = float(crowd)
            water_30 = share_ratio(
                today_share,
                [by_date[day] for day in dates[:_SHARE_BASELINE_DAYS] if day in by_date],
                window=_SHARE_BASELINE_DAYS,
            )
            if water_30 is not None:
                item["water_30"] = float(water_30)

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
        lhb: _LhbAggregate | None = None,
        box_days_caps: Mapping[str, float] | None = None,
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
        # 非默认振幅口径的箱体天数：条件里带 amp_cap 时，用当日日线现算（不落库）。
        # 物化的只覆盖默认 15%，自定义上限必须查询时算，否则只能改表跑回填。
        if box_days_caps:
            history = (
                _bar_series(bars)
                if index is not None and index == len(bars) - 1
                else None
            )
            for field, amp_cap in box_days_caps.items():
                row[override_key(field, amp_cap)] = (
                    None
                    if history is None
                    else _box_days_with_cap(field, amp_cap, history)
                )
        # P1 龙虎榜窗口聚合：窗口不完整 / 全市场缺日 / 席位口径未知 → null。
        lhb_row = lhb.values(security.code) if lhb is not None else {}
        for lhb_spec in LHB_FIELD_SPECS:
            row[lhb_spec.name] = lhb_row.get(lhb_spec.name)
        return row


def _board_metrics() -> dict[str, Any]:
    return {
        "change_pct": None,
        "zt_count": None,
        "main_net": None,
        "crowd": None,
        # 当日 share ÷ 前 30 个已收盘交易日 share 均值（板块自身水位基线）。
        "water_30": None,
        "rank": None,
        # 涨幅/主力净额的来源：sector_flow_daily（收盘定格）/ tick（盘中现算）/ None。
        "source": None,
    }


def _pick_sector(boards: Sequence[str], metrics: dict[str, dict[str, Any]]) -> str | None:
    """命中板块里取当日涨幅最高的一个；都没有行情时取 board_code 最小的。"""
    if not boards:
        return None
    quoted = [code for code in boards if metrics.get(code, {}).get("change_pct") is not None]
    if not quoted:
        return boards[0]
    return min(quoted, key=lambda code: (-metrics[code]["change_pct"], code))


def _is_dynamic_sector(name: str | None) -> bool:
    if name is None:
        return False
    return any(keyword in name for keyword in DYNAMIC_SECTOR_KEYWORDS)


def _sector_blanks(kind: str) -> dict[str, Any]:
    """没命中任何板块的股票的板块字段（null 而不是 0）。"""
    return {
        "sector_change_pct": None,
        "sector_zt_count": None,
        "sector_main_net": None,
        "sector_crowd": None,
        "sector_water_30": None,
        "sector_rank": None,
        "_sector_kind": kind,
        "_sector_name": None,
        "_sector_dynamic": False,
        "_sector_source": None,
    }
def _lhb_primary_conditions(first: date, last: date) -> list:
    """「primary + 日期窗」过滤条件只写一遍（C 路线评审 F6）。

    collected 判定与净额/席位查询必须共用同一套 primary 过滤：collected 旧口径不带
    `is_primary`，某日只剩非 primary 或部分 raw 行时会被记成「已采集」、缺口窗口不
    触发，筛选字段落 0/计数，而评分侧按未发布给 null——同一事实两套口径。统一后
    「缺失/未发布/真 0」三态只在 `_LhbAggregate` 一处实现。collected 另排除有未收口
    lhb partial 缺口行的日子（G-1，与评分侧 `lhb_published` 同读缺口行）。
    """
    return [
        _LHB_RECORD.c.is_primary.is_(True),
        _LHB_RECORD.c.trade_date >= first,
        _LHB_RECORD.c.trade_date <= last,
    ]


class _LhbAggregate:
    """近 N 日龙虎榜的按票聚合（构造一次，`values(code)` 取该票所有窗口字段）。

    口径（S10，owner 裁定）：
    - 每个 `(code, trade_date)` 只取 `is_primary` 记录，不跨上榜原因重复计；
    - 次数 = 有 primary 记录的去重交易日数，同日多记录只算 1 天；
    - 窗口内个股无记录日 = 0；全市场某日没有任何龙虎榜记录 = 未采集，
      该窗口所有字段为 null（`lhb.not_collected`），不把缺口当「没上榜」；
    - 机构净额取 primary 记录前五席位中 `seat_type=inst` 的净额和（与 `dragon_tiger_get`
      同口径；当日无机构席位 = 0，该记录无席位明细 = 口径未知）；历史行 seat_type
      大写，按小写判定；
    - 游资净额取评级 S/A/B 席位之和，买/卖两榜完全相同行去重；
      上榜日一条席位明细都没有 = 口径未知（null，不补 0）。
    """

    def __init__(
        self,
        dates: Sequence[date],
        collected: set[date],
        board_net: dict[str, dict[date, float | None]],
        inst_net: dict[str, dict[date, float | None]],
        active_net: dict[str, dict[date, float | None]],
        active_ready: bool,
    ) -> None:
        self._dates = tuple(dates)
        self._collected = collected
        self._board_net = board_net
        self._inst_net = inst_net
        self._active_net = active_net
        self._active_ready = active_ready
        self.gap_windows = frozenset(
            n for n in LHB_WINDOWS if any(day not in collected for day in dates[:n])
        )

    def values(self, code: str) -> dict[str, float | int | None]:
        out: dict[str, float | int | None] = {}
        for n in LHB_WINDOWS:
            days = self._dates[:n]
            net_field = f"lhb_net_amt_{n}d"
            inst_field = f"lhb_inst_net_{n}d"
            active_field = f"lhb_active_net_{n}d"
            count_field = f"lhb_on_board_days_{n}"
            if len(days) < n or n in self.gap_windows:
                out.update(
                    {net_field: None, inst_field: None, active_field: None, count_field: None}
                )
                continue
            board = self._board_net.get(code, {})
            inst = self._inst_net.get(code, {})
            active = self._active_net.get(code, {})
            boarded = [day for day in days if day in board]
            out[count_field] = len(boarded)

            net_total = 0.0
            net_unknown = False
            for day in boarded:
                net_value = board[day]
                if net_value is None:
                    net_unknown = True
                    break
                net_total += net_value
            out[net_field] = None if net_unknown else net_total

            inst_total = 0.0
            inst_unknown = False
            for day in boarded:
                if day not in inst:
                    inst_unknown = True
                    break
                inst_value = inst[day]
                inst_total += inst_value or 0.0
            out[inst_field] = None if inst_unknown else inst_total

            if not self._active_ready:
                out[active_field] = None
                continue
            active_total = 0.0
            active_unknown = False
            for day in boarded:
                if day not in active:
                    active_unknown = True
                    break
                active_value = active[day]
                if active_value is None:
                    active_unknown = True
                    break
                active_total += active_value
            out[active_field] = None if active_unknown else active_total
        return out


async def _load_lhb(
    session: AsyncSession,
    lhb_dates: Sequence[date],
    existing: set[str],
) -> tuple[_LhbAggregate | None, dict[str, bool]]:
    """装近 N 日龙虎榜聚合所需的原始行；表缺失按「数据源未接入」降级。"""
    availability = {
        "lhb_record": "lhb_record" in existing,
        "lhb_seat": False,
    }
    if not lhb_dates:
        return None, availability
    first, last = lhb_dates[-1], lhb_dates[0]

    collected: set[date] = set()
    # collected 判定只看 primary 行（F6）：只有非 primary / 部分 raw 行的日子不算已采集。
    collected_days: list[date] = []
    board_net: dict[str, dict[date, float | None]] = {}
    inst_net: dict[str, dict[date, float | None]] = {}
    active_net: dict[str, dict[date, float | None]] = {}
    # 挂接键是复合 (trade_date, trade_id)（C 路线评审 F5）：`lhb_record` 主键就是这两列，
    # 东财 TRADE_ID 不保证跨日不复用——只按 trade_id 做键时，另一天的同名 ID 会把
    # 席位/净额串到错误的日期上（净额互染、席位串日）。
    primary_ids: dict[tuple[date, str], str] = {}

    if "lhb_record" in existing:
        collected_days = list(
            (
                await session.execute(
                    select(_LHB_RECORD.c.trade_date)
                    .distinct()
                    .where(
                        *_lhb_primary_conditions(first, last),
                        # G-1（C 片第 2 轮）：当日存在未收口的 lhb partial 缺口行就不算
                        # 「已采集」——三报表没翻页取尽的日子里，缺的票既可能没落库也可能
                        # 只剩半张，按已采集会给窗口字段真 0/错净额。与评分侧 `lhb_published`、
                        # 重评 `recent_lhb_dates` 读同一批缺口行，一套事实一个口径。
                        ~lhb_partial_open_exists(_LHB_RECORD),
                    )
                )
            )
            .scalars()
            .all()
        )
        collected = set(collected_days)
        records = (
            await session.execute(
                select(
                    _LHB_RECORD.c.trade_date,
                    _LHB_RECORD.c.trade_id,
                    _LHB_RECORD.c.code,
                    _LHB_RECORD.c.net_buy,
                )
                .where(*_lhb_primary_conditions(first, last))
                .order_by(_LHB_RECORD.c.trade_date, _LHB_RECORD.c.trade_id)
            )
        ).all()
        # 同票同日 ≥2 条 primary（数据异常）与派生/评分/展示同一判据折叠
        # （`select_primary_trade_id`：|净额| 降序 + trade_id 升序，C 路线评审 F4），
        # 不再「批内留第一条」。补单#1（P1）口径：择一虽确定，冲突仍必须点名——
        # 混写/重复 primary 日的净额取值差异要能在日志里查到，不静默合并。
        grouped: dict[tuple[str, date], list] = {}
        for record in records:
            grouped.setdefault((normalize_code(record.code), record.trade_date), []).append(
                record
            )
        conflicts = [
            (code, day) for (code, day), rows in grouped.items() if len(rows) > 1
        ]
        if conflicts:
            logger.warning(
                "lhb 筛选侧同归一键多条 primary %s..%s：%d 个（|净额| 降序 + trade_id "
                "升序取一，其余被折叠）：%s",
                first,
                last,
                len(conflicts),
                "、".join(f"{code}@{day}" for code, day in conflicts[:10]),
            )
        for (code, day), rows in grouped.items():
            chosen_id = select_primary_trade_id(
                (row.trade_id, row.net_buy) for row in rows
            )
            chosen = next(r for r in rows if str(r.trade_id) == chosen_id)
            board_net.setdefault(code, {})[day] = (
                None if chosen.net_buy is None else float(chosen.net_buy)
            )
            primary_ids[(day, chosen.trade_id)] = code

    active_codes: set[str] = set()
    if {"lhb_seat", "lhb_seat_stats"} <= existing:
        latest_as_of = await session.scalar(select(func.max(_LHB_SEAT_STATS.c.as_of_date)))
        if latest_as_of is not None:
            active_codes = set(
                (
                    await session.execute(
                        select(_LHB_SEAT_STATS.c.seat_code).where(
                            _LHB_SEAT_STATS.c.as_of_date == latest_as_of,
                            _LHB_SEAT_STATS.c.grade.in_(_ACTIVE_SEAT_GRADES),
                        )
                    )
                )
                .scalars()
                .all()
            )
    active_ready = bool(active_codes)

    if "lhb_seat" in existing and primary_ids:
        seats = (
            await session.execute(
                select(
                    _LHB_SEAT.c.trade_date,
                    _LHB_SEAT.c.trade_id,
                    _LHB_SEAT.c.seat_name,
                    _LHB_SEAT.c.seat_code,
                    _LHB_SEAT.c.seat_type,
                    _LHB_SEAT.c.buy,
                    _LHB_SEAT.c.sell,
                    _LHB_SEAT.c.net,
                ).where(
                    _LHB_SEAT.c.trade_date >= first,
                    _LHB_SEAT.c.trade_date <= last,
                    # 席位挂接必须同时约束两列（C 路线评审 F5）：`lhb_seat` 主键含
                    # trade_date，只 `in_(trade_id)` 在跨日复用 TRADE_ID 时会把别的
                    # 日期的席位串进本记录（净额互染）。
                    tuple_(_LHB_SEAT.c.trade_date, _LHB_SEAT.c.trade_id).in_(
                        tuple(primary_ids)
                    ),
                )
            )
        ).all()
        # 席位挂接键 = (trade_date, trade_id) 复合（F5）；`in_(tuple(primary_ids))`
        # 已保证返回的每行都能落进主键集。
        seen: dict[tuple[date, str], set[tuple[Any, ...]]] = {}
        inst_totals: dict[tuple[date, str], float] = {}
        active_totals: dict[tuple[date, str], float] = {}
        with_seats: set[tuple[date, str]] = set()
        for seat in seats:
            rid: tuple[date, str] = (seat.trade_date, seat.trade_id)
            with_seats.add(rid)
            # 买榜/卖榜同一席位会各出现一次：按整行去重，不重复计净额。
            dedupe = (
                seat.seat_name,
                seat.seat_code,
                seat.buy,
                seat.sell,
                seat.net,
            )
            bucket = seen.setdefault(rid, set())
            if dedupe in bucket:
                continue
            bucket.add(dedupe)
            if seat.seat_code in INVESTOR_CATEGORY_SEAT_CODES:
                continue
            net_value = float(seat.net) if seat.net is not None else 0.0
            # 历史行 seat_type 存大写（INST/NORTH），按小写判定，与 lhb_stats 同口径。
            if (seat.seat_type or "").lower() == "inst":
                inst_totals[rid] = inst_totals.get(rid, 0.0) + net_value
            if seat.seat_code in active_codes:
                active_totals[rid] = active_totals.get(rid, 0.0) + net_value
        for (day, trade_id), code in primary_ids.items():
            rid = (day, trade_id)
            has_seats = rid in with_seats
            inst_net.setdefault(code, {})[day] = (
                inst_totals.get(rid, 0.0) if has_seats else None
            )
            if active_ready:
                active_net.setdefault(code, {})[day] = (
                    active_totals.get(rid, 0.0) if has_seats else None
                )
    availability["lhb_seat"] = "lhb_seat" in existing

    return (
        _LhbAggregate(lhb_dates, collected, board_net, inst_net, active_net, active_ready),
        availability,
    )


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
