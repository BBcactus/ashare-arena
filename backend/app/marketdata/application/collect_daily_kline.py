"""个股日线采集用例：当日截面走批量快照，历史缺口按代码逐只回补（只补缺）。

口径（见 `docs/data-bootstrap.md`）：
- **主列存不复权原价**，与库里既有历史一致；前复权只作 `adj_*` 派生列，本用例不写；
- **当日截面用批量接口**：交易日收盘后，一次 `clist` 拉全市场当日 OHLC（约 60 个请求），
  替代逐只 `kline/get`（5900 只、0.9s 节流要 1.5 小时）。只补「库里没有」或
  「行是 volume/amount/close=0 的坏占位」的票，已有正常行不重写；
- **历史缺口逐只补**：只对「最新日线落在 [beg, end) 之间」的票逐只拉；更早的（停牌 /
  退市 / 上游缺失）不无限重试，按 `stale_kline` 写进 gap，不伪造 0 值；非快照路径只排队
  `latest < end` 的 backlog，刷新已齐票要显式传 `refresh_current=True`（默认关）；
- **只补缺**：默认 `ON CONFLICT (code, trade_date) DO UPDATE SET amount=excluded.amount
  WHERE kline_daily.amount IS NULL`（P5.4）——混源时腾讯行的 `amount` 恒为 NULL，
  东财恢复后再回补同一段只补成交额，不覆盖 OHLC 等已有列；仅当日快照允许修复
  已知的 0 值占位行（`repair_zero=True`）；腾讯行 `amount IS NULL` 是正常形态，
  不算坏占位（P5.1）。**存量 amount 空洞也走同一条默认 upsert**：当日快照里
  「行正常、只缺 amount」的票单独成批（`_amount_gap`），只补 amount；历史存量
  用 `scripts/backfill_kline_amount.py` 显式回补，触发条件与幂等见
  `docs/data-model.md`；
- **provenance 按行**：写入缓冲按 `source` 分组，一批只含同一个源的行。逐只回补在
  路由切换后会跨源，不能再用「最后一颗票的源」标整批（P5.1）；
- **不写未收盘的当日 K 线**：盘中断点续跑时当根 bar 只是半截，写进去就永久错了；
  批量快照同样只在「目标日=今天 且 已过收盘」时启用；
- **可续跑**：进度就是 `kline_daily` 里已落库的行——中断后重跑，`latest_dates` 已到 end 的
  票不会再被逐只拉；当日批量快照幂等且只有约 60 个请求，重跑代价可忽略。
- **分批提交**：每批落库后按 `commit_every`（默认 1 = 每批）提交，不在一个事务里跑完全场。
  全量回补动辄几十分钟，只在收尾 commit 会让中途被杀前的几百万行全丢，还会长期挂
  `idle in transaction`。中途提交不改变本轮逻辑（`latest` 是循环前的快照，
  `upsert_kline_daily` 是幂等的「补 amount 空洞 / 不覆盖其它列」），只让重跑更便宜。
- **不写/跳过的条件**（"excluded"，按判定顺序）：
  1. 传了 `codes` 时，范围外的代码一律不处理（含快照写入，只写 `codes` 交集）；
  2. 快照分支：`latest >= end`（历史已齐）的票不逐只重拉；`latest < beg` 且不在当日
     快照里的票判停牌/退市（`stale_kline`），当轮不逐只；`latest` 落在「上一交易日..end」
     且快照已覆盖当日的票不重复逐只（`force=True` / 日历不可用时关闭这三条跳过）；
  3. 非快照分支：`latest >= end` 的票不排队，除非显式 `refresh_current=True`；
  4. 单位量级可疑的 bar 不写（`volume_unit_suspect`，见末条）；
  5. 未收盘的当日 bar 不写（见上条）；`source is None` / `securities` 为空时整轮不写，
     只返回 gap。
- **限速**：逐只回补仍按 `throttle` 串行；批量快照只在收盘后跑，不占盘中带宽。
- **单位守卫**（item 181）：`volume` 与 `amount/close` 量级差 20 倍以上（典型是上游按「手」
  给、我们按「股」存）的 bar **不写**，按 `volume_unit_suspect` 写进 gap；不猜、不自动 ×100，
  重采才可能拿到对的值（判据见 `domain/volume_unit.py`）。
"""
from __future__ import annotations

