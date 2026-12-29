"""个股级与盘面级附加数据的落库用例。

覆盖：盘面情绪日表、个股资金流、个股题材标签、分钟 K 线、封单快照。
口径与 `sync.py` 一致：拿不到就 `missing`，绝不写 0；写入按主键幂等。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import date, datetime
from datetime import time as dt_time
from typing import Protocol

from app.marketdata.application.emotion import GetEmotion
from app.marketdata.application.sync import gather_cancel_siblings
from app.marketdata.domain import index_catalog
from app.marketdata.domain.models import (
    DtStock,
    SealRow,
    SprintStock,
    StockFlowRow,
    StockThemeRow,
    ZbStock,
    ZtStock,
)
from app.marketdata.domain.ports import (
    MarketSnapshotPort,
    MinutePort,
    SyncRepository,
)
from app.marketdata.domain.source_health import current_source
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import CN_TZ, combine_cn, now_cn, now_utc, trade_date_of
from app.shared.kernel.trading_rules import is_stock_code

logger = logging.getLogger(__name__)

# 封单快照的五个时点（10:00 / 11:00 / 13:30 / 14:30 / 15:00）
SEAL_SLOTS: tuple[tuple[str, dt_time], ...] = (
    ("10:00", dt_time(10, 0)),
    ("11:00", dt_time(11, 0)),
    ("13:30", dt_time(13, 30)),
    ("14:30", dt_time(14, 30)),
    ("15:00", dt_time(15, 0)),
)
SEAL_GRACE_MINUTES = 6


class FlowPort(Protocol):
    async def get_stock_flows(self, codes: Sequence[str]) -> dict[str, StockFlowRow]: ...


class ThemePort(Protocol):
    async def get_stock_themes(
        self, codes: Sequence[str], *, concurrency: int = ...
    ) -> dict[str, StockThemeRow]: ...


def pool_universe(
    zt: Sequence[ZtStock] | None = None,
    zb: Sequence[ZbStock] | None = None,
    dt: Sequence[DtStock] | None = None,
    sprint: Sequence[SprintStock] | None = None,
    *,
    extra: Sequence[str] = (),
    limit: int = 800,
) -> list[str]:
    """池子并集去重（涨停 ∪ 炸板 ∪ 跌停 ∪ 强势股），可选追加持仓/自选。"""
    seen: dict[str, None] = {}
    for stocks in (zt, zb, dt, sprint):
        for stock in stocks or ():
            raw = stock.get("code") if isinstance(stock, dict) else getattr(stock, "code", None)
            code = str(raw or "").strip()
            if code:
                seen.setdefault(code, None)
    for code in extra:
        clean = str(code).strip()
        if clean:
            seen.setdefault(clean, None)
    return list(seen)[:limit]


def stock_only_codes(codes: Sequence[str]) -> tuple[list[str], list[str]]:
    """拆成 `(6 位个股代码, 被丢弃的非个股目标)`，保序去重。

    自选表允许指数短键（`sh`/`hs300`…）与涨跌家数 `market`（docs/api-reference.md
    「自选」三类目标），而资金流 / 题材 / 分钟线只认个股代码。非个股目标必须在
    调用上游前挡住：`normalize_code("market")` 抛 `InvalidArgument`，在
    `asyncio.gather` 里会打断整批采集（2026-11-30 分钟线整批中断即此）。
    """
    kept: dict[str, None] = {}
    dropped: list[str] = []
    for raw in codes:
        code = str(raw).strip()
        if not code:
            continue
        if is_stock_code(code):
            kept.setdefault(code, None)
        else:
            dropped.append(code)
    return list(kept), dropped


class SyncEmotion:
    """把盘面情绪算出来并写入 `emotion_daily`（供次日环比、情绪走势图使用）。"""

    def __init__(self, emotion: GetEmotion, repo: SyncRepository) -> None:
        self._emotion = emotion
        self._repo = repo

    async def execute(self, *, trade_date: date | None = None) -> ToolResult:
        result = await self._emotion.execute(trade_date=trade_date)
        if result.fact is None:
            return result
        ingested_at = now_utc()
        board = self._emotion.last_board
        if board is None:  # 防御：正常路径一定已赋值
            return missing("情绪计算未产出中间对象", as_of=ingested_at)
        # 派生表：情绪由三池 + 前一日库内数据算出，不直接来自任何上游源。
        written = await self._repo.upsert_emotion(
            board, ingested_at=ingested_at, source="derived"
        )
        await self._repo.commit()
        return ok(
            {
                "trade_date": board.trade_date.isoformat(),
                "sentiment": board.sentiment,
                "written": written,
            },
            evidence="三池全量 + 前一日 emotion_daily 环比；source=derived",
            as_of=ingested_at,
        )


class SyncStockFlows:
    """个股资金流（主力/超大/大/小单净额与占比）。"""

    def __init__(self, port: FlowPort, repo: SyncRepository) -> None:
        self._port = port
        self._repo = repo

    async def execute(
        self, codes: Sequence[str], *, trade_date: date | None = None
    ) -> ToolResult:
        target = trade_date or trade_date_of(now_cn())
        wanted, dropped = stock_only_codes(codes)
        if dropped:
            logger.info("sync:flows 跳过非个股目标（自选里的指数/涨跌家数不采个股资金流）：%s", dropped)
        if not wanted:
            return missing("没有需要采集资金流的股票（自选里只有指数/涨跌家数等非个股目标）")
        ingested_at = now_utc()
        try:
            rows = await self._port.get_stock_flows(wanted)
        except (DataUnavailable, InvalidArgument) as exc:
            logger.warning("sync:flows 取数失败：%s", exc)
            return missing(f"资金流取数失败：{exc}", as_of=ingested_at)
        if not rows:
            return missing("资金流返回空（非交易日或上游限流）", as_of=ingested_at)
        written = await self._repo.upsert_stock_flows(
            target, list(rows.values()), ingested_at=ingested_at
        )
        await self._repo.commit()
        # 覆盖度要显式报：全市场口径下总有一批退市/停牌代码上游不返回（11-23 实测 5570 只里
        # 约 92 只在 sector_member 里但已无日线），不足 90% 才当缺口说，别把「正常少量缺」
        # 和「整批断连」混成同一件事。
        coverage = written / len(wanted)
        gaps: list[str] = []
        if dropped:
            gaps.append(
                f"跳过 {len(dropped)} 个非个股目标（{'、'.join(dropped[:5])}）：指数/涨跌家数没有个股资金流"
            )
        if coverage < 0.9:
            gaps.append(
                f"个股资金流只覆盖 {written}/{len(wanted)}（{coverage:.1%}）：上游 ulist 未返回的代码"
                "通常是退市/停牌，板块聚合会相应少算这些成分"
            )
        # 直接构造 ToolResult：`ok()` 不接受 gap，传进去会掉进 extra 里静默丢掉（踩过）
        return ToolResult(
            fact={
                "trade_date": target.isoformat(),
                "requested": len(wanted),
                "written": written,
                "skipped": len(dropped),
                "coverage": round(coverage, 4),
                "missing": [code for code in wanted if code not in rows][:20],
            },
            gap="；".join(gaps) or None,
            evidence=(
                "东财 ulist.np/get（f62/f184/f66/f69/f72/f75/f84/f87）；"
                f"source={current_source() or 'eastmoney'}"
            ),
            as_of=ingested_at,
        )


class SyncStockThemes:
    """个股题材标签（stock/get 的 f129 概念串）+ 当日题材榜 `theme_daily`。"""

    def __init__(self, port: ThemePort, repo: SyncRepository) -> None:
        self._port = port
        self._repo = repo

    async def execute(
        self,
        codes: Sequence[str],
        *,
        trade_date: date | None = None,
        concurrency: int = 4,
    ) -> ToolResult:
        target = trade_date or trade_date_of(now_cn())
        wanted, dropped = stock_only_codes(codes)
        if dropped:
            logger.info("sync:themes 跳过非个股目标：%s", dropped)
        if not wanted:
            return missing("没有需要采集题材的股票（自选里只有指数/涨跌家数等非个股目标）")
        ingested_at = now_utc()
        try:
            rows = await self._port.get_stock_themes(wanted, concurrency=concurrency)
        except (DataUnavailable, InvalidArgument) as exc:
            logger.warning("sync:themes 取数失败，改用本地涨停原因兜底：%s", exc)
            return await self._fallback_from_reasons(
                target, ingested_at=ingested_at, reason=str(exc)
            )
        if not rows:
            return await self._fallback_from_reasons(
                target, ingested_at=ingested_at, reason="题材标签全部取数失败"
            )
        written = await self._repo.upsert_stock_themes(
            target, list(rows.values()), ingested_at=ingested_at
        )
        # 题材榜只统计当日涨停的股票（题材归因的口径是「有几家涨停」）
        themes_written = await self._repo.rebuild_theme_daily(
            target, ingested_at=ingested_at
        )
        await self._repo.commit()
        return ok(
            {
                "trade_date": target.isoformat(),
                "written": written,
                "themes": themes_written,
                "skipped": len(dropped),
                "missing": len(wanted) - len(rows),
            },
            evidence=(
                "东财 stock/get（f57/f58/f100/f128/f129）；"
                f"source={current_source() or 'eastmoney'}"
            ),
            as_of=ingested_at,
        )

    async def _fallback_from_reasons(
        self, target: date, *, ingested_at, reason: str
    ) -> ToolResult:
        """东财题材不可用时，用当天已落库的涨停原因（同花顺）重建题材榜。

        题材榜的口径本来就是「当日涨停股各自挂什么题材」，涨停原因就是这个问题的
        现成答案；东财封禁期间（2026-11-27 起 intermittently all_sources_failed）
        题材页整片空白，就是这个兜底要解决的问题。本地也没有涨停原因（盘前/数据未采）
        时仍然按缺数上报，不假装成功。
        """
        try:
            written = await self._repo.rebuild_stock_themes_from_reasons(
                target, ingested_at=ingested_at
            )
        except Exception as exc:  # noqa: BLE001 - 兜底失败仍按缺数上报
            logger.warning("sync:themes 涨停原因兜底失败：%s", exc)
            return missing(f"题材标签取数失败：{reason}", as_of=ingested_at)
        if not written:
            return missing(f"题材标签取数失败：{reason}", as_of=ingested_at)
        themes_written = await self._repo.rebuild_theme_daily(
            target, ingested_at=ingested_at
        )
        await self._repo.commit()
        return ok(
            {
                "trade_date": target.isoformat(),
                "written": written,
                "themes": themes_written,
                "fallback": "ths_reason",
            },
            evidence=f"同花顺涨停原因（zt_reason.tags）兜底；东财题材不可用：{reason}",
            as_of=ingested_at,
        )


class SyncMinuteBars:
    """分钟 K 线（默认 5 分钟）：只给池子里的票取，避免全市场打爆上游。"""

    def __init__(self, port: MinutePort, repo: SyncRepository) -> None:
        self._port = port
        self._repo = repo

    async def execute(
        self,
        codes: Sequence[str],
        *,
        trade_date: date | None = None,
        count: int = 120,
        concurrency: int = 4,
    ) -> ToolResult:
        target = trade_date or trade_date_of(now_cn())
        wanted, dropped = stock_only_codes(codes)
        if dropped:
            logger.info("sync:minute 跳过非个股目标：%s", dropped)
        if not wanted:
            return missing("没有需要采集分钟线的股票（自选里只有指数/涨跌家数等非个股目标）")
        ingested_at = now_utc()
        semaphore = asyncio.Semaphore(max(1, concurrency))
        # 取数并发（上游逐只请求，并发是必要性能），写库在共享 session 上串行：
        # `SqlSyncRepository` 与调用方共用同一个 `AsyncSession`，SQLAlchemy 不允许并发
        # `execute`；单只只有一条 replace，串行化对整轮耗时影响可忽略。
        write_lock = asyncio.Lock()
        written = 0
        failed: list[str] = []
        skipped: list[str] = list(dropped)

        async def _one(code: str) -> None:
            nonlocal written
            async with semaphore:
                try:
                    bars = await self._port.get_minute_bars(code, klt=5, count=count)
                except DataUnavailable:
                    failed.append(code)
                    return
                except InvalidArgument as exc:
                    # 内侧兜底：入口校验与 `stock_only_codes` 之外仍可能有脏代码（调用方直接传
                    # universe）。单条跳过记 WARNING，绝不让异常从 gather 逃出去打断整批采集。
                    skipped.append(code)
                    logger.warning("sync:minute 跳过非法代码 %s：%s", code, exc)
                    return
                bars = [bar for bar in bars if bar.bar_time.astimezone(CN_TZ).date() == target]
                if not bars:
                    failed.append(code)
                    return
                async with write_lock:
                    written += await self._repo.replace_kline_minute(
                        code, target, bars, ingested_at=ingested_at
                    )

        # 写库异常（DB 断连等）时立刻取消兄弟任务并等全部收尾，外层 rollback/close
        # 之后不会再有协程写库（见 `gather_cancel_siblings`）。
        await gather_cancel_siblings([_one(code) for code in wanted])
        await self._repo.commit()
        if written == 0:
            return missing("分钟线全部取数失败（非交易日或上游限流）", as_of=ingested_at)
        fact = {
            "trade_date": target.isoformat(),
            "written": written,
            "failed": len(failed),
            "skipped": len(skipped),
        }
        gap = (
            f"跳过 {len(skipped)} 个非个股/非法代码（{'、'.join(skipped[:5])}）"
            if skipped
            else None
        )
        return ToolResult(
            fact=fact,
            gap=gap,
            evidence=f"分时 5 分钟线；source={current_source() or 'unknown'}",
            as_of=ingested_at,
        )


class SyncSealSnapshot:
    """封单快照：把涨停池按当前时点写进 `seal_snapshot`（时点错了不补）。"""

    def __init__(self, port: MarketSnapshotPort, repo: SyncRepository) -> None:
        self._port = port
        self._repo = repo

    async def execute(
        self, *, slot: str | None = None, trade_date: date | None = None, now: datetime | None = None
    ) -> ToolResult:
        moment = (now or now_cn()).astimezone(CN_TZ)
        target = trade_date or trade_date_of(moment)
        label, slot_time = _resolve_slot(slot, moment)
        if label is None:
            return missing(
                f"当前 {moment:%H:%M} 不在封单快照时点（{', '.join(s for s, _ in SEAL_SLOTS)}）",
                as_of=now_utc(),
            )
        late = moment.time() > _add_minutes(slot_time, SEAL_GRACE_MINUTES)
        try:
            stocks = await self._port.get_zt_pool(target)
        except DataUnavailable as exc:
            return missing(f"涨停池取数失败：{exc}", as_of=now_utc())
        if not stocks:
            return missing("涨停池为空，封单快照未采集", as_of=now_utc())
        ingested_at = now_utc()
        rows = [
            SealRow(
                code=stock.code,
                name=stock.name,
                price=stock.price,
                seal_amount=stock.seal_amount,
                float_cap=stock.float_cap,
                seal_ratio=stock.seal_ratio,
                break_count=stock.break_count,
                first_limit_time=combine_cn(target, stock.first_limit_time)
                if isinstance(stock.first_limit_time, dt_time)
                else stock.first_limit_time,
                board_count=stock.board_count or stock.limit_days,
                ts=moment,
                late=late,
                source="eastmoney",
            )
            for stock in stocks
        ]
        written = await self._repo.replace_seal_snapshot(
            target, label, rows, ingested_at=ingested_at
        )
        await self._repo.commit()
        return ok(
            {
                "trade_date": target.isoformat(),
                "slot": label,
                "written": written,
                "late": late,
            },
            evidence="东财涨停池快照",
            as_of=ingested_at,
        )


def _add_minutes(value: dt_time, minutes: int) -> dt_time:
    total = value.hour * 60 + value.minute + minutes
    return dt_time((total // 60) % 24, total % 60)


def _resolve_slot(slot: str | None, moment: datetime) -> tuple[str | None, dt_time]:
    """把当前时刻对上最近的时点；给了 `slot` 就按名字取（不校验时刻）。"""
    if slot:
        for label, value in SEAL_SLOTS:
            if label == slot:
                return label, value
        return None, dt_time(0, 0)
    for label, value in SEAL_SLOTS:
        if moment.time() >= value and moment.time() <= _add_minutes(value, SEAL_GRACE_MINUTES):
            return label, value
    return None, dt_time(0, 0)


#: 每日外盘日线采集清单（secid, 名）。来源是指数目录，新增标的改目录即可；
#: 别在这手写第二份，否则「目录里有、但永远没数据」会静默发生。
OVERSEAS_SECIDS: tuple[tuple[str, str], ...] = tuple(
    (item.secid, item.name) for item in index_catalog.overseas_defs()
)


class OverseasPort(Protocol):
    async def get_overseas_kline(self, secid: str, *, count: int = ...) -> list: ...


class OverseasBar:
    """外盘一根日线；涨跌幅由 close 自算（不信上游 f58）。"""

    __slots__ = ("amount", "change_pct", "close", "high", "low", "open", "trade_date", "volume")

    def __init__(self, bar, change_pct) -> None:
        self.trade_date = bar.trade_date
        self.open = bar.open
        self.high = bar.high
        self.low = bar.low
        self.close = bar.close
        self.change_pct = change_pct
        self.volume = bar.volume
        self.amount = bar.amount


class SyncOverseasKline:
    """外盘指数日线：9 个 secid，一次补 520 根，按 `(secid, us_date)` 幂等。"""

    def __init__(self, port: OverseasPort, repo: SyncRepository) -> None:
        self._port = port
        self._repo = repo

    async def execute(
        self,
        secids: Sequence[tuple[str, str]] = OVERSEAS_SECIDS,
        *,
        count: int = 520,
        only_due: bool = False,
        now: datetime | None = None,
    ) -> ToolResult:
        """采外盘日线。

        `only_due=True` 时只采「自己市场收盘后还没采过」的标的（调度器按 00:40 /
        05:30 / 14:40 / 16:40 / 09:05 五个时点各跑一次，每个市场只命中自己那一拍）；
        CLI 手动跑默认全量，方便补历史。
        """
        ingested_at = now_utc()
        written: dict[str, int] = {}
        gaps: list[str] = []
        if only_due:
            ingested = await self._repo.overseas_ingested_at()
            secids = index_catalog.due_overseas_secids(
                secids, ingested, now or now_cn()
            )
            if not secids:
                return ok(
                    {"written": {}, "skipped": "各市场收盘后均已采过"},
                    evidence=(
                        "外盘日线按各市场本地收盘采集；"
                        f"source={current_source() or 'unknown'}"
                    ),
                    as_of=ingested_at,
                )
        for secid, _name in secids:
            try:
                bars = await self._port.get_overseas_kline(secid, count=count)
            except DataUnavailable as exc:
                gaps.append(f"{secid}: {exc}")
                continue
            if not bars:
                gaps.append(f"{secid}: 空")
                continue
            rows: list[OverseasBar] = []
            prev_close = None
            for bar in bars:
                if prev_close is not None and prev_close > 0:
                    pct = (bar.close - prev_close) / prev_close
                else:
                    pct = None
                rows.append(OverseasBar(bar, pct))
                prev_close = bar.close
            written[secid] = await self._repo.upsert_overseas_kline(
                secid, rows, ingested_at=ingested_at
            )
        await self._repo.commit()
        if not written:
            return missing("；".join(gaps) or "外盘全部缺失", as_of=ingested_at)
        return ok(
            {"written": written, "gaps": gaps},
            evidence=(
                "外盘指数日线（涨跌幅按 close 自算）；"
                f"source={current_source() or 'unknown'}"
            ),
            as_of=ingested_at,
        )
