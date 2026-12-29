"""盘中选股扫描的箱体读取 + 命中落库适配器（analysis infrastructure，S1）。

两件事：

1. `load(prev_trade_dates)`：一条 `kline_daily` 的 `GROUP BY code` 聚合算最近 20 根
   **已完成**日线箱体（`T-20..T-1`，不含扫描日），`HAVING count(*) = 20` 挡掉上市
   不足 / 长期停牌缺根的股票；再联 `securities` 补 `name/is_st`。跨域只读用
   `table()` + 最小列投影（不 import 对端 ORM）。
2. `upsert` / `list_unpublished` / `mark_published`：`screen_live_hit` 的幂等写入
   与事件补发依据。同日同票二次命中不增行：`hit_count` 递增、`max_*` 取大、
   `first_seen_at` 与 `event_published_at` 不动。

会话生命周期归调用方：这里只 `execute`，不 commit（与 `SqlIndicatorStore` 一致）。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, cast

from sqlalchemy import Boolean, Date, Integer, column, delete, func, select, table
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from app.analysis.domain.live_screen import (
    LiveScreenCoverage,
    LiveScreenHistory,
    LiveScreenHistoryRow,
    LiveScreenHit,
)
from app.shared.infra.columns import AMOUNT, ID, PRICE, RATIO, TEXT, TZ
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import now_cn

_KLINE = table(
    "kline_daily",
    column("code", TEXT),
    column("trade_date", Date),
    column("high", PRICE),
    column("low", PRICE),
)
_SECURITIES = table(
    "securities",
    column("code", TEXT),
    column("name", TEXT),
    column("is_st", Boolean),
)
_SCREEN_LIVE_HIT = table(
    "screen_live_hit",
    column("trade_date", Date),
    column("pattern", TEXT),
    column("code", TEXT),
    column("name", TEXT),
    column("price", PRICE),
    column("change_pct", RATIO),
    column("volume_ratio", RATIO),
    column("volume", ID),
    column("amount", AMOUNT),
    column("box_high", PRICE),
    column("box_low", PRICE),
    column("box_amp", RATIO),
    column("break_pct", RATIO),
    column("is_st", Boolean),
    column("first_seen_at", TZ),
    column("last_seen_at", TZ),
    column("hit_count", Integer),
    column("max_break_pct", RATIO),
    column("max_volume_ratio", RATIO),
    column("as_of", TZ),
    column("ingested_at", TZ),
    column("event_published_at", TZ),
)
#: 跨域只读投影：`task_run` 归 system 域，S3 读路径只取 `result.coverage` 与本域
#: 「哪一天扫过」的事实。不 import 对方 ORM（见 `tests/test_analysis_import_hygiene.py`）。
_TASK_RUN = table(
    "task_run",
    column("task_name", TEXT),
    column("status", TEXT),
    column("started_at", TZ),
    column("result", JSONB),
    # 测试/运维补数据时用得到（`trigger` 是 NOT NULL 且无 server default）。
    column("trigger", TEXT),
)

#: 箱体窗口固定 20 根已完成日线（`box_high_20` 的定义，见 indicators.py）。
BOX_BARS = 20
#: 与 `fact_indicator_daily.box_amp_20` 的 `numeric(14,6)` 精度对齐：对拍时可比。
_BOX_AMP_QUANT = Decimal("0.000001")
#: 扫描任务的调度名（`main._scan_live_screen` 的 `add_interval_job` 名）。覆盖率只从
#: 该任务的 `task_run.result.coverage` 读——`screen_live_hit` 本身不存覆盖率。
TASK_NAME = "screen-live"
#: 报告日按北京时间切（`started_at` 存 UTC 的 timestamptz）。
_CN_TZ_NAME = "Asia/Shanghai"


class SqlLiveScreenStore:
    """`LiveScreenHistoryPort` + `LiveHitStore` 的实现（S2 装配时注入）。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def latest_trade_date(self) -> date | None:
        """`kline_daily` 全市场最新交易日；`!= 上一交易日` 说明 T-1 还没定格。"""
        latest = await self._session.scalar(
            select(func.max(_KLINE.c.trade_date))
        )
        return cast("date | None", latest)

    async def latest_hit_date(self, pattern: str) -> date | None:
        """该形态最近一个「有命中落库」的交易日（S3 默认日回退用）。

        为什么不用「今天」或日历上一交易日：非交易日、盘中首拍之前（09:35 前）都
        没有当日数据，回退到最近一个扫描日才能让「今日盘中突破」视图不空转。
        当日扫过但 0 命中是唯一例外——那时退到上一扫描日，属于可接受的取舍。
        """
        latest = await self._session.scalar(
            select(func.max(_SCREEN_LIVE_HIT.c.trade_date)).where(
                _SCREEN_LIVE_HIT.c.pattern == pattern
            )
        )
        return cast("date | None", latest)

    async def list_hits(
        self, trade_date: date, pattern: str, *, limit: int = 200
    ) -> list[LiveScreenHit]:
        """某日某形态的命中行；`first_seen_at DESC` 与 `ix_screen_live_hit_board` 同序。"""
        rows = (
            await self._session.execute(
                select(_SCREEN_LIVE_HIT)
                .where(
                    _SCREEN_LIVE_HIT.c.trade_date == trade_date,
                    _SCREEN_LIVE_HIT.c.pattern == pattern,
                )
                .order_by(
                    _SCREEN_LIVE_HIT.c.first_seen_at.desc(),
                    _SCREEN_LIVE_HIT.c.code,
                )
                .limit(limit)
            )
        ).mappings()
        return [_hit_from_mapping(dict(row)) for row in rows]

    async def scan_coverage(self, trade_date: date) -> LiveScreenCoverage | None:
        """该交易日最近一次成功扫描的覆盖率；没有任务行 / 结果里没 coverage 时返回 None。

        `task_name` 固定 `screen-live`（一个任务扫全部形态），所以不按 `pattern` 过滤。
        任务行可能被清理，缺了就返回 None，不拿 0 冒充。
        """
        cn_date = func.timezone(
            _CN_TZ_NAME, _TASK_RUN.c.started_at
        ).cast(Date)
        result = await self._session.scalar(
            select(_TASK_RUN.c.result)
            .where(
                _TASK_RUN.c.task_name == TASK_NAME,
                _TASK_RUN.c.status == "ok",
                cn_date == trade_date,
            )
            .order_by(_TASK_RUN.c.started_at.desc())
            .limit(1)
        )
        return _coverage_from_result(result)

    async def load(self, prev_trade_dates: Sequence[date]) -> LiveScreenHistory:
        """按 20 个已完成交易日算箱体；窗口不足 20 天是调用方 bug，直接拒绝。

        参数必须是**日历上 T 前第 20 个到第 1 个交易日**（升序/降序都行，去重后
        排序）。传少了不会「凑合算」——`HAVING count(*) = 20` 本来就会全空，但
        静默空截面会被误读成「全市场无突破」，所以这里显式报错。
        """
        dates = sorted(set(prev_trade_dates))
        if len(dates) != BOX_BARS:
            raise InvalidArgument(
                f"prev_trade_dates 必须是 {BOX_BARS} 个交易日，收到 {len(dates)} 个"
            )
        rows = (
            await self._session.execute(
                select(
                    _KLINE.c.code,
                    _SECURITIES.c.name,
                    _SECURITIES.c.is_st,
                    func.max(_KLINE.c.high).label("box_high"),
                    func.min(_KLINE.c.low).label("box_low"),
                    func.count().label("bars"),
                )
                .select_from(
                    _KLINE.join(_SECURITIES, _KLINE.c.code == _SECURITIES.c.code)
                )
                .where(_KLINE.c.trade_date.between(dates[0], dates[-1]))
                .group_by(_KLINE.c.code, _SECURITIES.c.name, _SECURITIES.c.is_st)
                .having(func.count() == BOX_BARS)
            )
        ).all()
        history: list[LiveScreenHistoryRow] = []
        for code, name, is_st, box_high, box_low, bars in rows:
            amp = None
            if box_low is not None and box_low > 0:
                amp = ((box_high - box_low) / box_low).quantize(
                    _BOX_AMP_QUANT, rounding=ROUND_HALF_UP
                )
            if amp is None:
                # box_low <= 0 是脏数据（价格不可能为 0），不放行箱体振幅。
                continue
            history.append(
                LiveScreenHistoryRow(
                    code=code,
                    name=name,
                    is_st=bool(is_st),
                    box_high=box_high,
                    box_low=box_low,
                    box_amp=amp,
                    bars=int(bars),
                )
            )
        short = await self._session.scalar(
            select(func.count())
            .select_from(
                select(_KLINE.c.code)
                .select_from(
                    _KLINE.join(_SECURITIES, _KLINE.c.code == _SECURITIES.c.code)
                )
                .where(_KLINE.c.trade_date.between(dates[0], dates[-1]))
                .group_by(_KLINE.c.code)
                .having(func.count() < BOX_BARS)
                .subquery()
            )
        )
        return LiveScreenHistory(
            rows=tuple(history),
            trade_dates=tuple(dates),
            short_bars=int(short or 0),
        )

    async def upsert(self, row: LiveScreenHit) -> None:
        """写一条命中事实；同日同票二次写入不增行（`hit_count + 1`、`max_*` 取大）。

        只更新「最近一拍」字段：`last_seen_at/price/change_pct/volume_ratio/
        volume/amount/as_of/ingested_at`；`first_seen_at` / `event_published_at`
        不动（补发依据不能被后一拍清掉）。
        """
        values = {
            "trade_date": row.trade_date,
            "pattern": row.pattern,
            "code": row.code,
            "name": row.name,
            "price": row.price,
            "change_pct": row.change_pct,
            "volume_ratio": row.volume_ratio,
            "volume": row.volume,
            "amount": row.amount,
            "box_high": row.box_high,
            "box_low": row.box_low,
            "box_amp": row.box_amp,
            "break_pct": row.break_pct,
            "is_st": row.is_st,
            "first_seen_at": row.first_seen_at,
            "last_seen_at": row.last_seen_at,
            "hit_count": row.hit_count,
            # 首插时 max_* 就是本拍值；冲突时由下面的 GREATEST 维护。
            "max_break_pct": (
                row.max_break_pct if row.max_break_pct is not None else row.break_pct
            ),
            "max_volume_ratio": (
                row.max_volume_ratio
                if row.max_volume_ratio is not None
                else row.volume_ratio
            ),
            "as_of": row.as_of,
            "ingested_at": row.ingested_at,
            "event_published_at": row.event_published_at,
        }
        statement = insert(_SCREEN_LIVE_HIT).values(values)
        statement = statement.on_conflict_do_update(
            index_elements=[
                _SCREEN_LIVE_HIT.c.trade_date,
                _SCREEN_LIVE_HIT.c.pattern,
                _SCREEN_LIVE_HIT.c.code,
            ],
            set_={
                "last_seen_at": statement.excluded.last_seen_at,
                "price": statement.excluded.price,
                "change_pct": statement.excluded.change_pct,
                "volume_ratio": statement.excluded.volume_ratio,
                "volume": statement.excluded.volume,
                "amount": statement.excluded.amount,
                "as_of": statement.excluded.as_of,
                "ingested_at": statement.excluded.ingested_at,
                "hit_count": _SCREEN_LIVE_HIT.c.hit_count + 1,
                "max_break_pct": func.greatest(
                    _SCREEN_LIVE_HIT.c.max_break_pct,
                    statement.excluded.max_break_pct,
                ),
                "max_volume_ratio": func.greatest(
                    _SCREEN_LIVE_HIT.c.max_volume_ratio,
                    statement.excluded.max_volume_ratio,
                ),
            },
        )
        await self._session.execute(statement)

    async def list_unpublished(
        self, trade_date: date, pattern: str
    ) -> list[LiveScreenHit]:
        """当日该形态还没发事件的行（`event_published_at IS NULL`），按首见排序。"""
        rows = (
            await self._session.execute(
                select(_SCREEN_LIVE_HIT)
                .where(
                    _SCREEN_LIVE_HIT.c.trade_date == trade_date,
                    _SCREEN_LIVE_HIT.c.pattern == pattern,
                    _SCREEN_LIVE_HIT.c.event_published_at.is_(None),
                )
                .order_by(_SCREEN_LIVE_HIT.c.first_seen_at, _SCREEN_LIVE_HIT.c.code)
            )
        ).mappings()
        return [_hit_from_mapping(dict(row)) for row in rows]

    async def purge_before(self, cutoff: date) -> int:
        """删除 `trade_date < cutoff` 的命中行；返回删除行数（重跑幂等）。"""
        result = cast(
            "CursorResult[Any]",
            await self._session.execute(
                delete(_SCREEN_LIVE_HIT).where(_SCREEN_LIVE_HIT.c.trade_date < cutoff)
            ),
        )
        return int(result.rowcount or 0)

    async def mark_published(
        self,
        trade_date: date,
        pattern: str,
        codes: Sequence[str],
        *,
        published_at: datetime | None = None,
    ) -> int:
        """把指定代码标成事件已投递；已标过的行不覆盖首次投递时间。"""
        wanted = list(dict.fromkeys(codes))
        if not wanted:
            return 0
        result = cast(
            "CursorResult[Any]",
            await self._session.execute(
                _SCREEN_LIVE_HIT.update()
                .where(
                    _SCREEN_LIVE_HIT.c.trade_date == trade_date,
                    _SCREEN_LIVE_HIT.c.pattern == pattern,
                    _SCREEN_LIVE_HIT.c.code.in_(wanted),
                    _SCREEN_LIVE_HIT.c.event_published_at.is_(None),
                )
                .values(event_published_at=published_at or now_cn())
            ),
        )
        return int(result.rowcount or 0)


