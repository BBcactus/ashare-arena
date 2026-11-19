"""个股级与盘面级附加数据的落库用例（迁移自龙头战法）。

覆盖：盘面情绪日表、个股资金流、个股题材标签、分钟 K 线、封单快照。
口径与 `sync.py` 一致：拿不到就 `missing`，绝不写 0；写入按主键幂等。
"""
from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import date, datetime
from datetime import time as dt_time
from typing import Protocol

from app.marketdata.application.emotion import GetEmotion
from app.marketdata.domain.models import (
    DtStock,
    MinuteBar,
    SealRow,
    SprintStock,
    StockFlowRow,
    StockThemeRow,
    ZbStock,
    ZtStock,
)
from app.marketdata.domain.ports import (
    MarketSnapshotPort,
    SyncRepository,
)
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import CN_TZ, combine_cn, now_cn, now_utc, trade_date_of

# 封单快照的四个时点（与龙头战法一致：10:00 / 11:00 / 14:30 / 15:00）
SEAL_SLOTS: tuple[tuple[str, dt_time], ...] = (
    ("10:00", dt_time(10, 0)),
    ("11:00", dt_time(11, 0)),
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


class MinutePort(Protocol):
    async def get_minute_bars(
        self, code: str, *, klt: int = ..., count: int = ...
    ) -> list[MinuteBar]: ...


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
        written = await self._repo.upsert_emotion(board, ingested_at=ingested_at)
        await self._repo.commit()
        return ok(
            {
                "trade_date": board.trade_date.isoformat(),
                "sentiment": board.sentiment,
                "written": written,
            },
            evidence="三池全量 + 前一日 emotion_daily 环比",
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
        wanted = [code for code in dict.fromkeys(str(c).strip() for c in codes) if code]
        if not wanted:
            return missing("没有需要采集资金流的股票")
        ingested_at = now_utc()
        try:
            rows = await self._port.get_stock_flows(wanted)
        except DataUnavailable as exc:
            return missing(f"资金流取数失败：{exc}", as_of=ingested_at)
        if not rows:
            return missing("资金流返回空（非交易日或上游限流）", as_of=ingested_at)
        written = await self._repo.upsert_stock_flows(
            target, list(rows.values()), ingested_at=ingested_at
        )
        await self._repo.commit()
        return ok(
            {
                "trade_date": target.isoformat(),
                "requested": len(wanted),
                "written": written,
                "missing": [code for code in wanted if code not in rows][:20],
            },
            evidence="东财 ulist.np/get（f62/f184/f66/f69/f72/f75/f84/f87）",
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
        wanted = [code for code in dict.fromkeys(str(c).strip() for c in codes) if code]
        if not wanted:
            return missing("没有需要采集题材的股票")
        ingested_at = now_utc()
        rows = await self._port.get_stock_themes(wanted, concurrency=concurrency)
        if not rows:
            return missing("题材标签全部取数失败", as_of=ingested_at)
        written = await self._repo.upsert_stock_themes(
            target, list(rows.values()), ingested_at=ingested_at
        )
        board_rows = build_theme_daily(rows.values())
        themes_written = await self._repo.replace_theme_daily(
            target, board_rows, ingested_at=ingested_at
        )
        await self._repo.commit()
        return ok(
            {
                "trade_date": target.isoformat(),
                "written": written,
                "themes": themes_written,
                "missing": len(wanted) - len(rows),
            },
            evidence="东财 stock/get（f57/f58/f100/f128/f129）",
            as_of=ingested_at,
        )


def build_theme_daily(rows: Sequence[StockThemeRow]) -> list:
    """按题材聚合当日涨停归属：只保留至少出现一次的题材。"""
    from app.marketdata.domain.models import ThemeDailyRow

    counts: dict[str, list[str]] = {}
    for row in rows:
        for theme in row.themes:
            counts.setdefault(theme, []).append(row.code)
    return [
        ThemeDailyRow(theme=theme, zt_count=len(codes), board_sum=len(codes), codes=tuple(codes))
        for theme, codes in sorted(counts.items(), key=lambda item: (-len(item[1]), item[0]))
    ]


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
        wanted = [code for code in dict.fromkeys(str(c).strip() for c in codes) if code]
        if not wanted:
            return missing("没有需要采集分钟线的股票")
        ingested_at = now_utc()
        semaphore = asyncio.Semaphore(max(1, concurrency))
        written = 0
        failed: list[str] = []

        async def _one(code: str) -> None:
            nonlocal written
            async with semaphore:
                try:
                    bars = await self._port.get_minute_bars(code, klt=5, count=count)
                except DataUnavailable:
                    failed.append(code)
                    return
                bars = [bar for bar in bars if bar.bar_time.astimezone(CN_TZ).date() == target]
                if not bars:
                    failed.append(code)
                    return
                written += await self._repo.replace_kline_minute(
                    code, target, bars, ingested_at=ingested_at
                )

        await asyncio.gather(*(_one(code) for code in wanted))
        await self._repo.commit()
        if written == 0:
            return missing("分钟线全部取数失败（非交易日或上游限流）", as_of=ingested_at)
        return ok(
            {
                "trade_date": target.isoformat(),
                "written": written,
                "failed": len(failed),
            },
            evidence="东财 kline/get klt=5",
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


OVERSEAS_SECIDS: tuple[tuple[str, str], ...] = (
    ("100.DJIA", "道琼斯"),
    ("100.NDX", "纳斯达克"),
    ("100.SPX", "标普500"),
    ("100.HSI", "恒生指数"),
    ("100.N225", "日经225"),
    ("100.KS11", "韩国KOSPI"),
    ("100.GDAXI", "德国DAX"),
    ("100.UDI", "美元指数"),
    ("101.GC00Y", "COMEX黄金"),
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
        self, secids: Sequence[tuple[str, str]] = OVERSEAS_SECIDS, *, count: int = 520
    ) -> ToolResult:
        ingested_at = now_utc()
        written: dict[str, int] = {}
        gaps: list[str] = []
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
            evidence="东财 push2his kline/get（外盘 secid），涨跌幅按 close 自算",
            as_of=ingested_at,
        )
