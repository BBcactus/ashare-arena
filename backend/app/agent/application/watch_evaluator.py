"""watch 评估用例：读观察池 → 对当前行情判定 → 命中投事件唤醒 owner。

分工（`docs/agent-cycle-and-arena.md` §三、`docs/event-catalog.md`）：
- **数字归工具，判断归 agent**：判定规则在 `domain/watch.py`（自定义阈值优先，
  空条件退回客观涨跌停；事件条件按需取量比 / 涨停池 / 炸板池 / 封单快照），
  这里负责取数、投事件、写自过期；
- **事件定向**：payload 带 `target_agent_id`，只唤醒 watch 的 owner，不惊动其他 agent；
- **防自激**：同一 watch + 同一方向每天只投一次（`dedupe_key`），过期行情（as_of
  超过 `MAX_QUOTE_AGE_SECONDS`）不当事实使用，只记 gap；
- **只发一次**：`on_trigger="once"` 的 watch 首次命中后把 `expires_at` 置为本次评估
  时刻（命中即自过期），下一轮直接跳过——与 `dedupe_key` 同处一个事务，不会「发了没标」。
- **M3 行情流条件**：条件里用到流指标（`ret_30s` 等）的 watch 才走 `WatchStreamPort`
  （3s ring + 订阅租约），按 `watch_item_id` 逐条组装快照（不同 agent 的租约互不串用）；
  命中仍发同一条 `market.watch_hit`，但去重键带信号桶（`stream:{kinds}:{bucket}`），
  冷却期过后同一条件可再次命中——普通 watch 的「每事件每日一次」语义不变。

两类来源都评估：`source=agent` 是 agent 自己的观察池；`source=user` 是用户在自选页
建的提醒（阈值由用户给，agent 只负责把它当事实转成事件、定向唤醒自己）——
用户建了提醒却永远收不到，比多叫醒一次更糟。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from app.agent.domain.models import WatchItem, WatchOnTrigger
from app.agent.domain.ports import (
    AgentRepositoryPort,
    WatchBreadthPort,
    WatchIndexPort,
    WatchPoolPort,
    WatchQuotePort,
    WatchSealPort,
    WatchSectorPort,
    WatchStockFactsPort,
    WatchStreamPort,
    WatchVolumeRatioPort,
)
from app.agent.domain.watch import (
    POOL_EVENTS,
    SEAL_EVENTS,
    STOCK_FACT_EVENTS,
    WatchEvent,
    WatchHit,
    WatchPoolState,
    WatchQuote,
    WatchSealPoint,
    WatchSectorSnapshot,
    WatchStreamSnapshot,
    WatchSubject,
    WatchTargetKind,
    apply_stream_snapshot,
    condition_events,
    condition_metrics,
    evaluate_subject,
    evaluate_subjects,
    fund_turn_positive,
    is_expired,
    ladder_break,
    pool_events,
    reclaim_ma5,
    seal_ratio_drop,
    stream_condition_metrics,
    watch_target_kind,
)
from app.marketdata.domain.quote_stream_signals import (
    cooldown_bucket,
    required_signal_kinds,
)
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.catalog import severity_of
from app.shared.events.domain.models import NewEvent
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.errors import DomainError
from app.shared.kernel.time import (
    is_continuous_trading,
    now_cn,
    to_beijing_iso,
    to_cn,
    trade_date_of,
)

#: 命中事件（`docs/event-catalog.md` market 段）
WATCH_HIT_EVENT = "market.watch_hit"
#: 单批行情上限（与 `GetQuotes` 的批量上限一致，避免一次打爆数据源）
MAX_QUOTE_BATCH = 50
#: 行情年龄上限：超过说明不是「当前」事实，不能拿它判定涨跌停
MAX_QUOTE_AGE_SECONDS = 300.0


@dataclass(slots=True)
class WatchEvaluationResult:
    """一轮评估的账：评估了多少、命中多少、哪些行情拿不到。"""

    ran: bool = False
    skipped: str = ""
    expired: int = 0
    evaluated: int = 0
    hits: int = 0
    published: int = 0
    gaps: list[str] = field(default_factory=list)
    as_of: datetime | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "ran": self.ran,
            "skipped": self.skipped or None,
            "expired": self.expired,
            "evaluated": self.evaluated,
            "hits": self.hits,
            "published": self.published,
            "gaps": list(self.gaps),
            "as_of": to_beijing_iso(self.as_of) if self.as_of else None,
        }


@dataclass(slots=True)
class EvaluateWatches:
    """一轮 watch 评估：只在连续竞价时段跑，命中发 `market.watch_hit`。"""

    repo: AgentRepositoryPort
    quotes: WatchQuotePort
    events: EventStorePort
    #: 指数 / 广度端口可选：未装配时对应目标记 gap，不影响个股 watch（旧部署兼容）
    indexes: WatchIndexPort | None = None
    breadth: WatchBreadthPort | None = None
    #: 事件 / 量比条件端口可选：只有配置了对应条件的代码才会取数；未装配记 gap
    volume_ratios: WatchVolumeRatioPort | None = None
    pools: WatchPoolPort | None = None
    seals: WatchSealPort | None = None
    #: 本地事实（MA5 / 昨日连板）与板块快照（板块资金转正）端口可选
    stock_facts: WatchStockFactsPort | None = None
    sectors: WatchSectorPort | None = None
    #: M3 行情流信号端口可选：只有条件用了流指标的 watch 才会调用；未装配记 gap
    streams: WatchStreamPort | None = None
    #: 流条件命中的冷却桶宽度（与 marketdata `quote_stream_signal_cooldown_seconds` 同值）
    stream_cooldown_seconds: int = 60

    async def execute(
        self, *, now: datetime | None = None, force: bool = False
    ) -> WatchEvaluationResult:
        """跑一轮 watch 评估。

        `force=True` 只用于人工强制评估，**跳过连续竞价与交易日两道检查**。
        """
        as_of = now or now_cn()
        result = WatchEvaluationResult(as_of=as_of)
        if not force and (
            not is_continuous_trading(as_of)
            or not is_trading_day(trade_date_of(as_of))
        ):
            result.skipped = "非交易日或非连续竞价时段，watch 不评估"
            return result

        result.ran = True
        items = await self.repo.list_all_watch_items()
        # 已过期的 watch（含 `once` 命中后自过期的）不再评估，也不占行情批次
        active = [item for item in items if not is_expired(item, as_of)]
        result.expired = len(items) - len(active)
        result.evaluated = len(active)
        if not active:
            return result

        # 三类目标各走各的数据源：个股批量报价、指数一次快照、广度一拍全市场
        stock_items: list[WatchItem] = []
        index_items: list[WatchItem] = []
        breadth_items: list[WatchItem] = []
        sector_items: list[WatchItem] = []
        for item in active:
            kind = watch_target_kind(item.code)
            if kind is WatchTargetKind.INDEX:
                index_items.append(item)
            elif kind is WatchTargetKind.BREADTH:
                breadth_items.append(item)
            elif kind is WatchTargetKind.SECTOR:
                sector_items.append(item)
            else:
                stock_items.append(item)

        quote_map = await self._quotes(
            sorted({item.code for item in stock_items}), as_of, result.gaps
        )
        index_map = await self._indexes(index_items, as_of, result.gaps)
        breadth_map = await self._breadth(breadth_items, as_of, result.gaps)

        # 量比 / 事件状态只对「有行情的代码 + 配置了对应条件」的 watch 取数
        quoted = set(quote_map)
        ratio_codes = sorted(
            {
                item.code
                for item in stock_items
                if item.code in quoted and "volume_ratio" in condition_metrics(item)
            }
        )
        pool_codes = sorted(
            {
                item.code
                for item in stock_items
                if item.code in quoted and condition_events(item) & POOL_EVENTS
            }
        )
        seal_codes = sorted(
            {
                item.code
                for item in stock_items
                if item.code in quoted and condition_events(item) & SEAL_EVENTS
            }
        )
        ratios = await self._volume_ratios(ratio_codes, result.gaps)
        pool_states, zt_pool_available = await self._pools(
            pool_codes, as_of, result.gaps
        )
        seal_points = await self._seals(seal_codes, as_of, result.gaps)
        ma_codes = sorted(
            {
                item.code
                for item in stock_items
                if item.code in quoted
                and WatchEvent.RECLAIM_MA5 in condition_events(item)
            }
        )
        ladder_codes = sorted(
            {
                item.code
                for item in stock_items
                if item.code in quoted
                and WatchEvent.LADDER_BREAK in condition_events(item)
            }
        )
        ma_closes = await self._ma_closes(ma_codes, as_of, result.gaps)
        prev_limit_days = await self._prev_limit_days(
            ladder_codes, as_of, result.gaps
        )
        stock_subjects = self._stock_subjects(
            stock_items,
            quote_map,
            ratios,
            pool_states,
            seal_points,
            as_of,
            ma_closes=ma_closes,
            prev_limit_days=prev_limit_days,
            zt_pool_available=zt_pool_available,
        )
        sector_codes = sorted({item.code for item in sector_items})
        sector_map = await self._sector_snapshots(sector_codes, as_of, result.gaps)
        sector_subjects = self._sector_subjects(sector_map, as_of)
        # M3：只有条件里用到流指标的 watch 才查行情流；按 item 组装，租约按 agent 隔离
        stream_items = {
            item.id: item for item in stock_items if stream_condition_metrics(item)
        }
        stream_snapshots = self._stream_snapshots(stream_items, as_of, result.gaps)
        plain_stock_items = [item for item in stock_items if item.id not in stream_items]
        hits = (
            evaluate_subjects(plain_stock_items, stock_subjects, at=as_of)
            + self._evaluate_stream_items(
                list(stream_items.values()),
                stock_subjects,
                quote_map,
                pool_states,
                seal_points,
                stream_snapshots,
                as_of,
                ma_closes=ma_closes,
                prev_limit_days=prev_limit_days,
                zt_pool_available=zt_pool_available,
            )
            + evaluate_subjects(index_items, index_map, at=as_of)
            + evaluate_subjects(breadth_items, breadth_map, at=as_of)
            + evaluate_subjects(sector_items, sector_subjects, at=as_of)
        )
        result.hits = len(hits)
        if not hits:
            result.gaps = list(dict.fromkeys(result.gaps))
            return result

        by_id = {item.id: item for item in active}
        day = trade_date_of(as_of).isoformat()
        publisher = PublishEvent(self.events)
        for hit in hits:
            fired = by_id.get(hit.watch_item_id)
            snapshot = stream_snapshots.get(hit.watch_item_id)
            stream_metrics = (
                stream_condition_metrics(fired)
                if fired is not None and snapshot is not None
                else ()
            )
            dedupe_key = (
                f"watch_hit:{hit.agent_id}:{hit.watch_item_id}:"
                f"{hit.code}:{day}:{hit.trigger.value}"
            )
            if stream_metrics:
                kinds = ",".join(sorted(required_signal_kinds(stream_metrics)))
                bucket = cooldown_bucket(as_of, self.stream_cooldown_seconds)
                dedupe_key = f"{dedupe_key}:stream:{kinds}:{bucket}"
            payload: dict[str, Any] = {
                "watch_item_id": hit.watch_item_id,
                "agent_id": hit.agent_id,
                # 定向：只唤醒 watch 的 owner（security.md 防越权/防刷屏）
                "target_agent_id": hit.agent_id,
                "code": hit.code,
                "name": hit.name,
                # 目标类型：agent 一眼分清是个股、指数还是全市场涨跌家数
                "subject_kind": hit.kind.value,
                "trigger": hit.trigger.value,
                # 本次命中的全部事件（纯阈值/涨跌停为空数组）
                "events": sorted(event.value for event in hit.events),
                "price": str(hit.price) if hit.price is not None else None,
                "change_pct": (
                    str(hit.change_pct) if hit.change_pct is not None else None
                ),
                # 命中指标快照（广度目标带家数；流指标也在这里），不用 agent 再查一次
                "metrics": {
                    name: str(value) for name, value in hit.metrics.items()
                },
                # 条件快照：事件要能自解释「凭什么算异动」，不能只留一个 trigger
                "conditions": list(fired.conditions) if fired else [],
                "as_of": to_beijing_iso(hit.as_of),
                "triggered_at": to_beijing_iso(as_of),
            }
            if stream_metrics and snapshot is not None:
                payload["stream"] = snapshot.payload()
                payload["source"] = snapshot.source
                payload["gaps"] = list(snapshot.gaps)
            receipt = await publisher.execute(
                NewEvent(
                    type=WATCH_HIT_EVENT,
                    subject_type="watch_item",
                    subject_id=str(hit.watch_item_id),
                    payload=payload,
                    dedupe_key=dedupe_key,
                    origin="rule",
                    severity=severity_of(WATCH_HIT_EVENT),
                    as_of=hit.as_of,
                ),
                commit=False,
            )
            if receipt.created:
                result.published += 1
            elif stream_metrics:
                # 命中但被冷却桶去重（或同键已有事件）：可观测跳过原因
                result.gaps.append(f"watch.stream:{hit.code}:cooldown")
            if fired is not None and fired.on_trigger is WatchOnTrigger.ONCE:
                # 命中即自过期；写与事件同一事务（`events.commit()`）落库
                await self.repo.mark_watch_fired(hit.watch_item_id, as_of)
        await self.events.commit()
        result.gaps = list(dict.fromkeys(result.gaps))
        return result

    def _stream_snapshots(
        self,
        stream_items: dict[int, WatchItem],
        as_of: datetime,
        gaps: list[str],
    ) -> dict[int, WatchStreamSnapshot]:
        """按 watch 条目取行情流快照；未装配 / 失败记 gap，不补 0。"""
        if not stream_items:
            return {}
        if self.streams is None:
            gaps.append("watch.stream:unavailable")
            return {}
        snapshots: dict[int, WatchStreamSnapshot] = {}
        for item_id, item in stream_items.items():
            try:
                snapshot = self.streams.snapshot(
                    item.code,
                    at=as_of,
                    agent_id=item.agent_id,
                    watch_item_id=item.id,
                    metrics=stream_condition_metrics(item),
                )
            except DomainError as exc:
                gaps.append(f"watch.stream:{exc.code}")
                continue
            snapshots[item_id] = snapshot
            gaps.extend(snapshot.gaps)
        return snapshots

    def _evaluate_stream_items(
        self,
        items: list[WatchItem],
        stock_subjects: dict[str, WatchSubject],
        quote_map: dict[str, WatchQuote],
        pool_states: dict[str, WatchPoolState],
        seal_points: dict[str, list[WatchSealPoint]],
        snapshots: dict[int, WatchStreamSnapshot],
        as_of: datetime,
        *,
        ma_closes: dict[str, tuple[Decimal, ...]] | None = None,
        prev_limit_days: dict[str, int] | None = None,
        zt_pool_available: bool = True,
    ) -> list[WatchHit]:
        """流条件条目逐条组装快照（不同 agent 的租约 / 状态不串用）。"""
        hits: list[WatchHit] = []
        for item in items:
            code = item.code
            quote = quote_map.get(code)
            name = item.name or (quote.name if quote is not None else "")
            base = stock_subjects.get(code)
            if base is None:
                events: set[WatchEvent] = set()
                state = pool_states.get(code)
                if state is not None:
                    events.update(pool_events(state))
                if seal_ratio_drop(seal_points.get(code, ()), at=as_of):
                    events.add(WatchEvent.SEAL_RATIO_DROP)
                events.update(
                    _local_events(
                        code,
                        quote,
                        state,
                        as_of,
                        ma_closes or {},
                        prev_limit_days or {},
                        zt_pool_available,
                    )
                )
            else:
                events = set(base.events)
            subject = apply_stream_snapshot(
                base,
                snapshots.get(item.id),
                code=code,
                name=name,
                at=as_of,
                events=frozenset(events),
            )
            if subject is None:
                continue
            hit = evaluate_subject(item, subject, at=as_of)
            if hit is not None:
                hits.append(hit)
        return hits

    def _stock_subjects(
        self,
        items: list[WatchItem],
        quote_map: dict[str, WatchQuote],
        ratios: dict[str, Decimal],
        pool_states: dict[str, WatchPoolState],
        seal_points: dict[str, list[WatchSealPoint]],
        as_of: datetime,
        *,
        ma_closes: dict[str, tuple[Decimal, ...]] | None = None,
        prev_limit_days: dict[str, int] | None = None,
        zt_pool_available: bool = True,
    ) -> dict[str, WatchSubject]:
        """把行情 + 量比 + 事件状态合成个股评估快照（每 code 一份）。"""
        subjects: dict[str, WatchSubject] = {}
        for item in items:
            code = item.code
            if code in subjects:
                continue
            quote = quote_map.get(code)
            if quote is None:
                continue
            events: set[WatchEvent] = set()
            state = pool_states.get(code)
            if state is not None:
                events.update(pool_events(state))
            if seal_ratio_drop(seal_points.get(code, ()), at=as_of):
                events.add(WatchEvent.SEAL_RATIO_DROP)
            events.update(
                _local_events(
                    code,
                    quote,
                    state,
                    as_of,
                    ma_closes or {},
                    prev_limit_days or {},
                    zt_pool_available,
                )
            )
            subjects[code] = WatchSubject.from_quote(
                quote,
                volume_ratio=ratios.get(code),
                events=frozenset(events),
            )
        return subjects

    async def _volume_ratios(
        self, codes: list[str], gaps: list[str]
    ) -> dict[str, Decimal]:
        """按需取量比；缺端口 / 上游失败 / 某只拿不到都记 gap（缺数据不当 0）。"""
        if not codes:
            return {}
        if self.volume_ratios is None:
            gaps.append("watch.volume_ratio:unavailable")
            return {}
        try:
            raw = await self.volume_ratios.get_volume_ratios(codes)
        except DomainError as exc:
            gaps.append(f"watch.volume_ratio:{exc.code}")
            return {}
        usable: dict[str, Decimal] = {}
        for code in codes:
            value = raw.get(code)
            if value is None or value <= 0:
                gaps.append(f"watch.volume_ratio:{code}:missing")
                continue
            usable[code] = value
        return usable

    async def _pools(
        self, codes: list[str], as_of: datetime, gaps: list[str]
    ) -> tuple[dict[str, WatchPoolState], bool]:
        """按需取涨停池 / 炸板池成员状态；拿不到记 gap 且本轮不判池事件。"""
        if not codes:
            return {}, True
        if self.pools is None:
            gaps.append("watch.pool:unavailable")
            return {}, False
        try:
            batch = await self.pools.get_pool_states(codes, as_of=as_of)
        except DomainError as exc:
            gaps.append(f"watch.pool:{exc.code}")
            return {}, False
        if batch.zt_unavailable:
            gaps.append("watch.pool:zt:unavailable")
        if batch.zb_unavailable:
            gaps.append("watch.pool:zb:unavailable")
        return dict(batch.states), not batch.zt_unavailable

    async def _seals(
        self, codes: list[str], as_of: datetime, gaps: list[str]
    ) -> dict[str, list[WatchSealPoint]]:
        """按需取当日封单快照时点（只读本地库）；无记录 = 未进涨停池/未到拍，不触发。"""
        if not codes:
            return {}
        if self.seals is None:
            gaps.append("watch.seal:unavailable")
            return {}
        try:
            return await self.seals.get_seal_slots(
                codes, trade_date=trade_date_of(as_of)
            )
        except DomainError as exc:
            gaps.append(f"watch.seal:{exc.code}")
            return {}

    async def _ma_closes(
        self, codes: list[str], as_of: datetime, gaps: list[str]
    ) -> dict[str, tuple[Decimal, ...]]:
        if not codes:
            return {}
        if self.stock_facts is None:
            gaps.append("watch.ma5:unavailable")
            return {}
        try:
            return await self.stock_facts.get_ma_closes(codes, as_of=as_of)
        except DomainError as exc:
            gaps.append(f"watch.ma5:{exc.code}")
            return {}

    async def _prev_limit_days(
        self, codes: list[str], as_of: datetime, gaps: list[str]
    ) -> dict[str, int]:
        if not codes:
            return {}
        if self.stock_facts is None:
            gaps.append("watch.ladder:unavailable")
            return {}
        try:
            return await self.stock_facts.get_prev_limit_days(codes, as_of=as_of)
        except DomainError as exc:
            gaps.append(f"watch.ladder:{exc.code}")
            return {}

    async def _sector_snapshots(
        self, codes: list[str], as_of: datetime, gaps: list[str]
    ) -> dict[str, WatchSectorSnapshot]:
        if not codes:
            return {}
        if self.sectors is None:
            gaps.append("watch.sector:unavailable")
            return {}
        try:
            return await self.sectors.get_sector_snapshots(codes, as_of=as_of)
        except DomainError as exc:
            gaps.append(f"watch.sector:{exc.code}")
            return {}

    def _sector_subjects(
        self,
        snapshots: dict[str, WatchSectorSnapshot],
        as_of: datetime,
    ) -> dict[str, WatchSubject]:
        subjects: dict[str, WatchSubject] = {}
        for code, snap in snapshots.items():
            events = (
                frozenset({WatchEvent.FUND_TURN_POSITIVE})
                if fund_turn_positive(snap.main_net, snap.main_net_prev)
                else frozenset()
            )
            subjects[code] = WatchSubject(
                code=code,
                name=snap.name or code,
                kind=WatchTargetKind.SECTOR,
                as_of=snap.as_of,
                price=None,
                change_pct=snap.change_pct,
                counts={
                    "main_net": snap.main_net,
                    "main_pct": snap.main_pct,
                    "speed_pct": snap.speed_pct,
                },
                events=events,
            )
        return subjects

    # -- 指数 / 广度 -----------------------------------------------------

    async def _indexes(
        self, items: list[WatchItem], as_of: datetime, gaps: list[str]
    ) -> dict[str, WatchSubject]:
        """取指数快照；缺端口 / 缺某个指数 / 快照过旧都记 gap，不拿旧点位判定。"""
        if not items:
            return {}
        if self.indexes is None:
            gaps.append("watch.index:unavailable")
            return {}
        keys = sorted({item.code for item in items})
        try:
            snapshots = await self.indexes.get_index_snapshots(keys)
        except DomainError as exc:
            gaps.append(f"watch.index:{exc.code}")
            return {}
        usable: dict[str, WatchSubject] = {}
        for key, subject in snapshots.items():
            age = (to_cn(as_of) - to_cn(subject.as_of)).total_seconds()
            if age > MAX_QUOTE_AGE_SECONDS:
                gaps.append(f"watch.index:{key}:stale")
                continue
            usable[key] = subject
        gaps.extend(f"watch.index:{key}:missing" for key in keys if key not in usable)
        return usable

    async def _breadth(
        self, items: list[WatchItem], as_of: datetime, gaps: list[str]
    ) -> dict[str, WatchSubject]:
        """取全市场涨跌家数；缺端口 / 拿不到 / 快照过旧都记 gap。"""
        if not items:
            return {}
        if self.breadth is None:
            gaps.append("watch.breadth:unavailable")
            return {}
        try:
            subject = await self.breadth.get_breadth()
        except DomainError as exc:
            gaps.append(f"watch.breadth:{exc.code}")
            return {}
        if subject is None:
            gaps.append("watch.breadth:missing")
            return {}
        age = (to_cn(as_of) - to_cn(subject.as_of)).total_seconds()
        if age > MAX_QUOTE_AGE_SECONDS:
            gaps.append("watch.breadth:stale")
            return {}
        return {subject.code: subject}

    # -- 行情 -----------------------------------------------------------

    async def _quotes(
        self, codes: list[str], as_of: datetime, gaps: list[str]
    ) -> dict[str, WatchQuote]:
        """分批取行情；缺数据/过期都记 gap，绝不拿 0 或旧价当事实。"""
        out: dict[str, WatchQuote] = {}
        unusable: set[str] = set()
        for start in range(0, len(codes), MAX_QUOTE_BATCH):
            batch = codes[start : start + MAX_QUOTE_BATCH]
            try:
                quotes = await self.quotes.get_quotes(batch)
            except DomainError as exc:
                gaps.append(f"watch.quote:{exc.code}")
                unusable.update(batch)
                continue
            for code, quote in quotes.items():
                age = (to_cn(as_of) - to_cn(quote.as_of)).total_seconds()
                if age > MAX_QUOTE_AGE_SECONDS:
                    gaps.append(f"watch.quote:{code}:stale")
                    unusable.add(code)
                    continue
                if quote.price <= 0:
                    gaps.append(f"watch.quote:{code}:no_price")
                    unusable.add(code)
                    continue
                out[code] = quote
        gaps.extend(f"watch.quote:{code}:missing" for code in codes if code not in out and code not in unusable)
        return out


def _local_events(
    code: str,
    quote: WatchQuote,
    state: WatchPoolState | None,
    as_of: datetime,
    ma_closes: dict[str, tuple[Decimal, ...]],
    prev_limit_days: dict[str, int],
    zt_pool_available: bool,
) -> set[WatchEvent]:
    """由本地日线 / 昨日连板数派生的事件（缺数据返回空集，不猜）。"""
    out: set[WatchEvent] = set()
    if reclaim_ma5(ma_closes.get(code, ()), quote.price):
        out.add(WatchEvent.RECLAIM_MA5)
    if zt_pool_available and code in prev_limit_days:
        in_pool = state.in_limit_up_pool if state is not None else False
        if ladder_break(prev_limit_days[code], in_pool, at=as_of):
            out.add(WatchEvent.LADDER_BREAK)
    return out
