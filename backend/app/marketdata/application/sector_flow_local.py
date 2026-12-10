"""板块资金本地化：Σ成分股个股资金流 → 板块资金（盘中内存快照 + 收盘影子对拍）。

**为什么这么算**（`docs/proposal-sector-flow-local.md`，item 169 PoC）：
上游板块资金就是成分股逐只资金流的直接相加——11-19 的 496 个 `industry` 板块本地求和
与上游符号一致率 100%、相对误差中位数 3.8e-8，行业合计 −939.49 亿 vs 上游 −939.46 亿。
所以「本地求和」不是近似，是同一口径的复算；差别只在**板块名单的时点**（`sector_member`
是快照）和**动态板块的名单每日重算**（昨日连板/东方财富热股这类，本地永远对不上）。

三层职责分清楚：
- 本模块（application）：纯聚合 / 内存缓存 / 轮询用例 / 对拍用例——不碰框架、不碰 SQL；
- `infrastructure/sector_flow_local.py`：把库和东财适配成下面这些 Protocol；
- `GetSectorFlow`（读路径）：只读缓存与对拍结果，**不现场抓上游**。

口径细节：
- `main_net`：Σ成分股 `main_net`（元）；
- `amount`：Σ成分股成交额（元）；
- `net_flow_ratio`：`Σmain_net / Σamount`（ratio，与上游 `sector_flow_daily.main_pct` 同口径）；
- `change_pct`：成分股涨跌幅的**算术平均**（不是成交额加权）。上游板块 `change_pct` 实测就是
  算术平均（11-19 的 1049 个板块 |差| 中位 3.2e-5）；成交额加权会整体偏 0.66 个百分点，
  切换数据源那天前端会看到跳变，所以沿用算术平均。
"""
from __future__ import annotations

import time as _time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Protocol

from app.marketdata.domain.models import FlowTick, MarketFlowTickBatch, SectorFlow
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.result import ToolResult, jsonable
from app.shared.kernel.time import CN_TZ, now_cn, to_cn, trade_date_of

KINDS: tuple[str, ...] = ("industry", "concept")

#: 盘中轮询时段（含 15:00 那一拍；15:00 之后的收尾轮在 `execute` 里单独判）。
SESSION_WINDOWS: tuple[tuple[time, time], ...] = (
    (time(9, 30), time(11, 30)),
    (time(13, 0), time(15, 0)),
)

#: 默认 2 分钟一轮（owner 2026-11-27 定；`settings.sector_live_interval_seconds` 可改）。
DEFAULT_POLL_SECONDS = 120.0

#: 缓存硬过期：超过这个年龄的快照直接丢掉（防止进程常驻攒住隔夜的旧值）。
SNAPSHOT_TTL_SECONDS = 1800.0

#: 动态 / 风格板块：东财每天（或定期）按当日表现重算成分，静态 `sector_member` 快照
#: 永远对不上（PoC §3.4：昨日连板本地 2 只、上游成交额是我们的 6.3 倍）。这类板块
#: 不下发本地值，标 gap，前端继续读上游那一行。
DYNAMIC_BOARD_KEYWORDS: tuple[str, ...] = (
    "昨日",
    "连板",
    "涨停",
    "跌停",
    "热股",
    "最近多板",
    "题材股",
    "高换手",
    "炸板",
    "新高",
    "新低",
    "微盘",
    "小盘",
    "中盘",
    "大盘",
    "百元股",
    "低价股",
    "高价股",
    "次新股",
    "ST股",
    "风格",
    "市净率",
    "市盈率",
    "预增",
    "预亏",
    "预盈",
    "扭亏",
    "高送转",
    "股权激励",
    "举牌",
    "回购",
    "解禁",
    "融资融券",
    "转债标的",
    "重仓",
    "抱团",
    "同花顺",
    "风口",
    "破净",
    "增持",
    "指数成份",
    "成份股",
    # 11-19 对拍补出来的同一类：按当日行情/公告现算的条件板块（反转股、趋势股、超跌股、
    # 破发股、近期摘帽、权重股、破增发价股、密集调研），成分每天变，静态快照对不上。
    "反转",
    "趋势",
    "超跌",
    "破发",
    "摘帽",
    "权重",
    "增发价",
    "调研",
)

#: 影子对拍阈值（PoC §八）：偏离 >5% 且上游绝对值 ≥5000 万才算「对不上」，
#: 小额分母会把相对误差放大到没意义。
RECON_REL_TOLERANCE = 0.05
RECON_MIN_ABS = Decimal(50000000)

#: 对拍留档天数（连续 5 天，作为切换信心）。
RECON_KEEP_DAYS = 5

#: 盘中水位：crowd 分母只能来自已收盘 `sector_daily` 的近 N 日 share（不足就不给值）。
WATER_HISTORY_DAYS = 5
#: share 精度与 `upsert_sector_daily` 一致（0.0001 = 0.01 个百分点），早晚切换不因精度跳变。
WATER_SHARE_QUANT = Decimal("0.0001")
#: crowd 精度与 `SqlSyncRepository.sector_water` 一致。
WATER_CROWD_QUANT = Decimal("0.001")
#: 午休（11:30–13:00）没有新数据，但仍可读上午最后一拍；上限 90 分钟，跨过午休即失效。
LUNCH_MAX_AGE_SECONDS = 90 * 60

GAP_WATER_DYNAMIC = "sector_water.dynamic_members"
GAP_WATER_HISTORY = "sector_water.history_short"
GAP_WATER_NO_AMOUNT = "sector_water.no_amount"

#: 对拍明细里最多列多少个板块（其余只计数，避免响应体炸开）。
RECON_DETAIL_LIMIT = 20

