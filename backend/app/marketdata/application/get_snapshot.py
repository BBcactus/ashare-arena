"""快照类读用例：涨停池 / 龙虎榜 / 板块资金流。

时点规则由 `trading_dates.resolve_trade_date` 统一处理：
- 涨停池 15:05 后才最终，盘中拿到的可能是「截至当前」快照；
- 龙虎榜盘后当晚才陆续发布（通常 19:20 后才稳定），盘前/盘中默认看上一交易日。
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import date, datetime, time
from typing import ClassVar

from app.marketdata.application.lhb_view import enrich_lhb_rows
from app.marketdata.application.sector_flow_local import (
    KINDS as SECTOR_LOCAL_KINDS,
)
from app.marketdata.application.sector_flow_local import (
    SectorLocalReadPort,
    format_reconcile,
    merge_local_flows,
)
from app.marketdata.application.sector_member_quotes import build_member_quote_rows
from app.marketdata.application.trading_dates import resolve_trade_date
from app.marketdata.domain.ports import MarketSnapshotPort, TradingCalendarPort, ZtReasonPort
from app.shared.kernel.errors import DataUnavailable, InvalidArgument, LocalDataMissing
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import (
    DRAGON_TIGER_READY,
    ZT_POOL_READY,
    combine_cn,
    is_locked,
    now_cn,
    snapshot_as_of,
)

LhbDecorator = Callable[[list[dict]], Awaitable[list[dict]]]

# 读库还是回源，evidence 要跟着说清楚；否则 agent 会以为每次都是现场拉的
_FLOW_HISTORY_EVIDENCE = "本地 sector_flow_daily（东财 fflow/daykline 按日沉淀；缺行报 gap）"
_ZT_REASON_EVIDENCE = "本地 zt_reason（同花顺涨停揭秘；当日 15:06 定格后读库，未定格读实时源）"
# item 139：上游板块接口没有涨停/跌停家数，字段保留但恒为 null，别让 agent 以为是 bug
_SECTOR_LIMIT_GAP = (
    "level.limit_up_count / level.limit_down_count 上游不提供：东财 clist/get 只有 "
    "f104/f105/f106 = 上涨/下跌/平盘家数，没有板块涨停/跌停家数；这两个字段固定为 null，"
    "不要用 up_count/down_count 代替。板块涨停家数请用涨停池 × 板块成分股自行统计。"
)

_POOL_META = {
    "zt": ("涨停池", "东财 push2ex getTopicZTPool"),
    "zb": ("炸板池", "东财 push2ex getTopicZBPool"),
    "dt": ("跌停池", "东财 push2ex getTopicDTPool"),
}

_SECTOR_MEMBERS_EVIDENCE = (
    "本地 sector_member + kline_daily（成分每周刷新一次，本周未成功时按交易日补跑；"
    "行情取每只成分股最新一根日线，原价不复权）"
)
_KIND_LABELS = {"industry": "行业", "concept": "概念"}


def _ratio_value(value: object) -> float:
    """seal_ratio 可能是 Decimal / str / None，排序时统一成 float。"""
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _level_date(flow) -> date | None:
    """板块水位（sector_daily）的交易日：库读适配器写在 `level.trade_date` 里。"""
    level = getattr(flow, "level", None)
    if not isinstance(level, dict):
        return None
    raw = level.get("trade_date")
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw))
    except ValueError:
        return None


class _PoolBase:
    """三池共用骨架：时点解析 + gap 上报（跌停池无 fbt，解析器各自处理）。"""

    kind: str = "zt"

    def __init__(
        self,
        port: MarketSnapshotPort,
        calendar: TradingCalendarPort | None = None,
    ) -> None:
        self._port = port
        self._calendar = calendar

    async def _fetch(self, trade_date: date):
        if self.kind == "zt":
            return await self._port.get_zt_pool(trade_date)
        if self.kind == "zb":
            return await self._port.get_zb_pool(trade_date)
        return await self._port.get_dt_pool(trade_date)

    async def execute(
        self, trade_date: date | None = None, *, now: datetime | None = None
    ) -> ToolResult:
        label, source = _POOL_META[self.kind]
        resolved = await resolve_trade_date(
            self._calendar,
            ready_at=ZT_POOL_READY,
            label=label,
            explicit=trade_date,
            now=now,
            intraday=True,
        )
        as_of = snapshot_as_of(resolved.trade_date, ZT_POOL_READY, now=now)
        try:
            stocks = await self._fetch(resolved.trade_date)
        except DataUnavailable as exc:
            return missing(str(exc), evidence=source, as_of=as_of)
        if not stocks:
            return missing(
                f"{resolved.trade_date} {label}为空（非交易日 / 数据源未返回）",
                evidence=source,
                as_of=as_of,
            )
        return ok(
            {
                "trade_date": resolved.trade_date.isoformat(),
                "is_final": resolved.is_final,
                "count": len(stocks),
                "stocks": [stock.to_payload() for stock in stocks],
                "notes": list(resolved.notes),
            },
            evidence=source + "（价格 p 字段 ÷1000；比例字段已转 ratio）",
            as_of=as_of,
        )


class GetZtPool(_PoolBase):
    kind = "zt"


class GetZbPool(_PoolBase):
    kind = "zb"


class GetLimitUpLadder:
    """连板天梯：把涨停池按连续板数聚合（盘后读库时同样适用）。"""

    def __init__(self, pools: GetZtPool, reasons: GetZtReasons | None = None) -> None:
        self._pools = pools
        self._reasons = reasons

    async def execute(
        self, trade_date: date | None = None, *, now: datetime | None = None
    ) -> ToolResult:
        result = await self._pools.execute(trade_date, now=now)
        if result.fact is None:
            return result
        reason_map = await self._reason_map(
            result.fact.get("stocks") or [],
            day=date.fromisoformat(result.fact["trade_date"]),
            now=now,
        )
        buckets: dict[int, list[dict]] = {}
        for stock in result.fact["stocks"]:
            days = int(stock.get("board_count") or 0)
            enriched = dict(stock)
            hit = reason_map.get(stock.get("code") or "")
            if hit is not None:
                enriched["reason"] = hit[0]
                enriched["tags"] = hit[1]
            buckets.setdefault(days, []).append(enriched)
        ladder = [
            {
                "days": days,
                "label": f"{days}板" if days > 0 else "首板待定",
                "count": len(items),
                "stocks": sorted(
                    items,
                    key=lambda item: (-_ratio_value(item.get("seal_ratio")), item.get("code") or ""),
                ),
            }
            for days, items in sorted(buckets.items(), reverse=True)
        ]
        return ToolResult.ok_result(
            {
                "trade_date": result.fact["trade_date"],
                "is_final": result.fact["is_final"],
                "count": result.fact["count"],
                "max_days": max(buckets) if buckets else 0,
                "ladder": ladder,
                "notes": result.fact.get("notes", []),
            },
            evidence=result.evidence,
            as_of=result.as_of,
        )

    async def _reason_map(
        self, stocks: list[dict], *, day: date, now: datetime | None
    ) -> dict[str, tuple[str, list[str]]]:
        """涨停原因按 code 合并进天梯；取不到原因不让整页失败。"""
        if self._reasons is None or not stocks:
            return {}
        try:
            reasons = await self._reasons.execute(day, now=now)
        except Exception:  # noqa: BLE001 - 原因只是增强信息
            return {}
        rows = (reasons.fact or {}).get("stocks") or []
        return {
            str(row.get("code") or ""): (
                str(row.get("reason") or ""),
                list(row.get("tags") or []),
            )
            for row in rows
            if row.get("code")
        }


class GetDtPool(_PoolBase):
    kind = "dt"


class GetSprintPool:
    """强势股池：15:05 后当日榜定格，`is_final=true`。

    上游 `getTopicQSPool` **只认当日**（`date` 必传但不认历史），盘后再打一次拿到的
    仍是「今天这份」；所以真正的口径问题不是「回查历史」，而是「盘后有没有一份能信的
    定格数据」。`sprint-pool` 任务 15:06 落库后，这里 15:05 起一律读库并标 `is_final`。
    """

    def __init__(self, port: MarketSnapshotPort) -> None:
        self._port = port

    async def execute(
        self, trade_date: date | None = None, *, now: datetime | None = None
    ) -> ToolResult:
        as_of = now or now_cn()
        target = trade_date or as_of.date()
        try:
            stocks = await self._port.get_sprint_pool(target)
        except DataUnavailable as exc:
            return missing(str(exc), evidence="东财 push2ex getTopicQSPool", as_of=as_of)
        return ok(
            {
                "trade_date": target.isoformat(),
                # 15:05 之后当日榜不再变；盘中（含盘前）拿到的都是「截至当前」快照
                "is_final": is_locked(target, now=as_of, ready_at=ZT_POOL_READY),
                "count": len(stocks),
                "stocks": [stock.to_payload() for stock in stocks],
                "notes": ["强势股池上游只认当日口径，不能回查历史"],
            },
            evidence="东财 push2ex getTopicQSPool",
            as_of=as_of,
        )


class GetDragonTiger:
    def __init__(
        self,
        port: MarketSnapshotPort,
        calendar: TradingCalendarPort | None = None,
    ) -> None:
        self._port = port
        self._calendar = calendar

    async def execute(
        self, trade_date: date | None = None, *, now: datetime | None = None
    ) -> ToolResult:
        resolved = await resolve_trade_date(
            self._calendar,
            ready_at=DRAGON_TIGER_READY,
            label="龙虎榜",
            explicit=trade_date,
            now=now,
        )
        try:
            rows = await self._port.get_dragon_tiger(resolved.trade_date)
        except DataUnavailable as exc:
            return missing(str(exc), evidence="东财 datacenter 龙虎榜")
        if not rows:
            return missing(
                f"{resolved.trade_date} 龙虎榜为空（盘后尚未发布 / 当日无上榜）",
                evidence="东财 datacenter 龙虎榜",
            )
        source = rows[0].source
        inst_rows = sum(1 for row in rows if row.buy_inst or row.sell_inst)
        notes = list(resolved.notes)
        if source == "db":
            notes.append(
                f"{len(rows)} 只上榜股票中 {inst_rows} 只买/卖五席含机构专用席位"
            )
            gap_fields = [
                (
                    "buy_inst/sell_inst 只含机构专用席位（lhb_seat.seat_type=inst）名称，按名去重、"
                    "保持名次顺序；空数组表示该榜单买/卖五席没有机构专用席位，不是席位缺失。"
                    "游资/营业部席位与完整买卖五席看 /market/dragon-tiger/detail 或 dragon_tiger_get(view=seats)。"
                )
            ]
        else:
            gap_fields = [
                (
                    "实时榜单接口（东财 datacenter 列表）不带席位，buy_inst/sell_inst 恒为空数组；"
                    "采集落库后读库路径才有席位名称，完整席位看 /market/dragon-tiger/detail。"
                )
            ]
        return ok(
            {
                "trade_date": resolved.trade_date.isoformat(),
                "count": len(rows),
                "rows": [row.to_payload() for row in rows],
                "notes": notes,
                "gap_fields": gap_fields,
            },
            evidence=(
                "本地 lhb_record + lhb_seat（东财 datacenter 盘后窗口轮询采集）"
                if source == "db"
                else "东财 datacenter 龙虎榜（盘后当晚陆续发布）"
            ),
            as_of=snapshot_as_of(resolved.trade_date, DRAGON_TIGER_READY, now=now),
        )


class GetSectorFlow:
    """行业 / 概念板块资金流（分页拉全，带涨跌家数与换手）。

    两套口径按时刻切换（`docs/changelog.md` item 170）：
    - **盘中**：本地 Σ成分股（`sector_flow_local` 每 5 分钟一拍的内存快照）覆盖
      `net_inflow` / `change_pct` / `amount`，行上 `source="local"`，fact 里 `source="local"`；
    - **收盘后**：仍读 `sector_flow_daily`（上游 15:40 落库，`source="upstream"`），并把当天
      影子对拍结果放进 `fact.reconcile`（`max_rel_diff` / `mismatched` / 5 天留档），
      既不覆盖上游值也不藏起差异。

    没算出来的板块（sw1/sw2、动态板块、成分缺失）原样保留上游值并在 `level.flow_derived=false`
    标原因——前端与 agent 能逐行分清这一行是谁算的。
    """

    def __init__(
        self,
        port: MarketSnapshotPort,
        *,
        fallback=None,
        local: SectorLocalReadPort | None = None,
        clock: Callable[[], datetime] = now_cn,
    ) -> None:
        self._port = port
        self._fallback = fallback
        self._local = local
        self._clock = clock

    async def execute(self, kind: str = "industry", *, now: datetime | None = None) -> ToolResult:
        degraded: str | None = None
        try:
            flows = await self._port.get_sector_flow(kind)
        except LocalDataMissing as exc:
            # 盘后库内没有这天：换新浪也补不出当天的主力净流入（备用源本来就没这列），
            # 直接报缺口让采集任务补齐，别把「库缺一天」伪装成「降级可用」。
            return missing(str(exc), evidence="sector_flow_daily（本地库）")
        except DataUnavailable as exc:
            if self._fallback is None:
                return missing(str(exc), evidence="东财 push2 clist/get 板块资金流")
            degraded = str(exc)
            try:
                flows = await self._fallback.get_sector_flow(kind)
            except DataUnavailable as fb_exc:
                return missing(
                    f"{exc}；备用源亦失败：{fb_exc}",
                    evidence="东财 push2 clist/get + 新浪 newSinaHy",
                )
        if not flows:
            return missing("板块资金流为空", evidence="东财 push2 clist/get 板块资金流")
        # 合并本地值之前先记住上游来源：后面的「哪天 / 缺没缺」判定仍然按上游口径写
        upstream_source = flows[0].source
        local_snapshot = None
        local_stats = None
        if self._local is not None and kind in SECTOR_LOCAL_KINDS:
            local_snapshot = self._local.live_snapshot(now=now)
            if local_snapshot is not None:
                flows, local_stats = merge_local_flows(
                    flows, local_snapshot, trade_date=local_snapshot.trade_date
                )
        as_of = max((flow.as_of for flow in flows if flow.as_of), default=now_cn())
        if local_snapshot is not None:
            # 本地这一拍比上游日频新：as_of 用快照时点，才不会被前端当成「15:40 的旧值」
            as_of = local_snapshot.as_of
        source = upstream_source
        notes = (
            [f"主源降级：{degraded}", "备用源无主力净流入字段（level.gap=net_inflow_missing）"]
            if degraded
            else []
        )
        money_rows = [flow for flow in flows if not flow.flow_missing]
        gap: str | None = None
        trade_date: str | None = None
        level_trade_date: str | None = None
        stale = False
        if source == "db":
            # 库读路径：资金流与水位可能停在不同的交易日，必须把「哪天」和「缺没缺」写进响应，
            # 否则前端无法区分「资金持平 0」和「今天没采到」（2026-11-23 整页 ¥0 事故）。
            flow_dates = sorted({flow.flow_trade_date for flow in flows if flow.flow_trade_date})
            level_dates = sorted(
                {day for flow in flows if (day := _level_date(flow)) is not None}
            )
            level_trade_date = level_dates[-1].isoformat() if level_dates else None
            if not flow_dates:
                return missing(
                    f"sector_flow_daily 无可用资金流数据（{kind} 板块 {len(flows)} 行全部缺资金流）",
                    evidence="sector_flow_daily（本地库）",
                    as_of=as_of,
                )
            flow_day = flow_dates[-1]
            trade_date = flow_day.isoformat()
            today = now_cn().date()
            stale = flow_day < today
            if stale:
                gap = (
                    f"sector_flow_daily 无 {today} 数据（最新 {flow_day}"
                    + (f"；水位 sector_daily 最新 {level_trade_date}" if level_trade_date else "")
                    + "）"
                )
            if len(money_rows) < len(flows):
                notes.append(
                    f"{len(flows) - len(money_rows)} 个板块在 {flow_day} 无资金流行："
                    "金额字段为 null（不是 0），看 flow_missing"
                )
        null_counts = sum(1 for flow in flows if flow.up_count is None)
        if source == "db":
            if null_counts:
                notes.append(
                    f"{null_counts} 个板块没有涨/跌家数：up_count/down_count 为 null（不是 0），"
                    "sector_daily 该日未采集这两列"
                )
        elif source == "eastmoney":
            if null_counts:
                notes.append(
                    f"{null_counts} 个板块上游没返回 f104/f105：up_count/down_count 为 null（不是 0）"
                )
        else:
            notes.append("备用源不提供涨/跌家数：up_count/down_count 为 null")
        gap_fields = [_SECTOR_LIMIT_GAP]
        if source == "db":
            gap_fields.append(
                "up_count/down_count 读自 sector_daily（item 139 起采集写入）；历史日为 null 表示当时未采集，"
                "不可回填（东财 clist 只给最新快照）"
            )
        if local_snapshot is not None and local_stats is not None:
            notes.append(
                f"盘中本地聚合：{local_stats.derived}/{local_stats.boards} 个板块的资金值由成分股实时求和"
                f"（{local_snapshot.as_of:%H:%M:%S}，成分股覆盖 {local_snapshot.received_codes}/"
                f"{local_snapshot.requested_codes} 只"
                + (f"，{local_snapshot.stale_codes} 只沿用上一拍" if local_snapshot.stale_codes else "")
                + "）；其余板块保留上游值并标 level.flow_derived=false"
            )
        fact_payload = {
            "kind": kind,
            "trade_date": trade_date,
            "level_trade_date": level_trade_date,
            "stale": stale,
            "count": len(flows),
            "missing_count": len(flows) - len(money_rows),
            "sectors": [flow.to_payload() for flow in flows],
            "notes": notes,
            "gap_fields": gap_fields,
            # 契约只加不改：`data_source` 保留原来的 eastmoney/db/sina 口径，
            # `source` 是给前端与 agent 用的二值口径（local 本地聚合 / upstream 上游）
            "data_source": source,
            "source": "local"
            if (local_stats is not None and local_stats.derived)
            else "upstream",
        }
        if local_snapshot is not None and local_stats is not None:
            fact_payload["local"] = {
                **local_snapshot.to_payload(),
                "skipped": local_stats.to_payload()["skipped"],
            }
        if self._local is not None:
            reconcile = format_reconcile(await self._local.recon_rows(days=5))
            if reconcile is not None:
                fact_payload["reconcile"] = reconcile
        return ToolResult(
            fact=fact_payload,
            gap=gap,
            evidence=(
                "东财 push2 clist/get（f62 主力净流入 / f104 上涨家数 / f105 下跌家数；无板块涨停家数）"
                if source == "eastmoney"
                else (
                    "本地 sector_daily + sector_flow_daily（家数取 sector_daily；无板块涨停家数）"
                    if source == "db"
                    else "新浪 newSinaHy 行业板块（降级源；无涨跌家数）"
                )
            )
            + (
                "；盘中资金值来自本地 Σ成分股（东财 ulist f62/f6/f3，5 分钟一拍）"
                if local_stats is not None and local_stats.derived
                else ""
            ),
            as_of=as_of,
        )


class GetSectorMembers:
    """板块成分股 + 每只成分股最新一根日线（只读库，不打上游）。

    成分关系来自 `sector_member`（每周刷新一次，本周未成功时按交易日补跑；整板先删后插）；行情来自
    `kline_daily`，一次 `LEFT JOIN LATERAL` 查询取全板块，避免 N+1。**盘中调用
    拿到的也是最近一根日线（通常是上一交易日收盘），不是实时价**；要实时值用行情接口。
    「最新」是**每只股票各自的最后一根日线**，不是全市场同一交易日：停牌股会停在
    停牌前那天，`kline-daily` 尚未采到的股票也会更早（roadmap #9）。每行带
    `trade_date` 与 `stale`，缺行情给 `null` 不填 0。`turnover_pct` 由仓储用
    `domain/turnover.py` 的 `turnover_rate`（当日成交量 ÷ 最新流通股本）算好；
    缺流通股本或当日无成交时为 `null`，计入 `turnover_missing_count`。

    `kind` 只做**校验**不做筛选：板块代码（BKxxxx）本身唯一，行业/概念的区别在上游
    同一条 `clist/get b:BKxxxx` 上体现不出来；但 agent 常拿错名称对应的代码，
    给了 kind 就拿 `sector_meta` 对一下，对不上直接报错，好过返回另一个板块的成分股。
    """

    #: 成分股接口不提供、但打板/选股常要的字段：说清「没有」与「去哪拿」。
    GAP_FIELDS: ClassVar[dict[str, str]] = {
        "seal_amount": "封单额/封单比不在成分股接口：用 pool_get(kind=zt) 或 seal_snapshot_get",
        "board_count": "连板数不在成分股接口：用 pool_get(kind=zt) / limit_up_ladder_get",
        "first_limit_time": "首次/最后封板时间只在 pool_get(kind=zt) 与 zt_reasons_get",
        "float_cap": "流通市值不在成分股接口：用 stock_get",
        "weight": "成分权重不在本接口：用 /market/sector/{code}/profile（本地 sector_member.weight）",
        "turnover_pct": (
            "换手率 = 当日成交量 / 最新流通股本（item 172，比例口径，0.0512 = 5.12%）；"
            "缺流通股本或当日无成交时为 null 并计入 turnover_missing_count，不要当 0"
        ),
    }

    def __init__(
        self,
        repo_scope: Callable[[], AbstractAsyncContextManager[object]],
    ) -> None:
        self._repo = repo_scope

    async def execute(self, sector_code: str, *, kind: str | None = None) -> ToolResult:
        code = (sector_code or "").strip().upper()
        if not code:
            raise InvalidArgument("sector_code 不能为空")
        if kind is not None and kind not in ("industry", "concept"):
            raise InvalidArgument(f"kind 只能是 industry/concept，收到 {kind!r}")
        notes: list[str] = []
        # 本地分类顺手带出去：既是 kind 校验的依据，也省掉 agent 再查一次板块名
        async with self._repo() as repo:
            meta = await repo.sector_meta_row(code)  # type: ignore[attr-defined]
            if kind is not None:
                if meta and meta.get("kind") and meta["kind"] != kind:
                    raise InvalidArgument(
                        f"{code} 是{_KIND_LABELS.get(meta['kind'], meta['kind'])}板块"
                        f"（kind={meta['kind']}），不是 {kind}",
                        code="invalid_argument.sector_kind_mismatch",
                    )
                if meta is None:
                    notes.append(f"本地 sector_meta 没有 {code}，kind 未校验")
            rows = await repo.sector_member_rows(code)  # type: ignore[attr-defined]
        if not rows:
            return missing(
                "sector_members.empty",
                evidence=_SECTOR_MEMBERS_EVIDENCE,
                notes=[f"本地 sector_member 没有 {code} 的成分股（成分每周刷新一次，16:00 时点，本周未成功时补跑）"],
            )
        quotes = build_member_quote_rows(rows)
        fact: dict = {
            "sector_code": code,
            "count": len(quotes["members"]),
            **quotes,
            "gap_fields": dict(self.GAP_FIELDS),
        }
        if meta:
            fact["sector_name"] = meta.get("board_name")
            fact["kind"] = meta.get("kind") or kind
        elif kind:
            fact["kind"] = kind
        if quotes["missing_quote_count"] or quotes["stale_count"]:
            notes.append(
                f"成分股行情取每只最新一根日线：{quotes['missing_quote_count']} 只无日线"
                f"（price=null），{quotes['stale_count']} 只最后一根早于 {quotes['trade_date']}"
                "（可能是停牌，也可能是日线尚未采到，不能据此断停牌）"
            )
        if quotes["turnover_missing_count"]:
            notes.append(
                f"{quotes['turnover_missing_count']} 只成分股没有换手率（缺流通股本或当日无成交，"
                "turnover_pct=null）"
            )
        latest = quotes["trade_date"]
        return ok(
            fact,
            evidence=_SECTOR_MEMBERS_EVIDENCE,
            as_of=combine_cn(date.fromisoformat(latest), time(15, 0)) if latest else None,
            notes=notes,
        )


class GetSectorFlowHistory:
    """板块资金流历史：历史日是终值，读 `sector_flow_daily`（15:40 采集），库空报缺口不回源。"""

    def __init__(self, port: MarketSnapshotPort) -> None:
        self._port = port

    async def execute(self, sector_code: str, days: int = 90) -> ToolResult:
        try:
            points = await self._port.get_sector_flow_history(sector_code, days)
        except DataUnavailable as exc:
            return missing(str(exc), evidence=_FLOW_HISTORY_EVIDENCE)
        if not points:
            return missing(f"{sector_code} 无资金流历史", evidence=_FLOW_HISTORY_EVIDENCE)
        return ok(
            {
                "sector_code": sector_code.upper(),
                "count": len(points),
                "points": [p.to_payload() for p in points],
            },
            evidence=_FLOW_HISTORY_EVIDENCE,
            # 读库时数据时点是最后一根日线（15:00 定格），不是「现在」
            as_of=(
                combine_cn(points[-1].trade_date, time(15, 0))
                if points[-1].source == "db"
                else now_cn()
            ),
        )


class GetZtReasons:
    """涨停原因（同花顺涨停揭秘），时点口径与涨停池一致（15:05 后最终）。"""

    def __init__(
        self,
        port: ZtReasonPort,
        calendar: TradingCalendarPort | None = None,
    ) -> None:
        self._port = port
        self._calendar = calendar

    async def execute(
        self, trade_date: date | None = None, *, now: datetime | None = None
    ) -> ToolResult:
        resolved = await resolve_trade_date(
            self._calendar,
            ready_at=ZT_POOL_READY,
            label="涨停原因",
            explicit=trade_date,
            now=now,
        )
        as_of = snapshot_as_of(resolved.trade_date, ZT_POOL_READY, now=now)
        try:
            rows = await self._port.get_zt_reasons(resolved.trade_date)
        except DataUnavailable as exc:
            return missing(str(exc), evidence=_ZT_REASON_EVIDENCE, as_of=as_of)
        return ok(
            {
                "trade_date": resolved.trade_date.isoformat(),
                "is_final": resolved.is_final,
                "count": len(rows),
                "stocks": [row.to_payload() for row in rows],
                "notes": [],
            },
            evidence=_ZT_REASON_EVIDENCE,
            as_of=as_of,
        )


class GetLhbDetail:
    """龙虎榜明细 + 买卖前五席位（机构/北向已标注 seat_type）。"""

    def __init__(
        self,
        port: MarketSnapshotPort,
        calendar: TradingCalendarPort | None = None,
        decorator: LhbDecorator | None = None,
    ) -> None:
        self._port = port
        self._calendar = calendar
        self._decorator = decorator

    async def execute(
        self, trade_date: date | None = None, *, now: datetime | None = None
    ) -> ToolResult:
        resolved = await resolve_trade_date(
            self._calendar,
            ready_at=DRAGON_TIGER_READY,
            label="龙虎榜",
            explicit=trade_date,
            now=now,
        )
        as_of = snapshot_as_of(resolved.trade_date, DRAGON_TIGER_READY, now=now)
        try:
            details = await self._port.get_lhb_detail(resolved.trade_date)
        except DataUnavailable as exc:
            return missing(str(exc), evidence="东财 datacenter 龙虎榜 3 报表", as_of=as_of)
        if not details:
            return missing(
                f"{resolved.trade_date} 龙虎榜为空（未公布 / 无上榜股）",
                evidence="东财 datacenter 龙虎榜 3 报表",
                as_of=as_of,
            )
        # P15：分类行过滤 + 纯派生（四净额/净占比/买一卖一）不依赖外部 I/O，先做；
        # 之后任何画像装饰（alias/grade/tags、活跃席位集合）失败都回退到这份已过滤、
        # 已派生的 rows——不把含分类行、无派生列的原始 payload 漏给调用方。
        # 纯派生刻意放在 try 之外：它是本地确定性计算，出错说明代码或数据契约坏了，
        # 必须让请求失败暴露问题，不能像画像装饰那样静默降级回原始 payload。
        rows = enrich_lhb_rows([detail.to_payload() for detail in details])
        notes = list(resolved.notes)
        if self._decorator is not None:
            try:
                rows = await self._decorator(rows)
            except Exception as exc:  # noqa: BLE001 - 画像装饰失败降级，纯派生行仍可用
                notes.append(f"席位画像装饰失败：{exc}（alias/grade/tags 与 active_net 缺省）")
        return ok(
            {
                "trade_date": resolved.trade_date.isoformat(),
                "is_final": resolved.is_final,
                "count": len(details),
                "stocks": rows,
                "notes": notes,
            },
            evidence=(
                "东财 datacenter RPT_DAILYBILLBOARD_DETAILSNEW + "
                "RPT_BILLBOARD_DAILYDETAILSBUY/SELL（席位前五）"
            ),
            as_of=as_of,
        )