import asyncio
import logging
import time as time_module
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from app.marketdata.domain.source_health import current_source
from app.marketdata.domain.volume_unit import is_volume_unit_suspect, volume_unit_gap
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import MARKET_CLOSE, now_cn, to_beijing_iso, to_cn

if TYPE_CHECKING:
    from app.marketdata.domain.models import DailyBar
    from app.marketdata.domain.ports import (
        DailyKlinePort,
        DailySnapshotPort,
        TradingCalendarPort,
    )

logger = logging.getLogger(__name__)

RepoScope = Callable[[], AbstractAsyncContextManager[object]]

#: `SyncRepository.kline_presence_on` 的返回值：volume / amount / close / source
PresenceRow = tuple[int, Decimal | None, Decimal, str | None]

#: 每攒够这么多行落一次库，中断时已落库的部分不会丢
BATCH_ROWS = 2000
#: 进度日志间隔（只数）
LOG_EVERY = 200

#: 事务保活：逐只回补期间最长多久不提交就要主动 commit 一次（秒）。
#: 2026-12-04 现场：东财全挂时一只也取不到 → `flush()` 不触发 → 读阶段开的事务
#: 挂成 `idle in transaction` 十几分钟，把库里的 `CREATE INDEX CONCURRENTLY` 堵死。
COMMIT_KEEPALIVE_SECONDS = 60.0
#: 定时任务单次运行的默认时间预算（15 分钟）：批量路径通常几十秒跑完，
#: 预算只兜底「批量接口也不可用、退回逐只」的坏情况。
KLINE_TASK_BUDGET_SECONDS = 15 * 60


@dataclass(frozen=True, slots=True)
class DailyKlineCollectResult:
    """一轮日线回补的结果（可直接 to_payload 落日志/接口）。"""

    beg: date
    end: date
    codes: int
    fetched: int
    inserted: int
    skipped: int
    gaps: tuple[str, ...]
    as_of: datetime
    #: 开跑时「需要逐只补」的票数（批量快照能覆盖的当日截面不算在内）
    pending: int = 0
    #: None = 正常跑完；"budget" = 单次时间预算用尽，提前停
    stopped: str | None = None
    #: 当日批量快照实际写入/修复的行数
    snapshot: int = 0
    #: 最新日线早于 beg、本轮不逐只重试的票数（停牌/退市/上游缺失）
    stale: int = 0

    def to_payload(self) -> dict:
        return {
            "beg": self.beg.isoformat(),
            "end": self.end.isoformat(),
            "codes": self.codes,
            "fetched": self.fetched,
            "inserted": self.inserted,
            "skipped": self.skipped,
            "pending": self.pending,
            "stopped": self.stopped,
            "snapshot": self.snapshot,
            "stale": self.stale,
            "gaps": list(self.gaps),
            "as_of": to_beijing_iso(self.as_of),
        }


def _zero_placeholder(
    state: PresenceRow | None,
) -> bool:
    """库里这一行是不是「缺数据当 0」的坏占位（没有行也算要补）。

    `amount IS NULL` 不能一概算坏行：腾讯个股日线本来就不返回成交额（P5 设计稿
    §6 / D5），它的 `NULL` 是正常形态；只有东财（含未标源的历史行）缺 amount
    才说明「本应有却没有」，属于要修的坏占位。
    """
    if state is None:
        return True
    volume, amount, close, source = state
    if volume == 0 or close == 0:
        return True
    if amount is None:
        return source != "tencent"
    return amount == 0


def _amount_gap(
    state: PresenceRow | None,
    bar: DailyBar,
) -> bool:
    """存量行只缺成交额：行本身 OHLC 正常，只是当时那个源没给 amount。

    与 `_zero_placeholder` 的分工：坏占位（没有行 / volume=0 / close=0 / 东财缺
    amount）走整行修复；这里只处理「行是正常的、amount 是 NULL」的混源存量，
    典型是混源回补时先写进来的腾讯行（腾讯日线本来就不返回成交额）。快照条目
    必须带得到 `amount`，否则没有可补的值。
    """
    if state is None or bar.amount is None:
        return False
    volume, amount, close, _source = state
    return (
        amount is None
        and volume > 0
        and close > 0
        and not _zero_placeholder(state)
    )