GAP_NO_MEMBERS = "sector_flow.no_members"
GAP_NO_TRADEABLE = "sector_flow.no_tradeable_members"
GAP_DYNAMIC = "sector_flow.dynamic_members"
GAP_MEMBER_MISSING = "sector_flow.member_flow_missing"
GAP_MEMBER_PARTIAL = "sector_flow.member_flow_partial"

_RATIO_QUANT = Decimal("0.00000001")


@dataclass(frozen=True, slots=True)
class SectorFlowAggregate:
    """一个板块的本地聚合值。`gap_fields` 非空表示这些字段不该被下游当成事实。"""

    board_code: str
    kind: str
    name: str = ""
    main_net: Decimal | None = None
    amount: Decimal | None = None
    change_pct: Decimal | None = None
    net_flow_ratio: Decimal | None = None
    member_count: int = 0
    member_flow_count: int = 0
    gap_fields: tuple[str, ...] = ()

    @property
    def flow_derived(self) -> bool:
        """本地值是否可信：有成分、非动态板块、且至少一只成分股有资金流。"""
        return self.main_net is not None and not self.gap_fields

    @property
    def member_flow_coverage(self) -> float | None:
        if not self.member_count:
            return None
        return self.member_flow_count / self.member_count

    def to_payload(self) -> dict:
        coverage = self.member_flow_coverage
        return {
            "sector_code": self.board_code,
            "sector_name": self.name,
            "kind": self.kind,
            "net_inflow": _dec(self.main_net),
            "amount": _dec(self.amount),
            "change_pct": _dec(self.change_pct),
            "net_flow_ratio": _dec(self.net_flow_ratio),
            "member_count": self.member_count,
            "member_flow_count": self.member_flow_count,
            "member_flow_coverage": None if coverage is None else round(coverage, 4),
            "flow_derived": self.flow_derived,
            "gap_fields": list(self.gap_fields),
        }