def _coverage_from_result(result: object) -> LiveScreenCoverage | None:
    """从 `task_run.result` 里挑出 `coverage` 的四个字段（S2 写入的是 `ScanCoverage.to_payload()`）。

    任务行清理 / 旧版本没写 coverage 时返回 None；字段缺失或类型不对也置 None，
    **不**把「没采到」当 0。
    """
    if not isinstance(result, dict):
        return None
    coverage = result.get("coverage")
    if not isinstance(coverage, dict):
        return None

    def _count(key: str) -> int | None:
        value = coverage.get(key)
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None
        return int(value)

    return LiveScreenCoverage(
        requested=_count("requested"),
        history_short=_count("history_short"),
        failed_batches=_count("failed_batches"),
        price_missing=_count("price_missing"),
    )


def _hit_from_mapping(row: Mapping[str, object]) -> LiveScreenHit:
    return LiveScreenHit(
        trade_date=cast(date, row["trade_date"]),
        pattern=cast(str, row["pattern"]),
        code=cast(str, row["code"]),
        name=cast(str, row["name"]),
        price=cast(Decimal, row["price"]),
        box_high=cast(Decimal, row["box_high"]),
        first_seen_at=cast(datetime, row["first_seen_at"]),
        last_seen_at=cast(datetime, row["last_seen_at"]),
        as_of=cast(datetime, row["as_of"]),
        ingested_at=cast(datetime, row["ingested_at"]),
        change_pct=cast(Decimal | None, row["change_pct"]),
        volume_ratio=cast(Decimal | None, row["volume_ratio"]),
        volume=cast(int | None, row["volume"]),
        amount=cast(Decimal | None, row["amount"]),
        box_low=cast(Decimal | None, row["box_low"]),
        box_amp=cast(Decimal | None, row["box_amp"]),
        break_pct=cast(Decimal | None, row["break_pct"]),
        is_st=bool(row["is_st"]),
        event_published_at=cast(datetime | None, row["event_published_at"]),
        hit_count=int(cast(int, row["hit_count"]) or 0),
        max_break_pct=cast(Decimal | None, row["max_break_pct"]),
        max_volume_ratio=cast(Decimal | None, row["max_volume_ratio"]),
    )