class CollectDailyKline:
    """个股日线回补/增量用例（bootstrap 与每日 15:10 定时任务共用）。

    `snapshot`（`DailySnapshotPort | None`）语义：**`None` = 显式不启用当日批量快照**
    （容器在主源不是东财时没有等价 clist 能力），只走逐只回补；它不是「快照返回空」，
    不写 `daily_snapshot:*` gap，也不因此跳过逐只路径。传了端口才在「目标日=今天、
    已过收盘、日历确认是交易日」时尝试批量快照，失败再退回逐只。
    """

    def __init__(
        self,
        source: DailyKlinePort | None,
        repo_scope: RepoScope,
        *,
        throttle: float = 0.9,
        batch_rows: int = BATCH_ROWS,
        commit_every: int = 1,
        snapshot: DailySnapshotPort | None = None,
        calendar: TradingCalendarPort | None = None,
        clock: Callable[[], float] = time_module.monotonic,
    ) -> None:
        self._source = source
        self._repo_scope = repo_scope
        self._throttle = max(0.0, throttle)
        self._batch_rows = max(1, batch_rows)
        # 每落多少批提交一次：默认 1 = 每批都提交。全量回补 5900 只若只在收尾提交，
        # 中途挂掉/被杀就前功尽弃（实测 38 分钟、415 万行全丢，库内一直是 0 行），
        # 而且 `idle in transaction` 会挂很久，autovacuum 收不回死元组、结束时一次性
        # 刷巨量 WAL。中途提交只影响「重跑」不影响本轮逻辑：`latest` 是循环前一次
        # 读的快照，`upsert_kline_daily` 幂等（只补 amount 空洞、不覆盖其它列），
        # 重复提交安全。
        self._commit_every = max(1, commit_every)
        self._snapshot = snapshot
        self._calendar = calendar
        # 预算用的时钟单独可注入：单测用假时钟模拟「跑到第 N 只被中断」
        self._clock = clock

    async def execute(
        self,
        *,
        beg: date,
        end: date,
        codes: Sequence[str] | None = None,
        now: datetime | None = None,
        budget_seconds: float | None = None,
        throttle: float | None = None,
        force: bool = False,
        refresh_current: bool = False,
    ) -> DailyKlineCollectResult:
        started = self._clock()
        as_of = now or now_cn()
        cn_now = to_cn(as_of)
        gaps: list[str] = []
        # 逐只之间的节流：本次调用可覆盖构造时的默认值（`bootstrap_history --throttle`），
        # 不传则沿用容器里配置的 0.9s。
        sleep_seconds = self._throttle if throttle is None else max(0.0, throttle)
        if self._source is None:
            return self._result(beg, end, 0, 0, 0, 0, ("未配置行情源，无法回补日线",), as_of)

        async with self._repo_scope() as repo:
            universe = (
                list(codes)
                if codes is not None
                else list(await repo.active_security_codes())  # type: ignore[attr-defined]
            )
            if not universe:
                return self._result(
                    beg, end, 0, 0, 0, 0, ("securities 里没有 active 代码，先初始化证券主数据",), as_of
                )

            latest = await repo.kline_latest_dates(universe)  # type: ignore[attr-defined]
            #: 快照写入**之前**的历史进度。快照只补当日一根，不能拿它冒充「历史已齐」
            #: （issue #240：空库收盘后跑 bootstrap，所有票被标成已到 end，历史整段空转）。
            latest_before = dict(latest)
            # 读阶段到此为止：下面全是上游 I/O（当日快照分页 / 日历 / 逐只），
            # 分钟级起步，不能让这条读事务一直开着（挡 DDL/autovacuum，见 2026-12-04 现场）。
            await repo.commit()  # type: ignore[attr-defined]
            snapshot_used = False
            snapshot_fetched = 0
            snapshot_written = 0
            #: 快照实际覆盖到的代码（用于判断「只差当天」的票无需再逐只请求）
            snapshot_codes: set[str] = set()
            #: 单位可疑、拒绝写入的 bar（最后统一报进 gap）
            suspect: list[DailyBar] = []

            # 当日截面：只在一个很窄的条件成立时用批量接口——目标日就是今天、
            # 已过收盘、且日历确认今天是交易日。盘中 / 历史回补 / 节假日手动跑
            # 都不能用「最新快照」冒充某个交易日的收盘数据。
            if (
                self._snapshot is not None
                and end == cn_now.date()
                and cn_now.time() >= MARKET_CLOSE
                and await self._is_trading_day(end, as_of, gaps)
            ):
                try:
                    snapshot = await self._snapshot.get_daily_snapshot(end)
                except Exception as exc:  # noqa: BLE001 — 快照失败退回逐只，不把任务打挂
                    logger.warning("当日日线快照失败，退回逐只回补: %s: %s", type(exc).__name__, exc)
                    gaps.append(f"daily_snapshot:fetch_failed:{type(exc).__name__}: {exc}")
                else:
                    if snapshot.bars:
                        snapshot_used = True
                        snapshot_fetched = len(snapshot.bars)
                        snapshot_codes = {bar.code for bar in snapshot.bars}
                        if snapshot.failed_pages or snapshot.truncated:
                            gaps.append(
                                f"daily_snapshot:partial:pages={snapshot.pages},"
                                f"failed={len(snapshot.failed_pages)},"
                                f"truncated={str(snapshot.truncated).lower()}"
                            )
                        presence = await repo.kline_presence_on(end)  # type: ignore[attr-defined]
                        # 传了 codes 就只写这个范围（脚本/修复用的定向回补不该顺手写全市场）
                        scope = set(universe) if codes is not None else None
                        in_scope = [
                            bar
                            for bar in snapshot.bars
                            if scope is None or bar.code in scope
                        ]
                        # ① 坏占位（没有行 / 0 值）：整行修复；
                        # ② 存量混源行只缺 amount（OHLC 正常，腾讯行 amount 恒 NULL）：
                        #    走默认 upsert 只补 amount，不碰 OHLC/volume/source。
                        repair = [
                            bar
                            for bar in in_scope
                            if _zero_placeholder(presence.get(bar.code))
                        ]
                        fill_amount = [
                            bar
                            for bar in in_scope
                            if _amount_gap(presence.get(bar.code), bar)
                        ]
                        # 单位守卫：量级不对的 bar 不写（写进去就是 100 倍的错），改报 gap
                        suspect.extend(
                            bar
                            for bar in (*repair, *fill_amount)
                            if is_volume_unit_suspect(bar.volume, bar.close, bar.amount)
                        )
                        repair = [
                            bar
                            for bar in repair
                            if not is_volume_unit_suspect(bar.volume, bar.close, bar.amount)
                        ]
                        fill_amount = [
                            bar
                            for bar in fill_amount
                            if not is_volume_unit_suspect(bar.volume, bar.close, bar.amount)
                        ]
                        if repair:
                            snapshot_written += await repo.upsert_kline_daily(  # type: ignore[attr-defined]
                                repair,
                                ingested_at=as_of,
                                repair_zero=True,
                                source=current_source(),
                            )
                        if fill_amount:
                            snapshot_written += await repo.upsert_kline_daily(  # type: ignore[attr-defined]
                                fill_amount,
                                ingested_at=as_of,
                                source=current_source(),
                            )
                        logger.info(
                            "日线快照 %s：上游 %d 行，库内需补 %d 行"
                            "（坏占位 %d / 只缺成交额 %d），写入 %d 行",
                            end,
                            snapshot_fetched,
                            len(repair) + len(fill_amount),
                            len(repair),
                            len(fill_amount),
                            snapshot_written,
                        )
                        # 快照写入单独提交：否则这批写事务要等逐只循环第一次 flush 才提交，
                        # 而逐只循环在源全挂时可以一只都不写、跑满整轮预算。
                        if snapshot_written:
                            await repo.commit()  # type: ignore[attr-defined]
                    else:
                        gaps.append("daily_snapshot:empty")

            stale: list[str] = []
            if snapshot_used:
                # 快照只补「当日这一根」，判断还要不要逐只回补必须用**快照前**的
                # `latest_before`（issue #240）：
                # - latest >= end：历史已齐，快照不写、也不逐只拉；
                # - latest == 上一交易日：只差当天，快照补上即可，不重复逐只请求；
                # - latest 更早 / 从无数据：窗口内还有缺口，继续逐只回补（空库也在此列，
                #   不能因为日期小于 beg 就当成停牌）；
                # - latest < beg 且不在快照里：停牌/退市，记 stale，不每天重试。
                #
                # `force=True`（bootstrap 历史回补）或日历不可用（拿不到上一交易日）时，
                # 关闭上面所有「跳过」优化：所有 latest < end 的票都进逐只回补。
                # 旧版曾把快照票统一标成 latest=end，旧伤库的形状恰好是
                # 「只有上一交易日一行 + 快照里有」——不 force 会被永久排除。
                prev_day = await self._previous_trading_day(end)
                conservative = force or prev_day is None
                universe_set = set(universe)
                if conservative:
                    # `force=True` 或日历不可用：**不看 `latest` 过滤**，整个 universe 都进逐只回补。
                    # 旧伤库的形状是「只有当天一行、latest == end、历史全空」，按 latest < end
                    # 过滤会让 force 也什么都补不到（#240 根因）；日历不可用时同样拿不到
                    # 「上一交易日」，不能据此判「只差当天」。
                    stale_codes: set[str] = set()
                    ordered = sorted(universe)
                else:
                    stale_codes = {
                        code
                        for code in universe
                        if (latest_date := latest_before.get(code)) is not None
                        and latest_date < beg
                        and code not in snapshot_codes
                    }
                    # 上市/复牌很晚的票：窗口内本来就没有历史（latest < beg），今天由快照补上，
                    # 无需为了一个空窗口逐只打上游。
                    snapshot_covered = {
                        code
                        for code in snapshot_codes & universe_set
                        if (latest_date := latest_before.get(code)) is not None
                        and latest_date < beg
                    }
                    ordered = sorted(
                        code
                        for code in universe
                        if code not in stale_codes
                        and code not in snapshot_covered
                        and (latest_before.get(code) or date.min) < end
                        and not (
                            prev_day is not None
                            and code in snapshot_codes
                            and (latest_date := latest_before.get(code)) is not None
                            and prev_day <= latest_date < end
                        )
                    )
                stale = sorted(stale_codes)
                if stale:
                    sample = "、".join(stale[:5])
                    gaps.append(
                        f"stale_kline:{len(stale)} 只最新日线早于 {beg.isoformat()}"
                        f"（停牌/退市/上游缺失），本轮不逐只重试；样例 {sample}"
                    )
                pending = len(ordered)
            else:
                # 批量快照不可用（历史回补 / 盘中 / 快照故障）：只排队 `latest < end`
                # 的 backlog。已经到 end 的票再逐只请求一遍纯属浪费（一轮几千次上游
                # 调用，换回 0 行新数据）；确需刷新已齐票（怀疑库内值脏）才显式传
                # `refresh_current=True`，默认关闭。
                backlog = [
                    code for code in universe if (latest.get(code) or date.min) < end
                ]
                if refresh_current:
                    backlog_set = set(backlog)
                    ordered = backlog + [
                        code for code in universe if code not in backlog_set
                    ]
                else:
                    ordered = backlog
                pending = len(backlog)

            fetched = snapshot_fetched
            inserted = snapshot_written
            skipped = 0
            stopped: str | None = None
            #: 按来源分组的待写缓冲。逐只回补时可能切成不同源（P5 混源），
            #: 一批只能有一个 `source`，所以绝不能把不同源的行混在同一批里：
            #: 旧实现用「最后一颗票的源」标整批，混源后前面的行会 provenance 错标。
            buffers: dict[str | None, list[DailyBar]] = {}
            #: 已落库的批次数 / 已随 commit 落盘的批次数（快照那一次不算：它和后续批次
            #: 共用一个 session，随下一批 commit 一起提交）
            batches = 0
            committed = 0

            async def flush(source: str | None) -> int:
                """把某个源的缓冲落成一批，并按 `commit_every` 决定是否提交。"""
                nonlocal batches, committed
                rows = buffers.pop(source, None)
                if not rows:
                    return 0
                written = await repo.upsert_kline_daily(  # type: ignore[attr-defined]
                    rows, ingested_at=as_of, source=source
                )
                batches += 1
                if batches - committed >= self._commit_every:
                    await repo.commit()  # type: ignore[attr-defined]
                    committed = batches
                return written
            # 保活用墙钟，不占预算用的注入时钟（单测的假时钟按调用次数跳数）
            last_commit_at = time_module.monotonic()
            for index, code in enumerate(ordered, start=1):
                if budget_seconds is not None and self._clock() - started >= budget_seconds:
                    stopped = "budget"
                    logger.warning(
                        "日线回补触发单次预算 %.0fs，停在 %d/%d（剩余 %d 只下一轮继续）",
                        budget_seconds,
                        index - 1,
                        len(ordered),
                        len(ordered) - index + 1,
                    )
                    break
                try:
                    bars = await self._source.get_daily_kline(code, beg, end)
                except DataUnavailable as exc:
                    gaps.append(f"{code}: {exc}")
                    bars = []
                except Exception as exc:  # noqa: BLE001 - 单只失败不拖垮整轮回补
                    logger.warning("日线回补失败 %s: %s", code, exc)
                    gaps.append(f"{code}: {exc}")
                    bars = []

                bar_source = current_source()
                for bar in bars:
                    if bar.trade_date > as_of.date():
                        skipped += 1
                        continue
                    if bar.trade_date == as_of.date() and cn_now.time() < MARKET_CLOSE:
                        # 当日还没收盘：这半根 bar 写进去就再也改不回来了
                        skipped += 1
                        continue
                    if is_volume_unit_suspect(bar.volume, bar.close, bar.amount):
                        # 单位明显不对（按手入库那类）：不写、不猜，报 gap 等人收
                        suspect.append(bar)
                        continue
                    buffers.setdefault(bar_source, []).append(bar)

                fetched += len(bars)
                # 只按当前源那一组判断阈值：切源时各组的行不会互相掺和，
                # 真正写入时 `source` 与行内每一根 bar 的实际来源一一对应。
                group = buffers.get(bar_source)
                if group is not None and len(group) >= self._batch_rows:
                    inserted += await flush(bar_source)
                if index % LOG_EVERY == 0:
                    logger.info(
                        "日线回补进度 %d/%d，已取 %d 行，新增 %d 行",
                        index,
                        len(ordered),
                        fetched,
                        inserted,
                    )
                if sleep_seconds and index < len(ordered):
                    await asyncio.sleep(sleep_seconds)
                # 事务保活：一批都没写（上游全挂/全跳过）时也不能让事务挂着。
                # 空提交代价可忽略；有 pending 写入时等价于 flush 后的 commit。
                if time_module.monotonic() - last_commit_at >= COMMIT_KEEPALIVE_SECONDS:
                    await repo.commit()  # type: ignore[attr-defined]
                    committed = batches
                    last_commit_at = time_module.monotonic()

            for source in list(buffers):
                inserted += await flush(source)
            if batches > committed:
                # 收尾的零头批也要落盘：否则「预算用尽 / 进程被杀」时最后一批白拿
                await repo.commit()  # type: ignore[attr-defined]

            if suspect:
                sample = "、".join(
                    f"{bar.code} {bar.trade_date.isoformat()}" for bar in suspect[:5]
                )
                logger.warning(
                    "日线单位可疑 %d 根，已拒绝写入（疑似按手入库）：%s", len(suspect), sample
                )
                gaps.append(volume_unit_gap(len(suspect), sample, fetched))

        return self._result(
            beg,
            end,
            len(universe),
            fetched,
            inserted,
            skipped,
            tuple(gaps),
            as_of,
            pending=pending,
            stopped=stopped,
            snapshot=snapshot_written,
            stale=len(stale),
        )

    async def _previous_trading_day(self, day: date) -> date | None:
        """`day` 之前最近的交易日；日历不可用返回 None（保守：按需要回补处理）。"""
        if self._calendar is None:
            return None
        try:
            calendar = await self._calendar.get_calendar()
            return calendar.prev_trading_day(day)
        except Exception as exc:  # noqa: BLE001 — 只影响「只差当天」的跳过优化
            logger.warning("日线快照拿不到上一交易日，保守逐只回补: %s", exc)
            return None

    async def _is_trading_day(
        self, day: date, as_of: datetime, gaps: list[str]
    ) -> bool:
        """批量快照前的交易日校验：日历不可用就宁可退回逐只，也不冒险写错日期。"""
        if self._calendar is None:
            return False
        try:
            calendar = await self._calendar.get_calendar()
            return calendar.is_trading_day(day, today=to_cn(as_of).date())
        except Exception as exc:  # noqa: BLE001 — 日历不可用只影响批量路径
            logger.warning("日线快照交易日历不可用，退回逐只回补: %s", exc)
            gaps.append(f"daily_snapshot:calendar_unavailable:{type(exc).__name__}")
            return False

    @staticmethod
    def _result(
        beg: date,
        end: date,
        codes: int,
        fetched: int,
        inserted: int,
        skipped: int,
        gaps: tuple[str, ...],
        as_of: datetime,
        *,
        pending: int = 0,
        stopped: str | None = None,
        snapshot: int = 0,
        stale: int = 0,
    ) -> DailyKlineCollectResult:
        return DailyKlineCollectResult(
            beg=beg,
            end=end,
            codes=codes,
            fetched=fetched,
            inserted=inserted,
            skipped=skipped,
            gaps=gaps,
            as_of=as_of,
            pending=pending,
            stopped=stopped,
            snapshot=snapshot,
            stale=stale,
        )
