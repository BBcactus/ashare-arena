"""候选池用例（analysis 域）。

链路：读 marketdata 当日事实 → domain 打分 → 覆盖写 ``candidates``。
**计算时点**：``zt_pool`` 15:05 后才完整（``ZT_POOL_READY``），盘后调用 ``RefreshCandidates``；
盘中调用只会得到半日榜单，且 ``emotion_daily`` 可能还没算出来，此时返回 gap 不写脏数据。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Any, Protocol

from app.analysis.domain import scoring as domain_scoring
from app.analysis.domain.scoring import ENGINE_VERSION, ROLES, score_rows
from app.shared.kernel.errors import InvalidArgument, NotFound
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import ZT_POOL_READY, snapshot_as_of, to_beijing_iso

logger = logging.getLogger(__name__)

EVIDENCE = (
    "候选池=涨停池 8 维打分（概念/行业/封单/时间/高度/封板/换手/市值）+ 资金流附加分"
    "（≤6）+ 龙虎榜附加分（≤10，净买占上榜成交额≥5%；当日榜 20:30 后纳入，15:35 首评为未发布态）；"
    "概念取该票当日最强概念、按占当日最强概念的比例计分；"
    "主板(60/00)且非 ST 才纳入；引擎版本 "
    + ENGINE_VERSION
)


@dataclass(frozen=True, slots=True)
class CandidateSource:
    """某交易日打分所需的全部事实，由 infrastructure 一次装配。"""

    max_board: int
    sector_counts: dict[str, int]
    rows: list[dict[str, Any]] = field(default_factory=list)
    #: 概念 board_code → 当日该概念内涨停家数（只含参与打分的概念）。
    concept_counts: dict[str, int] = field(default_factory=dict)
    #: 当日龙虎榜是否已落库。False 时每行 ``lhb={"published": False}``（15:35 首评必为 False），
    #: True 时按「上榜 dict / 未上榜 None」装配——三态语义见 ``domain/scoring.score_lhb``。
    lhb_published: bool = True


class CandidateSourcePort(Protocol):
    """读 marketdata 事实的 port；实现见 infrastructure/repository.py。"""

    async def load(
        self, trade_date: date, *, concept_as_of: date | None = None
    ) -> CandidateSource | None:
        """返回 None 表示当日还没有情绪数据（未收盘/未采集），调用方不得写库。

        ``concept_as_of``：历史日补扫时改用该日 as-of 的概念成分快照
        （``snapshot_date``，由 ``LhbBackfillPort.concept_snapshot_as_of`` 选出）；
        None = 当前 ``sector_member`` 成分（首评与今天重评的既有语义）。
        不传快照就用当前成分倒填历史日，概念维会被成分周更静默改写。
        """
        ...


class CandidateRepositoryPort(Protocol):
    async def replace(self, trade_date: date, items: list[dict[str, Any]]) -> int: ...

    async def list(self, trade_date: date, role: str | None = None) -> list[dict[str, Any]]: ...

    async def get(self, trade_date: date, code: str) -> dict[str, Any] | None: ...

    async def latest_trade_date(self) -> date | None: ...

    async def scored_at(self, trade_date: date) -> datetime | None:
        """该日候选的实际写库时刻（最近一次打分/重评分的 ingested_at）。"""
        ...

    async def commit(self) -> None: ...


class RefreshCandidates:
    """重算某交易日候选池（覆盖式，可反复执行）。"""

    def __init__(self, source: CandidateSourcePort, repository: CandidateRepositoryPort) -> None:
        self._source = source
        self._repository = repository

    async def execute(
        self, trade_date: date, *, concept_as_of: date | None = None
    ) -> dict[str, Any]:
        source = await self._source.load(trade_date, concept_as_of=concept_as_of)
        if source is None:
            return {
                "trade_date": trade_date.isoformat(),
                "scored": 0,
                "saved": 0,
                "engine_version": ENGINE_VERSION,
                "gap": "当日 emotion_daily 未就绪（涨停池/情绪需 15:05 后计算），候选池未生成",
            }

        items = score_rows(
            source.rows, source.max_board, source.sector_counts, source.concept_counts
        )
        saved = await self._repository.replace(trade_date, items)
        await self._repository.commit()
        return {
            "trade_date": trade_date.isoformat(),
            "scored": len(items),
            "saved": saved,
            "engine_version": ENGINE_VERSION,
            # False = 当日龙虎榜未发布（15:35 首评常态），分数不含 LHB 附加分；
            # 20:30 的 candidate-rescore 在「primary 已发布」后重评分覆盖（含晚到补扫）。
            "lhb_published": source.lhb_published,
            "gap": None,
        }


#: 20:30 重评分的晚到补扫窗口：最近 N 个**已发布**（存在 primary 行、且无未收口
#: lhb partial 缺口行，与评分 `lhb_published` 同判据，C 路线评审 F1）的 LHB 交易日
#: （不含当天）。只有非 primary 行或半页落库未收口的日期不占窗口位（评分侧也不认它「已发布」）。
#: 为什么是 3：实测晚到最深为次一交易日（2026-12-01 的榜 12-02 12:46 才落库），
#: 窗口 3 覆盖「隔一个交易日才发现」与连续几天进程停机的补算；更晚到的（超出窗口）
#: 不在任务里兜底，走人工 `python -m scripts.backfill_candidates_ratio`。
LHB_BACKFILL_WINDOW_DAYS = 3

#: 补扫选 as-of 概念成分快照的**稳定锚点**：交易日 15:35 的计划首评时点
#: （与 `main.py` 的 `candidate-score` 计划时点一致）。**稳定锚点，重复补扫不变**：
#: 补扫是覆盖重写，`candidates.ingested_at`（候选写库时刻 `scored_at`）会被推进到补扫
#: 时刻；若拿它当锚点，第二次补扫（该日 LHB 被顺带日重放 / 人工重同步再次判 stale）会
#: 选到「首评 → 第一次补扫」之间新归档的周更快照，再次改写历史日概念维（复评用真链路
#: 复现：二次补扫 600002 concept 0→14）。锚点固定为交易日的计划首评时点后，同一交易日
#: 任意次补扫都选同一份快照，幂等。**已登记边界**：首评因停机实际晚于 16:00 的周更快照
#: 时，该日仍按 15:35 近似（会选到更早的一份快照，与「假如按时首评」的口径一致偏差），
#: 见 `docs/collection-schedule.md`。
LHB_BACKFILL_ANCHOR_TIME = time(15, 35)


class LhbBackfillPort(Protocol):
    """补扫窗口的只读事实：LHB 落库状态（primary 判据）+ 候选评分时刻 + as-of 成分快照。

    实现见 `infrastructure/repository.py` 的 ``SqlLhbBackfillRepository``（跨域只读
    ``lhb_record`` / ``sector_member_snapshot*`` 走 ``table()`` 投影，不 import 对端 ORM）。
    """

    async def recent_lhb_dates(self, *, before: date, limit: int) -> list[date]:
        """最近 limit 个**已发布**（存在 primary 行、无未收口 lhb partial 缺口行）
        的 LHB 交易日，严格早于 before、倒序。"""
        ...

    async def lhb_primary_published_at(self, trade_date: date) -> datetime | None:
        """该日榜单发布时刻 = primary 记录 max(ingested_at)；None = 未发布（无
        primary 行，或存在未收口的 lhb partial 缺口行）。

        与评分侧 ``lhb_published`` 同一判据（存在 primary 行**且**无未收口的
        ``market_data_gap`` lhb partial 行，C 路线评审 F1）：只有非 primary 行、或
        半页落库缺口未收口的日子视为**未发布**——不能拿「任意行 landed」过门禁后
        按未发布态重写并记成功。
        """
        ...

    async def candidates_scored_at(self, trade_date: date) -> datetime | None:
        """该日候选的写库时刻（max(ingested_at)）；None = 该日尚无候选行。"""
        ...

    async def concept_snapshot_as_of(self, *, trade_date: date) -> date | None:
        """该交易日 **15:35 计划首评时点**（``LHB_BACKFILL_ANCHOR_TIME``）可用的最近一份
        **完整**概念成分快照的 ``snapshot_date``。

        锚点是交易日的固定墙上时间，不是候选写库时刻 ``scored_at``——补扫会推进
        ``scored_at``，用它当锚点会让第二次补扫选到更新的周更快照、再次改写历史日
        概念维（F9：稳定锚点，重复补扫不漂移）。

        完整性口径同 marketdata 的 ``sector_history.local_sector_water``：同一
        ``snapshot_date``、kind=concept 的 batch 行 ``expected_boards`` 全部一致，
        且 concept 板块数 = 该值（>0）。不完整（上游分批刷新中途）的快照不可选。
        返回 None = 没有可用快照——补扫跳过（no_snapshot），禁止用当前成分倒填。
        """
        ...


class RefreshDayPort(Protocol):
    """`refresh(day, concept_as_of=...)`：重算并覆盖写某日候选。

    生产实现是 ``RefreshCandidates.execute``；测试注入假实现记录参数/模拟异常。
    """

    async def __call__(
        self, trade_date: date, *, concept_as_of: date | None = None
    ) -> dict[str, Any]: ...


def _day_entry(
    target: date,
    *,
    scope: str,
    outcome: str,
    reason: str,
    scored_at: datetime | None = None,
    scored_at_before: datetime | None = None,
    scored_at_after: datetime | None = None,
    published_at: datetime | None = None,
    result: dict[str, Any] | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """补扫报告的单日条目：哪一天、为什么重算/跳过/失败、重算行数。

    ``scored_at`` 与 ``scored_at_after`` 同义（重算后的写库时刻），保留前者兼容旧
    消费方；``scored_at_before`` 是触发本次重算的候选写库时刻——**只作报告字段**：
    补扫选 as-of 成分快照的锚点是交易日的 15:35 计划首评时点（``LHB_BACKFILL_ANCHOR_TIME``），
    不用它（否则二次补扫会随写库时刻漂移）。跳过的日子两者都等于观测到的当前值。
    """
    entry: dict[str, Any] = {
        "trade_date": target.isoformat(),
        "scope": scope,
        "outcome": outcome,
        "reason": reason,
        "scored_at": to_beijing_iso(scored_at),
        "scored_at_before": to_beijing_iso(scored_at_before),
        "scored_at_after": to_beijing_iso(scored_at_after),
        "lhb_published_at": to_beijing_iso(published_at),
    }
    if result is not None:
        entry["scored"] = result.get("scored")
        entry["saved"] = result.get("saved")
        if result.get("gap"):
            entry["gap"] = result["gap"]
    if error is not None:
        entry["error"] = error
    return entry


async def rescore_candidates_after_lhb(
    day: date,
    *,
    lhb: LhbBackfillPort,
    refresh: RefreshDayPort,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """20:30 候选重评分：当日已发布就覆盖重算，并补扫最近 N 个已发布 LHB 交易日的晚到榜。

    为什么补扫：LHB 采集窗口 17:00–20:00，但个别交易日会晚到（2026-12-01 的榜
    12-02 12:46 才落库）。旧实现只看当天、skip 即记当日完成，晚到日的候选永久停在
    15:35 的「未发布态」0 分。现在每次运行都补扫最近 ``LHB_BACKFILL_WINDOW_DAYS`` 个
    已发布 LHB 交易日（严格早于今天）：该日有 primary 行且无未收口 partial 缺口、
    且候选 ``scored_at`` 早于
    该日 primary 的 ``max(ingested_at)``（= 15:35 首评时榜单还没纳入）才覆盖重算；
    已经纳入过的（``scored_at`` 不早于发布时刻）保持不动——不做无谓 delete+insert。

    **历史日重算必须用「交易日 15:35 计划首评时点的 as-of 概念成分快照」**（F1/F9）：
    ``RefreshCandidates`` 是整行重算，若概念维沿用当前 ``sector_member``（每周更新），
    跨过成分周更的补扫会把历史日的概念分静默改写（实测 12-02 重算 45/73 行 concept
    变化）。补扫日向端口要 ``concept_snapshot_as_of(trade_date=target)``：锚点固定为该
    交易日的 15:35（``LHB_BACKFILL_ANCHOR_TIME``），**不随补扫写库时刻漂移**——用
    ``scored_at`` 当锚点时，第二次补扫（该日 LHB 被顺带日重放再次判 stale）会选到期间
    新归档的周更快照、再次改写概念维（复评实测二次补扫 600002 concept 0→14）。无快照 →
    ``reason="no_snapshot"`` 跳过、不重写；有 → 以该 ``snapshot_date`` 为
    ``concept_as_of`` 传给 ``refresh``。今天分支不用历史快照（今天就是最新观测日）。
    条目的 ``scored_at_before`` 只是报告字段（触发本次重算的候选写库时刻），不参与选快照。

    从未评分（``scored_at=None``）的补扫日 → ``reason="never_scored"`` 保持跳过：稳定
    锚点后技术上能选出「假如当日 15:35 首评」的快照，但该日没有首评基线，补建等于新建
    历史候选行（含非概念维的整体口径），超出晚到兜底职责；补建走 `system.data_repair` /
    人工 `scripts.backfill_candidates_ratio`。

    「已发布」判据统一为**存在 primary 行、且无未收口 lhb partial 缺口行**
    （与评分侧 ``lhb_published`` 一致，C 路线评审 F1/第 3 轮 P3 同步措辞）：
    某日只剩非 primary 行、或半页落库未收口时视为未发布、不重写，记 ``reason="unpublished"``，
    不再出现「landed=True 却按未发布态重写」的假成功。

    **按日隔离（F2）**：今天的重算与每个补扫日各自 ``try/except``——单日异常记
    ``outcome="error"`` 条目（含 ``error="<类型>: <消息>"``）与 ``logger.exception`` 后
    继续后面的日，整体标 ``partial=True``，不让单日异常冒泡成任务失败（调度器每 20s
    重跑整个任务会反复重写今天、并卡住排在后面的补扫日）。**但全盘失败不能记 ok
    （F10）**：本轮至少尝试了一个日、且**所有**尝试的日（``refreshed`` / ``gap`` /
    ``error``）都是 ``error`` 时，结果加顶层 ``failure``——调度器据此把 task_run 记
    error（``_terminal_failure``）并置 ``_done``、**不会** 20s 重跑；混合成功/失败
    只记 ``partial=True``、不加 ``failure``。

    ``RefreshCandidates`` 返回 ``gap``（数据未就绪、一行未写）的日子记
    ``outcome="gap"``，不进 ``refreshed``，日志点名 gap 文案——不把「什么都没写」
    表达成「已重算」（F3）。

    今天没发布不挡补扫：两条支路各自判定。紧急止血闸 ``LHB_BONUS_ENABLED=False``
    时整体跳过（含补扫），一次端口查询都不发。真库写操作由调用方注入的 ``refresh``
    决定（生产是 ``RefreshCandidates.execute``，测试用假实现），与 20:30 同一路径、幂等。
    """
    emit = log or (lambda message: logger.info("%s", message))
    if not domain_scoring.LHB_BONUS_ENABLED:
        emit(
            f"candidate-rescore skipped: {day.isoformat()} LHB 计分已关闭"
            "（LHB_BONUS_ENABLED=False），不重写任何候选"
        )
        return {"trade_date": day.isoformat(), "skipped": "lhb_bonus_disabled", "days": []}

    days: list[dict[str, Any]] = []

    # 当天：保持 15:35 首评后的既有语义——primary 已发布就覆盖重评（首评必早于发布）。
    # 今天不用历史成分快照：今天就是最新观测日，当前成分即当日口径。
    try:
        today_published_at = await lhb.lhb_primary_published_at(day)
        if today_published_at is None:
            days.append(_day_entry(day, scope="today", outcome="skipped", reason="unpublished"))
            emit(
                f"candidate-rescore skipped: {day.isoformat()} 龙虎榜未发布（无 primary 记录，"
                "未落库或只有非 primary 行），保留 15:35 首评结果"
            )
        else:
            scored_at_before = await lhb.candidates_scored_at(day)
            result = await refresh(day)
            scored_at_after = await lhb.candidates_scored_at(day)
            if result.get("gap"):
                days.append(
                    _day_entry(
                        day,
                        scope="today",
                        outcome="gap",
                        reason="gap",
                        scored_at=scored_at_after,
                        scored_at_before=scored_at_before,
                        scored_at_after=scored_at_after,
                        published_at=today_published_at,
                        result=result,
                    )
                )
                emit(
                    f"candidate-rescore: {day.isoformat()} 龙虎榜已发布，但候选数据未就绪"
                    f"（{result['gap']}），未写库"
                )
            else:
                days.append(
                    _day_entry(
                        day,
                        scope="today",
                        outcome="refreshed",
                        reason="landed",
                        scored_at=scored_at_after,
                        scored_at_before=scored_at_before,
                        scored_at_after=scored_at_after,
                        published_at=today_published_at,
                        result=result,
                    )
                )
                emit(
                    f"candidate-rescore: {day.isoformat()} 龙虎榜已发布"
                    f"（{to_beijing_iso(today_published_at)}），覆盖重算 {result.get('saved')} 行"
                )
    except Exception as exc:  # 单日隔离：记录后继续补扫，不让整任务失败
        days.append(
            _day_entry(
                day,
                scope="today",
                outcome="error",
                reason="error",
                error=f"{type(exc).__name__}: {exc}",
            )
        )
        logger.exception("candidate-rescore: %s 重算失败（已隔离，继续补扫）", day)
        emit(f"candidate-rescore: {day.isoformat()} 重算失败（{type(exc).__name__}: {exc}），已隔离")

    # 晚到补扫：最近 N 个已发布 LHB 交易日（不含今天），逐日隔离异常。
    for target in await lhb.recent_lhb_dates(before=day, limit=LHB_BACKFILL_WINDOW_DAYS):
        try:
            published_at = await lhb.lhb_primary_published_at(target)
            if published_at is None:
                days.append(
                    _day_entry(
                        target, scope="backfill", outcome="skipped", reason="unpublished"
                    )
                )
                emit(
                    f"candidate-rescore 补扫跳过: {target.isoformat()} 无 primary 记录"
                    "（未发布，可能只有非 primary 行），不重写"
                )
                continue
            scored_at_before = await lhb.candidates_scored_at(target)
            if scored_at_before is None:
                days.append(
                    _day_entry(
                        target,
                        scope="backfill",
                        outcome="skipped",
                        reason="never_scored",
                        published_at=published_at,
                    )
                )
                emit(
                    f"candidate-rescore 补扫跳过: {target.isoformat()} 当日从未评分"
                    "（无首评基线），保持跳过；补建历史候选走 data_repair / "
                    "scripts.backfill_candidates_ratio（人工路径仍是当前成分口径）"
                )
                continue
            if scored_at_before >= published_at:
                days.append(
                    _day_entry(
                        target,
                        scope="backfill",
                        outcome="skipped",
                        reason="fresh",
                        scored_at=scored_at_before,
                        scored_at_before=scored_at_before,
                        published_at=published_at,
                    )
                )
                emit(
                    f"candidate-rescore 补扫: {target.isoformat()} 候选评分"
                    f"（{to_beijing_iso(scored_at_before)}）不早于榜单落库"
                    f"（{to_beijing_iso(published_at)}），无需重算"
                )
                continue
            # F9：稳定锚点 = 该交易日的 15:35 计划首评时点；scored_at_before 只作报告字段。
            concept_as_of = await lhb.concept_snapshot_as_of(trade_date=target)
            if concept_as_of is None:
                days.append(
                    _day_entry(
                        target,
                        scope="backfill",
                        outcome="skipped",
                        reason="no_snapshot",
                        scored_at=scored_at_before,
                        scored_at_before=scored_at_before,
                        published_at=published_at,
                    )
                )
                emit(
                    f"candidate-rescore 补扫跳过: {target.isoformat()} 无该交易日 15:35"
                    "计划首评时点前的完整概念成分快照（no_snapshot），"
                    "不拿当前成分倒填历史日"
                )
                continue
            result = await refresh(target, concept_as_of=concept_as_of)
            scored_at_after = await lhb.candidates_scored_at(target)
            if result.get("gap"):
                days.append(
                    _day_entry(
                        target,
                        scope="backfill",
                        outcome="gap",
                        reason="gap",
                        scored_at=scored_at_after,
                        scored_at_before=scored_at_before,
                        scored_at_after=scored_at_after,
                        published_at=published_at,
                        result=result,
                    )
                )
                emit(
                    f"candidate-rescore 补扫: {target.isoformat()} 榜单晚到但候选数据未就绪"
                    f"（{result['gap']}），未写库"
                )
            else:
                days.append(
                    _day_entry(
                        target,
                        scope="backfill",
                        outcome="refreshed",
                        reason="stale",
                        scored_at=scored_at_after,
                        scored_at_before=scored_at_before,
                        scored_at_after=scored_at_after,
                        published_at=published_at,
                        result=result,
                    )
                )
                emit(
                    f"candidate-rescore 补扫: {target.isoformat()} 榜单晚到（候选评分 "
                    f"{to_beijing_iso(scored_at_before)} 早于榜单落库 "
                    f"{to_beijing_iso(published_at)}），按 as-of 成分快照 "
                    f"{concept_as_of.isoformat()} 覆盖重算 {result.get('saved')} 行"
                )
        except Exception as exc:  # 单日隔离：后面的日必须继续
            days.append(
                _day_entry(
                    target,
                    scope="backfill",
                    outcome="error",
                    reason="error",
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
            logger.exception("candidate-rescore 补扫: %s 处理失败（已隔离，继续后面的日）", target)
            emit(
                f"candidate-rescore 补扫: {target.isoformat()} 处理失败"
                f"（{type(exc).__name__}: {exc}），已隔离、继续后面的日"
            )

    refreshed = [entry["trade_date"] for entry in days if entry["outcome"] == "refreshed"]
    partial = any(entry["outcome"] == "error" for entry in days)
    result: dict[str, Any] = {
        "trade_date": day.isoformat(),
        "lhb_bonus_enabled": True,
        "days": days,
        "refreshed": refreshed,
        "partial": partial,
    }
    # F10：全部尝试日都失败 = 系统性失败，不能记 ok。尝试日 = 真正调用了 refresh 的日
    # （refreshed / gap / error），skipped 不算。调度器读 `failure` 把 task_run 记 error
    # 并置 `_done`（`_terminal_failure`，不 20s 重跑）；混合成功/失败只记 partial。
    attempted = [entry for entry in days if entry["outcome"] in ("refreshed", "gap", "error")]
    if attempted and all(entry["outcome"] == "error" for entry in attempted):
        result["failure"] = f"全部 {len(attempted)} 个候选重算日失败（partial 见 days）"
        logger.error("candidate-rescore: %s %s", day.isoformat(), result["failure"])
    return result


class GetCandidates:
    """候选池列表（只读）；trade_date 缺省取最近一个已打分的交易日。

    ``as_of`` 是**事实时点**（``snapshot_as_of(day, ZT_POOL_READY)``，与同域
    ``pattern_screen`` 同口径）：「这批事实描述的是哪天 15:05 的市场」。
    「这批分什么时候算的」由 ``fact.scored_at``（该日行的 ``max(ingested_at)``）回答——
    15:35 首评后等于 15:35，20:30 龙虎榜重评分后更新。两个问题分开答：
    不拿写库时刻冒充 ``as_of``（历史重算会把 as_of 漂移到重算日，见
    ``docs/standards/api-contract.md`` §4 的时间总则）。
    """

    def __init__(self, repository: CandidateRepositoryPort) -> None:
        self._repository = repository

    async def execute(self, trade_date: date | None = None, role: str | None = None) -> ToolResult:
        if role is not None and role not in ROLES:
            raise InvalidArgument(f"未知龙头身份: {role}，可选：{'/'.join(ROLES)}")

        day = trade_date or await self._repository.latest_trade_date()
        if day is None:
            return missing("候选池尚未生成（需盘后 15:05 执行打分）", evidence=EVIDENCE)

        items = await self._repository.list(day, role)
        scope = f"角色={role}" if role else "全部角色"
        if not items:
            return missing(
                f"{day.isoformat()} 无候选池数据（{scope}）",
                evidence=EVIDENCE,
                as_of=snapshot_as_of(day, ZT_POOL_READY),
            )
        scored_at = await self._repository.scored_at(day)
        return ok(
            {
                "trade_date": day.isoformat(),
                "role": role,
                "count": len(items),
                # 端口声明为可空（外部工具直接写行时理论上是 NULL），生产路径恒有值：
                # candidates.ingested_at 是 NOT NULL + server_default。
                "scored_at": to_beijing_iso(scored_at),
                "items": items,
            },
            evidence=EVIDENCE,
            as_of=snapshot_as_of(day, ZT_POOL_READY),
        )


class GetCandidateDetail:
    """单只候选详情；dims/reasons 已由仓储展开。``as_of`` 口径同 ``GetCandidates``（事实快照时点）。"""

    def __init__(self, repository: CandidateRepositoryPort) -> None:
        self._repository = repository

    async def execute(self, code: str, trade_date: date | None = None) -> ToolResult:
        clean = (code or "").strip()
        if not clean:
            raise InvalidArgument("code 不能为空")

        day = trade_date or await self._repository.latest_trade_date()
        if day is None:
            raise NotFound("候选池尚未生成（需盘后 15:05 执行打分）")

        item = await self._repository.get(day, clean)
        if item is None:
            raise NotFound(f"{day.isoformat()} 候选池中没有 {clean}")
        return ok(
            item,
            evidence=EVIDENCE,
            as_of=snapshot_as_of(day, ZT_POOL_READY),
        )
