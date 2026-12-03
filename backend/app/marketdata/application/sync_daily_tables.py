"""四张「此前没有日更生产者」的表的落库用例（item 115）。

owner 2026-11-23 决定这四张表**接上日更**，而不是登记成已知空表。本模块负责其中三张：
`market_intraday`（盘中情绪快照）、`margin_trade_daily`（两融交易余额日表，原名
`margin_north_daily`，item 148 瘦身改名）、`pool_flow`（板块池内资金流）；
第四张 `overseas_kline` 的用例本来就在 `sync_extras.SyncOverseasKline`，只在 `sync_runner`
里把它接进调度，不在这里重写一遍。

三条与 `sync.py` / `sync_extras.py` 完全一致的口径：
- 拿不到就 `missing` / 如实写 None，**绝不写 0**；
- 写入按主键幂等（同一天重复跑只更新不新增），照 `sector_flow` / `seal` 的写法；
- `asyncio.CancelledError` 一律继续抛：调度器靠它把「进程重启/关闭打断的采集」记成 error
  （11-23 复盘教训：吞掉取消会让 task_run 永远停在 running，看起来像跑完了）。
"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Protocol

from app.marketdata.domain.gap import classify_exception
from app.marketdata.domain.models import (
    MARGIN_YUAN_FLOOR,
    IntradayRow,
    MarginTradeRow,
    PoolFlowRow,
    margin_amounts_look_yuan,
)
from app.marketdata.domain.ports import SyncRepository, TradingCalendarPort
from app.marketdata.domain.source_health import current_source
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import CN_TZ, now_cn, now_utc, trade_date_of

#: ratio 列是 Numeric(7,4)：四位小数（0.0512 = 5.12%），超出这个精度的位数没有意义
_RATIO_QUANT = Decimal("0.0001")
#: Numeric(7,4) 放不下更大的数：|占比| 超过它就存 None（不截断成假值）
_RATIO_LIMIT = Decimal("999.9999")
#: 两融是 T+1 发布：最新一行落后最近交易日 1 个交易日是**正常**，不是缺数
MARGIN_PUBLISH_LAG = 1
#: 两融回补窗口上限：东财 `pageSize` 上限 30，CLI `--margin-days` 也按 1–30 校验
MARGIN_MAX_DAYS = 30


class PoolPort(Protocol):
    """涨跌停池读用例（`container.source_zt_pool` 等源端口，盘中可用、`is_final=false`）。"""

    async def execute(self, trade_date: date | None = None) -> ToolResult: ...


class MarginPort(Protocol):
    """两融汇总（`EastmoneyAdapter.get_margin_trades`）。"""

    async def get_margin_trades(self, days: int = ...) -> list[MarginTradeRow]: ...


class PoolFlowRepositoryPort(Protocol):
    """`pool_flow` 的读侧（同一天已落库的三张表）+ 写侧。"""

    async def pool_codes(self, trade_date: date) -> Mapping[str, Sequence[str]]: ...

    async def sector_members_by_board(self) -> Mapping[str, Sequence[str]]: ...

    async def sector_flow_on(self, trade_date: date) -> Mapping[str, Decimal]: ...

    async def stock_flow_on(self, trade_date: date) -> Mapping[str, Decimal]: ...

    async def replace_pool_flow(
        self,
        trade_date: date,
        rows: Sequence[PoolFlowRow],
        *,
        ingested_at: datetime,
        source: str | None = None,
    ) -> int: ...

    async def commit(self) -> None: ...


def _ratio(numerator: Decimal, denominator: Decimal) -> Decimal | None:
    """比值 → ratio（四位小数）；分母为 0 或超出 Numeric(7,4) 容量的给 None，不编造。"""
    if denominator == 0:
        return None
    value = (numerator / denominator).quantize(_RATIO_QUANT, rounding=ROUND_HALF_UP)
    if abs(value) > _RATIO_LIMIT:
        return None
    return value


class SyncMarketIntraday:
    """盘中情绪快照：三池当下的家数落 `market_intraday`（主键 `trade_date + captured_at`）。

    `captured_at` 按分钟取整：同一分钟内重跑（调度重试 / 手动触发）落到同一个主键上走
    upsert，不会把同一份事实写成两行。

    盘中三池拿到的都是「截至当前」的快照（`is_final=false`），这正是这张表的用途；
    非交易日 / 上游返回的日期不是今天时按 gap 记，不把上一交易日的池子当成今天的。
    """

    def __init__(self, zt: PoolPort, zb: PoolPort, dt: PoolPort, repo: SyncRepository) -> None:
        self._ports = {"zt": zt, "zb": zb, "dt": dt}
        self._repo = repo

    async def execute(
        self, *, trade_date: date | None = None, captured_at: datetime | None = None
    ) -> ToolResult:
        target = trade_date or trade_date_of(now_cn())
        moment = captured_at or now_cn()
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=CN_TZ)
        moment = moment.replace(second=0, microsecond=0)

        counts: dict[str, int | None] = {}
        final: dict[str, bool] = {}
        gaps: list[str] = []
        max_board: int | None = None
        for kind, port in self._ports.items():
            try:
                result = await port.execute(target)
            except asyncio.CancelledError:
                raise  # 取消不吞：调度器要把它记成 error 并中断本轮
            except DataUnavailable as exc:
                gaps.append(f"{kind}: {exc}")
                counts[kind] = None
                continue
            fact = result.fact if isinstance(result.fact, dict) else None
            if not fact:
                gaps.append(f"{kind}: {result.gap or '无数据'}")
                counts[kind] = None
                continue
            day = str(fact.get("trade_date") or "")
            if day and day != target.isoformat():
                gaps.append(f"{kind}: 上游返回 {day}，不是 {target.isoformat()}")
                counts[kind] = None
                continue
            stocks = fact.get("stocks") or []
            counts[kind] = int(fact.get("count") or len(stocks))
            final[kind] = bool(fact.get("is_final"))
            if kind == "zt":
                boards = [
                    int(stock.get("board_count") or 0)
                    for stock in stocks
                    if isinstance(stock, dict)
                ]
                max_board = max(boards) if boards else None

        if all(value is None for value in counts.values()):
            return missing(
                "；".join(gaps) or "三池均无数据",
                evidence="东财 push2ex 三池（盘中口径）",
                as_of=moment,
            )

        zt_count, zb_count, dt_count = counts["zt"], counts["zb"], counts["dt"]
        zb_rate = (
            _ratio(Decimal(zb_count), Decimal(zt_count + zb_count))
            if zt_count is not None and zb_count is not None
            else None
        )
        ingested_at = now_utc()
        row = IntradayRow(
            trade_date=target,
            captured_at=moment,
            zt_count=zt_count,
            zb_count=zb_count,
            dt_count=dt_count,
            zb_rate=zb_rate,
            max_board=max_board,
            payload={"gaps": gaps, "is_final": final, "source": "eastmoney"},
        )
        written = await self._repo.upsert_market_intraday(row, ingested_at=ingested_at)
        await self._repo.commit()
        return ok(
            {
                "trade_date": target.isoformat(),
                "captured_at": moment.isoformat(),
                "zt_count": zt_count,
                "zb_count": zb_count,
                "dt_count": dt_count,
                "zb_rate": None if zb_rate is None else str(zb_rate),
                "max_board": max_board,
                "written": written,
                "gaps": gaps,
                "gap_count": len(gaps),
            },
            evidence="东财 push2ex 三池（盘中口径，is_final=false；炸板率 = 炸板 /（涨停 + 炸板））",
            as_of=moment,
        )


class SyncMarginTrade:
    """两融日表：把上游最近 N 个交易日（默认 5）逐行幂等 upsert（`RPTA_RZRQ_LSHJ`，单位元，T+1 发布）。

    - 幂等：`upsert_margin_trade` 按 `trade_date` 冲突更新，同一天重复跑只更新不新增；
    - **写最近 N 行而不是只写最新一行**：某天 16:25 进程不在/上游晚发，下一轮跑的时候
      窗口内的那一行会自动补上（自愈），不再永久缺口；窗口外的历史回补仍走
      `docs/data-bootstrap.md` 的口径；
    - 逐行单位守卫：某一行金额像「亿元」只跳过那一行并报 gap，不因一行脏数据放弃整批
      （最新一行脏则整体报 gap、不落库——那是本次采集的主结果）；
    - 2026-11 瘦身：北向成交额 / 额度余额 / 两融标的数结构性不可得，这三列已从
      `margin_trade_daily` 删掉，不再以 None 落库，也不写 0；
    - 最新一行仍落后最近交易日时，`lag_trading_days` 会进 task_run 结果；16:30 的数据健康
      守卫（`TABLE_SPECS` 里 `margin_trade_daily`）会把这行标成 stale，两条痕迹互为兜底。
    """

    def __init__(
        self,
        port: MarginPort,
        repo: SyncRepository,
        calendar: TradingCalendarPort | None = None,
    ) -> None:
        self._port = port
        self._repo = repo
        self._calendar = calendar

    async def execute(self, *, trade_date: date | None = None, days: int = 5) -> ToolResult:
        # 用例层也挡一道：CLI 有同样的 1–30 校验，但调度器/其它调用方不经过 CLI。
        # 上限 30 是东财 pageSize 的硬上限，超出会静默拿不全或报错。
        if not 1 <= days <= MARGIN_MAX_DAYS:
            raise InvalidArgument(
                f"两融回补窗口 days 必须在 1–{MARGIN_MAX_DAYS} 之间"
                f"（上游 pageSize 上限 {MARGIN_MAX_DAYS}），收到 {days}"
            )
        target = trade_date or trade_date_of(now_cn())
        try:
            rows = await self._port.get_margin_trades(days=days)
        except asyncio.CancelledError:
            raise
        except DataUnavailable as exc:
            error_type = classify_exception(exc)
            return missing(
                f"两融汇总不可用：{exc}",
                evidence="东财 datacenter RPTA_RZRQ_LSHJ",
                as_of=now_utc(),
                # 结构化类型：AllSourcesUnavailable 的文案含 timeout/502 等源内标记，
                # 不要让文本分类把「全源失败」降级成 warn（见 classify_error 优先级）。
                **({"error_type": error_type} if error_type else {}),
                # 调度器据此不写本周完成标记（日更任务同样「没完成就重试」，语义一致）
                partial=True,
            )
        if not rows:
            return missing(
                "两融汇总为空（上游未发布或接口异常）",
                evidence="东财 datacenter RPTA_RZRQ_LSHJ",
                as_of=now_utc(),
                # 调度器据此不写本周完成标记（日更任务同样「没完成就重试」，语义一致）
                partial=True,
            )
        # 上游偶尔会返回重复 trade_date：先按日期去重（保留最后一条），再按日期升序落库。
        ordered = sorted(
            {row.trade_date: row for row in rows}.values(),
            key=lambda item: item.trade_date,
        )
        latest = ordered[-1]
        # 单位守卫（item 155）：契约是「元」。上游若返回亿元量级（≈2e4），拒写并报 gap，
        # 不把脏数据落库——2026-11-19 的旧 importer 就是没这道守卫，写进 9 行亿元。
        if not margin_amounts_look_yuan(
            latest.margin_balance, latest.margin_finance, latest.margin_securities
        ):
            return missing(
                "两融金额数量级不像契约口径「元」（疑似把亿元写成了元）："
                f"{latest.trade_date} balance={latest.margin_balance} "
                f"finance={latest.margin_finance} securities={latest.margin_securities}；"
                f"元口径单日两融余额应在万亿量级，低于 {MARGIN_YUAN_FLOOR} 一律拒写",
                evidence="东财 datacenter RPTA_RZRQ_LSHJ",
                as_of=now_utc(),
                # 结构化类型：文案带原始金额，`1900500000000.0` 含 "500"、
                # `403000000000` 含 "403"，不能交给文本 marker 先判成 5xx/blocked。
                error_type="unit_mismatch",
                partial=True,
            )
        # 非最新行单独守卫：只跳过脏的那天，其余窗口内正常日期照写（否则一行脏数据
        # 会把本来能自愈的缺口一起拖住）。
        valid: list[MarginTradeRow] = []
        rejected: list[date] = []
        for row in ordered:
            if margin_amounts_look_yuan(
                row.margin_balance, row.margin_finance, row.margin_securities
            ):
                valid.append(row)
            else:
                rejected.append(row.trade_date)
        expected, lag = await self._lag(latest.trade_date, target)
        ingested_at = now_utc()
        written = 0
        for row in valid:
            written += await self._repo.upsert_margin_trade(row, ingested_at=ingested_at)
        await self._repo.commit()
        gap_parts: list[str] = []
        if rejected:
            gap_parts.append(
                f"{len(rejected)} 行金额数量级不像「元」，已跳过："
                + ", ".join(day.isoformat() for day in rejected)
            )
        return ToolResult(
            fact={
                **latest.to_payload(),
                "expected_trade_date": None if expected is None else expected.isoformat(),
                "lag_trading_days": lag,
                "fetched": len(ordered),
                "written": written,
                "written_dates": [row.trade_date.isoformat() for row in valid],
                # 结构化缺口：被单位守卫拒掉的日期。文本 gap 仍然保留（人读），
                # 这里另给机器可读列表，`sync_runner._record_gaps` 会写进缺口 detail。
                "rejected_dates": [day.isoformat() for day in rejected],
                "structural_gaps": (
                    "北向成交额 / 额度余额 / 两融标的数结构性不可得，已从 margin_trade_daily 移除"
                    "（北向净买入 2024-08 起停发、额度余额不再披露、标的数不在该报表内）"
                ),
            },
            gap="；".join(gap_parts) or None,
            evidence=(
                "东财 datacenter RPTA_RZRQ_LSHJ（金额单位元，T+1 发布）；"
                f"source={current_source() or 'eastmoney'}"
            ),
            as_of=ingested_at,
            # 部分日期被单位守卫拒收：结构化类型让 `_record_gaps` 为被拒日期
            # 写 unit_mismatch（warn），而不是从含大额数字的文本里猜。
            extra={"error_type": "unit_mismatch"} if rejected else {},
        )

    async def _lag(self, latest: date, day: date) -> tuple[date | None, int | None]:
        """最新已发布行 相对 最近交易日 的滞后（交易日数）；日历不可用时给 None。"""
        if self._calendar is None:
            return None, None
        try:
            calendar = await self._calendar.get_calendar()
            expected = calendar.latest_on_or_before(day)
            if latest >= expected:
                return expected, 0
            return expected, len(calendar.trading_days_between(latest, expected)) - 1
        except Exception:  # noqa: BLE001 - 日历拿不到只影响 lag 标注，不影响落库
            return None, None


class SyncPoolFlow:
    """池内资金流：按「池子 × 板块」聚合当天已经落库的三张表，写 `pool_flow`。

    口径（`docs/data-model.md` §pool_flow，ratio 不是百分数）：
    - `kind` 是池类型 `zt / zb / dt`；
    - `main_net` 是该板块当天的主力净流入（`sector_flow_daily` 同日同板块）；
    - `zt_main_net` 是该池落到这只板块里的股票主力净流入合计（`stock_flow` 同日逐只相加，
      `zt` 池即「板块内涨停股」）；
    - `share_pct` 是两者之比（ratio），分母为 0 或超出 Numeric(7,4) 容量时给 None。

    一只票同属多个概念板块 → 每个命中的板块各出一行，所以行数会明显多于池子家数。

    为什么从本库派生而不是再打一遍上游：池子（15:05）、个股资金流（15:20）、板块资金流
    （15:40）、板块成分（周更，最近一次已落库）已经在同一个交易日可用，重拉一遍上游要 590 个板块 × 90 天，
    还会把「同一天不同时点」的数据混在一起。这里只在同一个 `trade_date` 内做代数聚合。
    **依赖顺序**：必须排在这四个采集之后（调度器里挂在 16:15）。

    历史重算的注意点：`sector_member` 是**当前**成分快照，回算往日只能近似（成分已变）。
    """

    def __init__(self, repo: PoolFlowRepositoryPort) -> None:
        self._repo = repo

    async def execute(self, *, trade_date: date | None = None) -> ToolResult:
        target = trade_date or trade_date_of(now_cn())
        pools = await self._repo.pool_codes(target)
        pool_sets = {
            kind.upper(): {str(code).strip() for code in codes if str(code).strip()}
            for kind, codes in pools.items()
        }
        empty = [kind for kind, codes in pool_sets.items() if not codes]
        if not any(pool_sets.values()):
            return missing(
                f"{target} 本地没有涨停/炸板/跌停池的票，先跑 pools 采集再算池内资金流",
                evidence="zt_pool / zb_pool / dt_pool（同交易日）",
                as_of=now_utc(),
            )
        members = await self._repo.sector_members_by_board()
        board_flow = await self._repo.sector_flow_on(target)
        stock_flow = await self._repo.stock_flow_on(target)

        rows: list[PoolFlowRow] = []
        for kind, codes in pool_sets.items():
            if not codes:
                continue
            for board_code, board_members in members.items():
                hit = codes.intersection(str(code).strip() for code in board_members)
                if not hit:
                    continue
                nets = [stock_flow[code] for code in hit if code in stock_flow]
                zt_net = sum(nets, Decimal(0)) if nets else None
                main_net = board_flow.get(board_code)
                share = (
                    _ratio(zt_net, main_net)
                    if zt_net is not None and main_net is not None
                    else None
                )
                rows.append(
                    PoolFlowRow(
                        kind=kind.lower(),
                        board_code=board_code,
                        main_net=main_net,
                        zt_main_net=zt_net,
                        share_pct=share,
                    )
                )
        if not rows:
            return missing(
                f"{target} 池子里的票与板块成分没有交集（板块成分未采集？），池内资金流为空",
                evidence="池子 × sector_member（当前成分快照）",
                as_of=now_utc(),
            )
        rows.sort(key=lambda row: (row.kind, row.board_code))
        ingested_at = now_utc()
        # 派生表：池内资金流是本地三张表聚合，不直接来自上游源。
        written = await self._repo.replace_pool_flow(
            target, rows, ingested_at=ingested_at, source="derived"
        )
        await self._repo.commit()
        by_kind: dict[str, int] = {}
        for row in rows:
            by_kind[row.kind] = by_kind.get(row.kind, 0) + 1
        return ok(
            {
                "trade_date": target.isoformat(),
                "rows": written,
                "by_kind": by_kind,
                "boards": len({row.board_code for row in rows}),
                "empty_pools": empty,
                "gap": (
                    "share_pct 在板块主力净流入为 0 或超出 Numeric(7,4) 容量时留空，"
                    "不截断成假值"
                ),
            },
            evidence=(
                "sector_flow_daily.main_net × sector_member × stock_flow × 三池"
                "（同交易日）；source=derived"
            ),
            as_of=ingested_at,
        )