def _dec(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _ratio(numerator: Decimal, denominator: Decimal) -> Decimal | None:
    if denominator <= 0:
        return None
    return (numerator / denominator).quantize(_RATIO_QUANT, rounding="ROUND_HALF_UP")


def is_dynamic_board(name: str) -> bool:
    """名字命中动态/风格关键词 → 成分每天重算，本地聚合不可信。"""
    return any(keyword in name for keyword in DYNAMIC_BOARD_KEYWORDS)


def in_poll_window(moment: datetime) -> bool:
    """是否落在盘中轮询时段（09:30–11:30 / 13:00–15:00，含 15:00 整点）。"""
    t = to_cn(moment).time()
    return any(start <= t <= end for start, end in SESSION_WINDOWS)


def aggregate_sector_flow(
    *,
    members: Mapping[str, Sequence[str]],
    board_names: Mapping[str, str],
    board_kinds: Mapping[str, str],
    ticks: Mapping[str, FlowTick],
    universe: Sequence[str] | None = None,
    pit_members: bool = False,
) -> dict[str, SectorFlowAggregate]:
    """Σ成分股 → 每个板块一行。纯函数：同一份 ticks 可以同时算行业与概念。

    **缺数据不当 0**：成分股没有这一拍的资金流就不计入 `main_net`，只用
    `member_flow_coverage` 说明覆盖到几只；一只都没覆盖上就整块不给值（gap）。

    `universe` 是「当天有行情的 A 股代码」（交易日 `kline_daily` 全市场）。给了它，
    覆盖率的分母就只算这些可交易的成分股——`sector_member` 里混着 B 股（900xxx/200xxx）
    和停牌股，它们本来就没有资金流，不该把「板块没算全」的黑锅算在采集中断头上。

    `pit_members=True` 表示 `members` 已经是当日时点（PIT）成分，而不是当前名单：
    此时动态板块（由昨日涨停反推）的成分与当日一致，可以正常聚合，不按
    `is_dynamic_board` 整块丢弃。默认 False 保持当前名单下的旧行为。
    """
    tradeable = set(universe) if universe is not None else None
    out: dict[str, SectorFlowAggregate] = {}
    for board_code, codes in members.items():
        kind = board_kinds.get(board_code, "")
        name = board_names.get(board_code, "")
        if not codes:
            out[board_code] = SectorFlowAggregate(
                board_code=board_code, kind=kind, name=name, gap_fields=(GAP_NO_MEMBERS,)
            )
            continue
        if is_dynamic_board(name) and not pit_members:
            out[board_code] = SectorFlowAggregate(
                board_code=board_code,
                kind=kind,
                name=name,
                member_count=len(codes),
                gap_fields=(GAP_DYNAMIC,),
            )
            continue

        expected = (
            [code for code in codes if code in tradeable] if tradeable is not None else list(codes)
        )
        main_net = Decimal(0)
        amount = Decimal(0)
        change_sum = Decimal(0)
        change_count = 0
        flow_count = 0
        amount_count = 0
        for code in expected:
            tick = ticks.get(code)
            if tick is None:
                continue
            if tick.main_net is not None:
                main_net += tick.main_net
                flow_count += 1
            if tick.amount is not None:
                amount += tick.amount
                amount_count += 1
            if tick.change_pct is not None:
                change_sum += tick.change_pct
                change_count += 1

        gaps: list[str] = []
        if not expected:
            # 成分股全是 B 股 / 停牌股：它们不在 A 股行情里，这个板块本地压根算不出来
            gaps.append(GAP_NO_TRADEABLE)
        elif not flow_count:
            gaps.append(GAP_MEMBER_MISSING)
        elif flow_count / len(expected) < 0.9:
            gaps.append(GAP_MEMBER_PARTIAL)

        out[board_code] = SectorFlowAggregate(
            board_code=board_code,
            kind=kind,
            name=name,
            main_net=main_net if flow_count else None,
            amount=amount if amount_count else None,
            change_pct=(change_sum / change_count).quantize(_RATIO_QUANT)
            if change_count
            else None,
            net_flow_ratio=_ratio(main_net, amount) if flow_count and amount_count else None,
            member_count=len(expected),
            member_flow_count=flow_count,
            gap_fields=tuple(gaps),
        )
    return out


@dataclass(frozen=True, slots=True)
class SectorFlowSnapshot:
    """一拍完整快照（内存里只留这一份，不落库）。"""

    as_of: datetime
    trade_date: date
    boards: Mapping[str, SectorFlowAggregate]
    requested_codes: int = 0
    received_codes: int = 0
    stale_codes: int = 0
    failed_batches: int = 0
    elapsed_seconds: float = 0.0
    source: str = "local"

    def boards_of(self, kind: str | None = None) -> list[SectorFlowAggregate]:
        rows = [
            row
            for row in self.boards.values()
            if row.kind in KINDS and (kind is None or row.kind == kind)
        ]
        rows.sort(key=lambda row: (row.kind, -(row.main_net or Decimal(0))))
        return rows

    @property
    def coverage(self) -> float | None:
        if not self.requested_codes:
            return None
        return self.received_codes / self.requested_codes

    def to_payload(self) -> dict:
        derived = sum(1 for row in self.boards.values() if row.flow_derived)
        coverage = self.coverage
        return {
            "source": self.source,
            "as_of": jsonable(self.as_of),
            "trade_date": self.trade_date.isoformat(),
            "boards": len(self.boards),
            "derived_boards": derived,
            "requested_codes": self.requested_codes,
            "received_codes": self.received_codes,
            "code_coverage": None if coverage is None else round(coverage, 4),
            "stale_codes": self.stale_codes,
            "failed_batches": self.failed_batches,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
        }


class SectorLiveCache:
    """进程内单例缓存：只留最新一拍 + TTL 清理。

    板块级 1050 行、逐只 5600 条，量级不到几 MB；读路径毫秒级返回，与订阅者数量无关。
    进程重启后首拍缺失时读路径自然回落到上游值（`source` 会如实标出来）。
    """

    def __init__(self, *, ttl_seconds: float = SNAPSHOT_TTL_SECONDS) -> None:
        self._snapshot: SectorFlowSnapshot | None = None
        self._ttl = ttl_seconds

    def store(self, snapshot: SectorFlowSnapshot) -> None:
        self._snapshot = snapshot

    def clear(self) -> None:
        self._snapshot = None

    def get(self, *, now: datetime | None = None) -> SectorFlowSnapshot | None:
        snapshot = self._snapshot
        if snapshot is None:
            return None
        moment = to_cn(now or now_cn())
        if (moment - to_cn(snapshot.as_of)).total_seconds() > self._ttl:
            # 过期就地清掉：常驻进程不能把隔夜快照当成今天的事实。
            self._snapshot = None
            return None
        return snapshot


@dataclass(frozen=True, slots=True)
class SectorReference:
    """某交易日的本地聚合原料：全市场代码 + 板块成分 + 板块名/类别。

    `codes_day` 是这批代码**实际来自哪天的 `kline_daily`**。盘中没有当日日线
    （15:10 才采）时，`trade_date` 是今天而 `codes_day` 是上一个交易日——代码清单
    差几只新股，板块求和完全够用；但对拍必须用当天的清单，不能拿昨天的凑。
    """

    trade_date: date
    codes: tuple[str, ...]
    members: Mapping[str, Sequence[str]]
    board_names: Mapping[str, str]
    board_kinds: Mapping[str, str]
    codes_day: date | None = None

    def to_payload(self) -> dict:
        return {
            "trade_date": self.trade_date.isoformat(),
            "codes": len(self.codes),
            "boards": len(self.members),
            "codes_day": self.codes_day.isoformat() if self.codes_day else None,
        }


class SectorLiveSourcePort(Protocol):
    """轮询用例需要 infra 提供的能力（只读引用数据 + 一拍逐只快照）。"""

    async def load_reference(self, trade_date: date, *, exact_day: bool = False) -> SectorReference:
        """`exact_day=True` 表示只接受当天 `kline_daily` 的代码清单（对拍用）。"""
        ...

    async def fetch_ticks(
        self, codes: Sequence[str], *, trade_date: date | None = None
    ) -> MarketFlowTickBatch: ...

    def store_snapshot(self, snapshot: SectorFlowSnapshot) -> None: ...

    def cached_snapshot(self, *, now: datetime | None = None) -> SectorFlowSnapshot | None: ...

    async def persist_ticks(
        self,
        *,
        trade_date: date,
        captured_at: datetime,
        ticks: Mapping[str, FlowTick],
    ) -> int:
        """一拍逐只快照落 `sector_flow_tick`（盘中水位的唯一数据源）；返回写入行数。

        失败不抛：返回 0，由调用侧记 gap（内存快照仍然可用，水位退回 gap 不给旧值）。
        """
        ...


@dataclass(frozen=True, slots=True)
class PollResult:
    ran: bool
    skipped: str = ""
    trade_date: date | None = None
    as_of: datetime | None = None
    snapshot: SectorFlowSnapshot | None = None
    gaps: tuple[str, ...] = ()
    persisted_ticks: int = 0

    def to_payload(self) -> dict:
        payload: dict = {
            "ran": self.ran,
            "skipped": self.skipped,
            "trade_date": self.trade_date.isoformat() if self.trade_date else None,
            "as_of": jsonable(self.as_of),
            "persisted_ticks": self.persisted_ticks,
        }
        if self.snapshot is not None:
            payload.update(
                {
                    "boards": len(self.snapshot.boards),
                    "derived_boards": sum(
                        1 for row in self.snapshot.boards.values() if row.flow_derived
                    ),
                    "requested_codes": self.snapshot.requested_codes,
                    "received_codes": self.snapshot.received_codes,
                    "stale_codes": self.snapshot.stale_codes,
                    "failed_batches": self.snapshot.failed_batches,
                    "elapsed_seconds": round(self.snapshot.elapsed_seconds, 3),
                }
            )
        if self.gaps:
            payload["gaps"] = list(self.gaps)
        return payload


class PollSectorFlow:
    """盘中每 N 秒一拍：全市场个股资金流 → 逐只快照落库 + 板块聚合放内存。

    与 `pulse` 完全解耦（各占自己的 interval job 名）：这里每拍只抓一次全市场 `ulist`
    （56 批×100 只），复用东财适配器的连接池与限流；单批失败只记 `stale_codes`，
    整轮失败也不抛穿调度器（由调用侧记日志）。落库的是**逐只**原始值（`sector_flow_tick`），
    板块水位读路径从库里聚合——板块级可以从个股级算出来，反过来不行。
    """

    NAME = "sector-flow-live"

    def __init__(
        self,
        port: SectorLiveSourcePort,
        *,
        interval_seconds: float = DEFAULT_POLL_SECONDS,
        clock=now_cn,
    ) -> None:
        self._port = port
        self._interval = max(float(interval_seconds), 30.0)
        self._clock = clock
        self._closing_round_done: date | None = None

    @property
    def interval_seconds(self) -> float:
        return self._interval

    def in_session(self, moment: datetime) -> bool:
        return in_poll_window(moment)

    def _is_closing_round(self, moment: datetime, today: date, *, in_session: bool) -> bool:
        """15:00 后那一轮收尾：只在收盘后的一个轮询间隔内、且每个交易日只跑一次。"""
        if in_session or self._closing_round_done == today:
            return False
        close_at = datetime.combine(today, time(15, 0), tzinfo=CN_TZ)
        return close_at < moment <= close_at + timedelta(seconds=self._interval)

    async def execute(self, *, now: datetime | None = None, force: bool = False) -> PollResult:
        moment = to_cn(now or self._clock())
        today = trade_date_of(moment)
        in_session = self.in_session(moment)
        closing = self._is_closing_round(moment, today, in_session=in_session)
        if not force:
            if not is_trading_day(today):
                return PollResult(ran=False, skipped="非交易日，不跑盘中板块快照", trade_date=today)
            if not in_session and not closing:
                return PollResult(
                    ran=False,
                    skipped="非连续竞价时段（09:30–11:30 / 13:00–15:00）且不在收盘收尾轮，不跑盘中板块快照",
                    trade_date=today,
                )

        reference = await self._port.load_reference(today)
        if not reference.codes:
            return PollResult(
                ran=False,
                skipped=f"{today} kline_daily 没有代码清单，无法聚合板块资金",
                trade_date=today,
            )

        started = _time.perf_counter()
        try:
            batch = await self._port.fetch_ticks(reference.codes, trade_date=today)
        except DataUnavailable as exc:
            # 上游整批不可用（限流/熔断/整批空响应）是「这一拍没数据」，不是程序错误：
            # 返回 skipped 让调度器记一条干净的结果，别把 interval job 打成 traceback
            # （2026-12-04 现场：每 5 分钟一条 DataUnavailable 刷屏）。
            return PollResult(
                ran=False,
                skipped=f"上游资金流不可用，本拍跳过：{exc}",
                trade_date=today,
            )
        elapsed = _time.perf_counter() - started

        boards = aggregate_sector_flow(
            members=reference.members,
            board_names=reference.board_names,
            board_kinds=reference.board_kinds,
            ticks=batch.ticks,
            universe=reference.codes,
        )
        snapshot = SectorFlowSnapshot(
            as_of=moment,
            trade_date=today,
            boards=boards,
            requested_codes=batch.requested or len(reference.codes),
            received_codes=len(batch.ticks),
            stale_codes=batch.stale_codes,
            failed_batches=batch.failed_batches,
            elapsed_seconds=elapsed,
        )
        self._port.store_snapshot(snapshot)
        if closing:
            self._closing_round_done = today

        persisted = 0
        if batch.ticks:
            persisted = await self._port.persist_ticks(
                trade_date=today, captured_at=moment, ticks=batch.ticks
            )

        gaps: list[str] = []
        if not batch.ticks:
            gaps.append("sector_flow.tick_empty")
        elif persisted == 0:
            # 落库失败不影响内存快照（资金流仍可读），但盘中水位读不到这一拍，必须报出来
            gaps.append("sector_flow.tick_not_persisted")
        if batch.failed_batches:
            gaps.append(f"sector_flow.batch_failed:{batch.failed_batches}")
        if batch.stale_codes:
            gaps.append(f"sector_flow.stale_from_previous:{batch.stale_codes}")
        return PollResult(
            ran=True,
            trade_date=today,
            as_of=moment,
            snapshot=snapshot,
            gaps=tuple(gaps),
            persisted_ticks=persisted,
        )


# ---------------------------------------------------------------- 影子对拍


@dataclass(frozen=True, slots=True)
class BoardDiff:
    """一个板块的本地收盘值 vs 上游值。`gap` 非空 = 这个板块本来就没法本地算。"""

    board_code: str
    name: str
    kind: str
    local_main_net: Decimal | None
    upstream_main_net: Decimal | None
    rel_diff: float | None = None
    sign_mismatch: bool = False
    gap: str | None = None

    @property
    def mismatched(self) -> bool:
        if self.gap == GAP_MEMBER_MISSING:
            return True
        if self.sign_mismatch:
            return True
        return (
            self.rel_diff is not None
            and self.rel_diff > RECON_REL_TOLERANCE
            and self.upstream_main_net is not None
            and abs(self.upstream_main_net) >= RECON_MIN_ABS
        )

    def to_payload(self) -> dict:
        return {
            "sector_code": self.board_code,
            "sector_name": self.name,
            "kind": self.kind,
            "local_main_net": _dec(self.local_main_net),
            "upstream_main_net": _dec(self.upstream_main_net),
            "rel_diff": None if self.rel_diff is None else round(self.rel_diff, 6),
            "sign_mismatch": self.sign_mismatch,
            "gap": self.gap,
            "mismatched": self.mismatched,
        }


def compare_sector_flows(
    *,
    local: Mapping[str, Decimal],
    upstream: Mapping[str, Decimal],
    board_names: Mapping[str, str],
    board_kinds: Mapping[str, str],
    members: Mapping[str, Sequence[str]],
    universe: Sequence[str] | None = None,
) -> list[BoardDiff]:
    """逐板块比本地收盘值与上游 `sector_flow_daily`（只读，不改任何值）。

    `universe` 传当日 `kline_daily` 全市场代码，用来把「成分全是 B 股/停牌」的板块
    归到「本地本来就不可算」，而不是当成对不上——否则 `B股` 这类板块永远污染对拍。
    """
    tradeable = set(universe) if universe is not None else None
    diffs: list[BoardDiff] = []
    for board_code, up_value in upstream.items():
        name = board_names.get(board_code, "")
        kind = board_kinds.get(board_code, "")
        codes = members.get(board_code) or []
        if tradeable is not None:
            expected = [code for code in codes if code in tradeable]
        else:
            expected = list(codes)
        if not codes:
            diffs.append(
                BoardDiff(
                    board_code=board_code,
                    name=name,
                    kind=kind,
                    local_main_net=None,
                    upstream_main_net=up_value,
                    gap=GAP_NO_MEMBERS,
                )
            )
            continue
        if is_dynamic_board(name):
            diffs.append(
                BoardDiff(
                    board_code=board_code,
                    name=name,
                    kind=kind,
                    local_main_net=None,
                    upstream_main_net=up_value,
                    gap=GAP_DYNAMIC,
                )
            )
            continue
        if not expected:
            diffs.append(
                BoardDiff(
                    board_code=board_code,
                    name=name,
                    kind=kind,
                    local_main_net=None,
                    upstream_main_net=up_value,
                    gap=GAP_NO_TRADEABLE,
                )
            )
            continue
        local_value = local.get(board_code)
        if local_value is None:
            diffs.append(
                BoardDiff(
                    board_code=board_code,
                    name=name,
                    kind=kind,
                    local_main_net=None,
                    upstream_main_net=up_value,
                    gap=GAP_MEMBER_MISSING,
                )
            )
            continue
        if up_value == 0:
            rel: float | None = 0.0 if local_value == 0 else None
        else:
            rel = float(abs(local_value - up_value) / abs(up_value))
        sign_mismatch = (
            local_value != 0
            and up_value != 0
            and (local_value > 0) != (up_value > 0)
            and abs(up_value) >= RECON_MIN_ABS
        )
        diffs.append(
            BoardDiff(
                board_code=board_code,
                name=name,
                kind=kind,
                local_main_net=local_value,
                upstream_main_net=up_value,
                rel_diff=rel,
                sign_mismatch=sign_mismatch,
            )
        )
    return diffs


@dataclass(frozen=True, slots=True)
class SectorFlowRecon:
    """一天的影子对拍结果（按 kind 各一行，落库 5 天留档）。"""

    trade_date: date
    kind: str
    boards: int = 0
    compared: int = 0
    mismatched: int = 0
    skipped_no_members: int = 0
    skipped_dynamic: int = 0
    skipped_missing: int = 0
    max_rel_diff: float | None = None
    median_rel_diff: float | None = None
    as_of: datetime | None = None
    ingested_at: datetime | None = None
    details: tuple[BoardDiff, ...] = ()

    @property
    def clean_ratio(self) -> float | None:
        if not self.compared:
            return None
        return (self.compared - self.mismatched) / self.compared

    def to_payload(self, *, with_details: bool = True) -> dict:
        clean = self.clean_ratio
        payload: dict = {
            "trade_date": self.trade_date.isoformat(),
            "kind": self.kind,
            "boards": self.boards,
            "compared": self.compared,
            "mismatched": self.mismatched,
            "clean_ratio": None if clean is None else round(clean, 4),
            "max_rel_diff": None if self.max_rel_diff is None else round(self.max_rel_diff, 6),
            "median_rel_diff": None
            if self.median_rel_diff is None
            else round(self.median_rel_diff, 8),
            "skipped": {
                "no_members": self.skipped_no_members,
                "dynamic": self.skipped_dynamic,
                "missing": self.skipped_missing,
            },
            "as_of": jsonable(self.as_of),
        }
        if with_details:
            payload["mismatched_boards"] = [
                diff.to_payload() for diff in self.details if diff.mismatched
            ][:RECON_DETAIL_LIMIT]
        return payload


def summarize_recon(
    *,
    trade_date: date,
    kind: str,
    diffs: Sequence[BoardDiff],
    as_of: datetime | None = None,
    ingested_at: datetime | None = None,
) -> SectorFlowRecon:
    """把逐板块差异汇成一行汇总（阈值见 `RECON_REL_TOLERANCE` / `RECON_MIN_ABS`）。"""
    rows = [diff for diff in diffs if diff.kind == kind]
    compared = [diff for diff in rows if diff.gap is None and diff.local_main_net is not None]
    rels = sorted(diff.rel_diff for diff in compared if diff.rel_diff is not None)
    mismatched = [diff for diff in rows if diff.mismatched]
    median: float | None = None
    if rels:
        middle = len(rels) // 2
        median = rels[middle] if len(rels) % 2 else (rels[middle - 1] + rels[middle]) / 2
    return SectorFlowRecon(
        trade_date=trade_date,
        kind=kind,
        boards=len(rows),
        compared=len(compared),
        mismatched=len(mismatched),
        skipped_no_members=sum(
            1 for diff in rows if diff.gap in (GAP_NO_MEMBERS, GAP_NO_TRADEABLE)
        ),
        skipped_dynamic=sum(1 for diff in rows if diff.gap == GAP_DYNAMIC),
        skipped_missing=sum(1 for diff in rows if diff.gap == GAP_MEMBER_MISSING),
        max_rel_diff=max(rels) if rels else None,
        median_rel_diff=median,
        as_of=as_of,
        ingested_at=ingested_at,
        details=tuple(sorted(mismatched, key=lambda diff: -(diff.rel_diff or 0.0))),
    )


class SectorReconPort(Protocol):
    """对拍用例需要 infra 提供的能力。"""

    async def load_reference(self, trade_date: date, *, exact_day: bool = False) -> SectorReference:
        """对拍必须 `exact_day=True`：只认当天 `kline_daily`，不拿上一交易日的清单凑。"""
        ...

    async def local_close_flows(self, trade_date: date) -> Mapping[str, Decimal]: ...

    async def upstream_flows(self, trade_date: date) -> Mapping[str, Decimal]: ...

    async def store_recon(self, recon: SectorFlowRecon) -> None: ...

    async def keep_recon_days(self, *, days: int = RECON_KEEP_DAYS) -> int: ...


class ReconcileSectorFlow:
    """15:40 上游落库后跑一次：本地收盘值 vs 上游，逐板块比并留档。

    只写 `sector_flow_recon`（每天每 kind 一行，保留 5 天），**不改上游值、不改读路径**。
    连续 5 天干净板块 ≤5% 误差占比 ≥99%、符号一致率 100%，本地值才够格替代上游。
    """

    NAME = "sector-flow-recon"

    def __init__(self, port: SectorReconPort, *, keep_days: int = RECON_KEEP_DAYS) -> None:
        self._port = port
        self._keep_days = keep_days

    async def execute(self, trade_date: date, *, now: datetime | None = None) -> ToolResult:
        moment = to_cn(now or now_cn())
        reference = await self._port.load_reference(trade_date, exact_day=True)
        if not reference.members:
            return ToolResult.missing(
                f"{trade_date} 没有板块成分（sector_member 为空），无法对拍板块资金",
                as_of=moment,
            )
        local = await self._port.local_close_flows(trade_date)
        upstream = await self._port.upstream_flows(trade_date)
        if not upstream:
            return ToolResult.missing(
                f"{trade_date} 上游 sector_flow_daily 还没有数据（15:40 的 sector-flow 任务没跑完？），"
                "本轮对拍跳过，不改任何值",
                as_of=moment,
            )

        diffs = compare_sector_flows(
            local=local,
            upstream=upstream,
            board_names=reference.board_names,
            board_kinds=reference.board_kinds,
            members=reference.members,
            universe=reference.codes,
        )
        recons = [
            summarize_recon(
                trade_date=trade_date, kind=kind, diffs=diffs, as_of=moment, ingested_at=moment
            )
            for kind in KINDS
        ]
        for recon in recons:
            await self._port.store_recon(recon)
        pruned = await self._port.keep_recon_days(days=self._keep_days)

        total_compared = sum(recon.compared for recon in recons)
        total_mismatched = sum(recon.mismatched for recon in recons)
        clean = (
            None if not total_compared else (total_compared - total_mismatched) / total_compared
        )
        fact = {
            "trade_date": trade_date.isoformat(),
            "kinds": [recon.to_payload() for recon in recons],
            "compared": total_compared,
            "mismatched": total_mismatched,
            "clean_ratio": None if clean is None else round(clean, 4),
            "pruned": pruned,
            "keep_days": self._keep_days,
        }
        gap: str | None = None
        if not local:
            gap = "本地没有收盘个股资金流（15:20 flows 任务没跑成？），本次对拍只记上游侧"
        elif clean is not None and clean < 0.99:
            gap = f"干净板块占比 {clean:.2%} < 99%，本地口径与上游不一致，先别切换"
        return ToolResult(
            fact=fact,
            gap=gap,
            evidence=(
                "本地 Σ成分股 stock_flow.main_net（15:20 flows 任务全市场落库）"
                " vs 上游 sector_flow_daily.main_net（15:40 sector-flow 任务）"
            ),
            as_of=moment,
        )


# ---------------------------------------------------------------- 读路径合并


@dataclass(frozen=True, slots=True)
class LocalMergeStats:
    """读路径把本地值合进 `SectorFlow` 后的统计。"""

    boards: int = 0
    derived: int = 0
    skipped: dict[str, int] = field(default_factory=dict)

    def to_payload(self) -> dict:
        return {"boards": self.boards, "derived": self.derived, "skipped": dict(self.skipped)}


def merge_local_flows(
    flows: Sequence[SectorFlow],
    snapshot: SectorFlowSnapshot,
    *,
    trade_date: date,
) -> tuple[list[SectorFlow], LocalMergeStats]:
    """盘中：把本地聚合值合进上游板块行（只覆盖资金三件事，水位等其它字段不动）。

    没算出来的板块（sw1/sw2、动态板块、成分缺失）原样保留上游值，并在 `level` 里标
    `flow_derived=False` 与原因，前端/agent 能区分哪一行是本地算的。
    """
    merged: list[SectorFlow] = []
    derived = 0
    skipped: dict[str, int] = {}
    for flow in flows:
        aggregate = snapshot.boards.get(flow.sector_code)
        if aggregate is None:
            skipped["absent"] = skipped.get("absent", 0) + 1
            merged.append(_mark_not_derived(flow, "sector_flow.not_in_reference"))
            continue
        if not aggregate.flow_derived:
            reason = aggregate.gap_fields[0] if aggregate.gap_fields else "sector_flow.not_derived"
            skipped[reason] = skipped.get(reason, 0) + 1
            merged.append(_mark_not_derived(flow, reason))
            continue
        derived += 1
        coverage = aggregate.member_flow_coverage
        level = dict(flow.level or {})
        level.update(
            {
                "flow_derived": True,
                "net_flow_ratio": _dec(aggregate.net_flow_ratio),
                "member_count": aggregate.member_count,
                "member_flow_count": aggregate.member_flow_count,
                "member_flow_coverage": None if coverage is None else round(coverage, 4),
                "local_as_of": jsonable(snapshot.as_of),
            }
        )
        merged.append(
            replace(
                flow,
                net_inflow=aggregate.main_net,
                change_pct=aggregate.change_pct,
                amount=aggregate.amount,
                level=level,
                as_of=snapshot.as_of,
                source="local",
                flow_trade_date=trade_date,
                flow_missing=False,
            )
        )
    return merged, LocalMergeStats(boards=len(flows), derived=derived, skipped=skipped)


def _mark_not_derived(flow: SectorFlow, reason: str) -> SectorFlow:
    level = dict(flow.level or {})
    level.update({"flow_derived": False, "local_gap": reason})
    return replace(flow, level=level)


# ---------------------------------------------------------------- 盘中板块水位


@dataclass(frozen=True, slots=True)
class SectorWaterRow:
    """一个板块的盘中水位。`gap` 非空 = share 没算出来；`crowd_gap` = crowd 没算出来。"""

    board_code: str
    board_name: str
    kind: str
    amount: Decimal | None = None
    share: Decimal | None = None
    crowd: Decimal | None = None
    crowd_base: Decimal | None = None
    crowd_days: int = 0
    rank: int = 0
    gap: str | None = None
    crowd_gap: str | None = None

    def to_payload(self) -> dict:
        payload: dict = {
            "board_code": self.board_code,
            "board_name": self.board_name,
            "kind": self.kind,
            "share": None if self.share is None else round(float(self.share), 4),
            "crowd": None if self.crowd is None else round(float(self.crowd), 3),
            "crowd_base": None if self.crowd_base is None else round(float(self.crowd_base), 4),
            "crowd_days": self.crowd_days,
            "amount": jsonable(self.amount),
            "rank": self.rank,
        }
        if self.gap:
            payload["gap"] = self.gap
        if self.crowd_gap:
            payload["crowd_gap"] = self.crowd_gap
        return payload


def _window_mean(history: Sequence[Decimal | float], window: int) -> Decimal | None:
    """前 `window` 个已收盘交易日 share 的算术均值；不足窗口或均值 <= 0 返回 None。"""
    values = tuple(history)[:window]
    if len(values) < window:
        return None
    base = sum((Decimal(str(value)) for value in values), Decimal(0)) / Decimal(window)
    return base if base > 0 else None


def crowd_base(history: Sequence[Decimal | float]) -> Decimal | None:
    """crowd 分母：**前 `WATER_HISTORY_DAYS` 个已收盘交易日** share 的算术均值。

    全项目唯一口径（收盘 `sector_water` / `sector_board_rows` 的 NULL 回落与盘中
    `live_sector_water` 共用；历史交易日已直接读 `sector_daily.crowd`），三条硬约束：
    - **历史不含当天**：盘中当天的实时 share 不能进分母，否则 crowd 恒等于 1；
    - **不足 `WATER_HISTORY_DAYS` 个已收盘交易日返回 None**：不拿更短窗口凑数，
      也不把「缺数据」当 0（缺就当缺，由调用方给 gap）；
    - **分母 <= 0 返回 None**：除零不产生 inf。

    `history` 按「由近到远」传，只取前 `WATER_HISTORY_DAYS` 个；超出部分忽略。
    """
    return _window_mean(history, WATER_HISTORY_DAYS)


def share_ratio(
    share: Decimal | float | None,
    history: Sequence[Decimal | float],
    *,
    window: int,
) -> Decimal | None:
    """`share ÷ 前 window 个已收盘交易日 share 均值`，精度 `WATER_CROWD_QUANT`。

    `crowd`（window=5）与「自身 30 日水位」（window=30，字段 `sector_water_30`）
    用的是同一个函数，只是窗口不同——两者都是「自身历史基线比」，别各写一套。

    当日 share 或历史基线任一缺失都返回 None（不编造）。返回值是 `Decimal`，
    调用方按自己的序列化需要转 `float`。
    """
    base = _window_mean(history, window)
    if share is None or base is None:
        return None
    return (Decimal(str(share)) / base).quantize(
        WATER_CROWD_QUANT, rounding=ROUND_HALF_UP
    )


def share_crowd(
    share: Decimal | float | None,
    history: Sequence[Decimal | float],
) -> Decimal | None:
    """拥挤度 `crowd = 当日 share ÷ 前 5 个已收盘交易日均值`（`share_ratio` 的 5 日窗口）。"""
    return share_ratio(share, history, window=WATER_HISTORY_DAYS)


def live_sector_water(
    *,
    amounts: Mapping[str, Decimal],
    board_names: Mapping[str, str],
    board_kinds: Mapping[str, str],
    history: Mapping[str, Sequence[Decimal]],
    kind: str = "industry",
    limit: int = 8,
) -> dict:
    """盘中水位：Σ成分股成交额 → share / crowd（与收盘 `sector_daily` 同口径）。

    **share 分母 = 同 kind 全部板块（含动态板块）成交额之和**，与
    `SqlSyncRepository.upsert_sector_daily` 的 `total = Σ amount` 逐字对齐（11-27 实测：
    行业板块本地聚合/收盘 = 0.9999，概念含动态板块 = 1.0311）。分母里含动态板块是必须的：
    概念板块若只按静态板块求和，share 会整体虚高 20%+，收盘切换时断崖式跳变。

    **动态板块自己不给水位**：成分名单每天重算（昨日连板/大盘股这类），对不上当天快照，
    硬算出来的值会让 agent 误判；只借它进分母，那几行照旧 gap。

    **crowd 分母只用已收盘的 `sector_daily` 历史**：盘中当天的实时 share 不能进均值，
    否则 crowd 恒等于 1。历史不足 5 日给 `None` + `crowd_gap`，不编造。
    """
    scoped = {
        board_code: amount
        for board_code, amount in amounts.items()
        if board_kinds.get(board_code) == kind
    }
    denominator = sum(scoped.values(), Decimal(0))

    rows: list[SectorWaterRow] = []
    skipped_dynamic = 0
    for board_code, amount in scoped.items():
        name = board_names.get(board_code) or board_code
        if is_dynamic_board(name):
            skipped_dynamic += 1
            rows.append(
                SectorWaterRow(
                    board_code=board_code,
                    board_name=name,
                    kind=kind,
                    gap=GAP_WATER_DYNAMIC,
                    crowd_gap=GAP_WATER_DYNAMIC,
                )
            )
            continue
        share: Decimal | None = None
        gap: str | None = None
        if denominator > 0:
            share = (amount / denominator).quantize(WATER_SHARE_QUANT, rounding=ROUND_HALF_UP)
        else:
            gap = GAP_WATER_NO_AMOUNT

        shares = tuple(history.get(board_code) or ())
        base = crowd_base(shares)
        crowd = share_crowd(share, shares)
        rows.append(
            SectorWaterRow(
                board_code=board_code,
                board_name=name,
                kind=kind,
                amount=amount,
                share=share,
                crowd=crowd,
                crowd_base=base,
                crowd_days=len(shares),
                gap=gap,
                crowd_gap=None if crowd is not None else GAP_WATER_HISTORY,
            )
        )

    ranked = sorted(
        (row for row in rows if row.share is not None),
        key=lambda row: row.share,
        reverse=True,
    )
    top = [replace(row, rank=index) for index, row in enumerate(ranked[: max(limit, 1)], 1)]
    falling = [row for row in rows if row.share is None]
    return {
        "kind": kind,
        "boards": [row.to_payload() for row in top],
        "falling": [row.to_payload() for row in falling[: max(limit, 1)]],
        "board_count": len(scoped),
        "denominator": jsonable(denominator),
        "history_days": WATER_HISTORY_DAYS,
        "skipped_dynamic": skipped_dynamic,
    }


def live_capture_usable(
    *,
    captured_at: datetime | None,
    now: datetime,
    max_age_seconds: float = DEFAULT_POLL_SECONDS * 2,
) -> bool:
    """某一拍快照现在还能不能当「实时」用。

    盘中最多容忍两拍（`max_age_seconds`，默认 10 分钟）；午休没有新拍卖 90 分钟，
    上午最后一拍仍可读，但**跨过午休**（11:30 之后太久）就失效；15:00 之后到
    `sector_daily` 定格之前沿用最后一拍（上限 `SNAPSHOT_TTL_SECONDS`），保证收盘后
    不会因为「数据太旧」而整段空缺。
    """
    if captured_at is None:
        return False
    captured = to_cn(captured_at)
    moment = to_cn(now)
    if captured.date() != moment.date():
        return False
    age = (moment - captured).total_seconds()
    if age < 0:
        return False
    clock = moment.time()
    if time(11, 30) < clock < time(13, 0):
        return age <= LUNCH_MAX_AGE_SECONDS
    if clock > time(15, 0):
        return age <= SNAPSHOT_TTL_SECONDS
    return age <= max_age_seconds


class SectorLocalReadPort(Protocol):
    """读路径需要的最小能力：拿到「这一拍」与「最近几天的对拍留档」。"""

    def live_snapshot(self, *, now: datetime | None = None) -> SectorFlowSnapshot | None: ...

    async def recon_rows(
        self, *, trade_date: date | None = None, days: int = RECON_KEEP_DAYS
    ) -> list[dict]: ...


def format_reconcile(rows: Sequence[Mapping]) -> dict | None:
    """把对拍留档行拼成读路径的 `reconcile` 字段（没有留档就返回 None，不编造）。"""
    if not rows:
        return None
    latest = rows[0]
    latest_day = latest["trade_date"]
    today_rows = [row for row in rows if row["trade_date"] == latest_day]
    compared = sum(int(row["compared"]) for row in today_rows)
    mismatched = sum(int(row["mismatched"]) for row in today_rows)
    rels = [row["max_rel_diff"] for row in today_rows if row["max_rel_diff"] is not None]
    clean = None if not compared else (compared - mismatched) / compared
    history = [
        {
            "trade_date": row["trade_date"].isoformat()
            if isinstance(row["trade_date"], date)
            else str(row["trade_date"]),
            "kind": row["kind"],
            "compared": int(row["compared"]),
            "mismatched": int(row["mismatched"]),
            "max_rel_diff": row["max_rel_diff"],
        }
        for row in rows
    ]
    return {
        "trade_date": latest_day.isoformat() if isinstance(latest_day, date) else str(latest_day),
        "compared": compared,
        "mismatched": mismatched,
        "max_rel_diff": max(rels) if rels else None,
        "clean_ratio": None if clean is None else round(clean, 4),
        "kinds": {
            row["kind"]: {
                "compared": int(row["compared"]),
                "mismatched": int(row["mismatched"]),
                "max_rel_diff": row["max_rel_diff"],
            }
            for row in today_rows
        },
        "history": history,
    }
