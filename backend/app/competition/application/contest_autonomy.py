"""赛事事件源用例（item 377）：session_open / session_close / rank_moved / rival_action。

比赛不靠「背规则」、靠「给输入 + 逼自驱」。这些用例是每日定时作业，把 agent 的
**处境**（名次/收益/与前后名的差距、主要对手的大额调仓、今日日程提示）作为事件喂给
参赛 agent，逼他自己排研究计划、赛后写复盘 note——而不是把规则全文塞进 system prompt。

- 09:15 `ContestSessionOpen`：带昨日名次/收益 + 今日日程提示（首日无昨日名次，写清）。
- 15:10 `ContestSessionClose`：带今日名次/收益 + 名次变化（跨阈值发 `rank_moved`）
  + 主要对手大额调仓（`rival_action`），并落当日名次快照作下次对比基线。

两类都走既有事件中枢（`shared/events`），定向投递（`payload.target_agent_id`），
订阅策略与报名/开赛一致：参赛即订阅，只加不删。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.agent.application.contest_pressure import build_pressure_fields
from app.competition.application.contests import mark_contest_job_failures
from app.competition.domain.models import (
    CONTEST_CATCHUP_EVENT,
    CONTEST_RANK_MOVED_EVENT,
    CONTEST_RIVAL_ACTION_EVENT,
    CONTEST_SESSION_CLOSE_EVENT,
    CONTEST_SESSION_OPEN_EVENT,
    Contest,
    ContestEntry,
    ContestRankRecord,
    ContestStatus,
    EntryStatus,
    canonical_stale_codes,
)
from app.competition.domain.ports import (
    AgentDirectoryPort,
    ContestRepositoryPort,
    TradingAccountPort,
)
from app.competition.domain.ranking import contest_rank_key
from app.core.config import settings
from app.marketdata.domain.trading_days import (
    is_trading_day as offline_is_trading_day,
)
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.time import REFLECT_AT, now_cn, trade_date_of

logger = logging.getLogger(__name__)

#: 对手调仓每天最多给单个 agent 投几条（防刷屏，也尊重唤醒预算）。
MAX_RIVAL_ACTIONS_PER_AGENT = 3

#: 名次差距展示的量化位（与收益率 0.000001 同档，例如 0.011 = 1.1 个百分点）。
GAP_STEP = Decimal("0.000001")

#: 收盘作业闸门（评审 F-A5）拒绝码——快照落库是「首写即定格」（`save_rank_snapshots`
#: 的 ON CONFLICT DO NOTHING），写进去的净值就是当天名次、结算与冻结榜的事实源，
#: 错误时点写一次就永久失真，所以拒绝必须发生在任何取数/发事件/写行之前。
#: - `non_trading_day`：休市日无「当日收盘」，终局跳过（与采集作业同一跳过码；
#:   当天定时器本就不跑，不记 `_done` 也无轮可顶）；
#: - `before_reflect_window`：时点早于收盘口径 `REFLECT_AT`，当日收盘后的自动轮仍可
#:   补上，按可重试跳过返回——调度器据此**不记** `_done`（`RETRYABLE_SKIPS`），
#:   否则盘中一次手动 `run_now` 会把当天唯一的自动轮也顶掉。
SKIP_NON_TRADING_DAY = "non_trading_day"
SKIP_BEFORE_REFLECT = "before_reflect_window"


def _return_pct(contest: Contest, equity: Decimal, base: Decimal) -> Decimal:
    """收益率，与 `contests._bust_metrics` 同一口径（初始资金取账户建户值）。"""
    return (
        ((equity - base) / base).quantize(GAP_STEP) if base > 0 else Decimal(0)
    )


def _gaps_to_neighbors(
    ranked: list[dict],
) -> None:
    """原地给每行补 `gap_to_prev` / `gap_to_next`（单位 = 收益率点）。

    `gap_to_prev` = 前一名收益 - 自己收益（正 = 前一名领先我这么多）；
    `gap_to_next` = 自己收益 - 后一名收益（正 = 我领先后一名这么多）。
    第一名 `gap_to_prev` 为 None，最后一名 `gap_to_next` 为 None。
    """
    for index, row in enumerate(ranked):
        row["gap_to_prev"] = (
            str((ranked[index - 1]["return_pct"] - row["return_pct"]).quantize(GAP_STEP))
            if index > 0
            else None
        )
        row["gap_to_next"] = (
            str((row["return_pct"] - ranked[index + 1]["return_pct"]).quantize(GAP_STEP))
            if index < len(ranked) - 1
            else None
        )


def _rank_by_return(rows: list[dict]) -> list[dict]:
    """按收益率降序排名，并列按净值降、再按入场 id 升 tie-break（与结算路径共用 `contest_rank_key`）。

    缺账户/无快照的行（不含 `return_pct`）不参与；每日快照的 `rank` 由此产出，
    结算重排名用同一条规则，历史名次与冻结名次不会说出两套话。行必须携带
    `_seq`（入场 entry id）——第三键显式化后，名次不再依赖输入顺序
    （评审 P3-2：稳定排序保住 entries 顺序正是 P2-04 的根因）。
    """
    ranked = sorted(
        rows,
        key=lambda row: contest_rank_key(
            return_pct=row["return_pct"], equity=row["equity"], seq=row.get("_seq") or 0
        ),
    )
    for row in ranked:
        row.pop("_seq", None)
    for index, row in enumerate(ranked, start=1):
        row["rank"] = index
    _gaps_to_neighbors(ranked)
    return ranked


#: 逐场故障隔离要回退的计数键（评审 F3）：一场失败时，这些计数与 `gaps` 一起退回进入点，
#: 回执只反映真正提交的场次。与两个作业各自 `summary` 里的计数字段一一对应。
_OPEN_COUNTERS = ("contests", "entries", "created")
_CLOSE_COUNTERS = (
    "contests",
    "entries",
    "session_close",
    "rank_moved",
    "rival_action",
    "snapshots",
)


def _running_contests(candidates: list[Contest], today: date) -> list[Contest]:
    """从「未结算候选」里筛今天真实 running 的赛事（含库里仍是 applying 的自动开赛）。

    候选来自 `repo.list_unsettled_contests()`（审计 P2-08：SQL 层过滤、无「最新
    200 场」窗口——长期赛事过去会被新赛挤出，从此静默收不到盘前/盘后事件），
    相位收窄走 domain 的 `Contest.phase`，与 `ScanContestBusts` 同口径；已结算
    的赛事不在候选里，提前结算后也不会再发事件。
    """
    return [c for c in candidates if c.phase(today) is ContestStatus.RUNNING]


def _active_entries(entries: list[ContestEntry]) -> list[ContestEntry]:
    """只留「今天还在赛里且有账户」的 entry；退赛/爆仓/未建户不参与事件源。"""
    return [
        entry
        for entry in entries
        if entry.status is EntryStatus.ACTIVE and entry.account_id is not None
    ]


class ContestSessionOpen:
    """09:15 盘前唤醒：把昨日名次/收益与今日日程提示喂给每个在册 agent。"""

    EVENT_TYPE = CONTEST_SESSION_OPEN_EVENT

    def __init__(
        self,
        repo: ContestRepositoryPort,
        directory: AgentDirectoryPort,
        trading: TradingAccountPort,
    ) -> None:
        self.repo = repo
        self.directory = directory
        self.trading = trading

    async def execute(self, *, commit: bool = True) -> dict:
        today = trade_date_of(now_cn())
        summary = {
            "trade_date": today.isoformat(),
            "contests": 0,
            "entries": 0,
            "created": 0,
            # 对账字段（审计 P2-08）：running 场数 / 未结算候选总数。
            "running_total": 0,
            "unsettled_total": 0,
            "gaps": [],
            # 评审 F3：本轮失败（已按场隔离）的场次，作业不因一场抛错整体崩掉。
            "failed": [],
        }
        candidates = await self.repo.list_unsettled_contests()
        running = _running_contests(candidates, today)
        summary["unsettled_total"] = len(candidates)
        summary["running_total"] = len(running)
        for contest in running:
            # 逐场故障隔离（评审 F3，同 AdvanceContestPhases 的 savepoint 口径）：旧写法是
            # 裸 for + 裸 await，一场取数抛错就带走其余全部场次，且异常逃出作业。
            # savepoint 把本场半成品写回滚到进入点；计数与 gaps 就地回退，回执只反映
            # 真正提交的工作。
            counters = {key: summary[key] for key in _OPEN_COUNTERS}
            gaps_before = len(summary["gaps"])
            try:
                async with self.repo.savepoint():
                    await self._open_one(contest, today, summary)
            except Exception as exc:  # 按场隔离：异常只记进回执并留日志，不外溢（评审 F3）
                logger.exception("开赛唤醒单场失败 contest=%s", contest.id)
                summary.update(counters)
                del summary["gaps"][gaps_before:]
                summary["failed"].append(
                    {"contest_id": contest.id, "error": type(exc).__name__}
                )
        if commit:
            await self.repo.commit()
        # 失败必须让调度器看得见（评审返工 N1）：吞掉异常后正常返回，调度器只认
        # `stopped` / `skipped`，会照常记 `_done`、当天不再重试——旧形态异常外溢才会重试。
        return mark_contest_job_failures(summary, len(running))

    async def _open_one(self, contest: Contest, today: date, summary: dict) -> None:
        entries = _active_entries(await self.repo.list_entries(contest.id))
        if not entries:
            return
        summary["contests"] += 1
        baseline = await self.repo.get_latest_rank_snapshots(
            contest.id, [entry.agent_id for entry in entries]
        )
        agents = await self.directory.get_many([entry.agent_id for entry in entries])
        # 用昨日快照重建「昨天的排名」，算前后名差距；今天才报名的 agent 不在 baseline 里。
        # `_seq` = 入场 entry id：并列第三键（评审 P3-2），不依赖快照读回顺序。
        seq_by_agent = {entry.agent_id: entry.id or 0 for entry in entries}
        ranked_baseline = _rank_by_return(
            [
                {
                    "agent_id": agent_id,
                    "agent_name": getattr(agents.get(agent_id), "name", "") or "",
                    "return_pct": record.return_pct,
                    "equity": record.equity,
                    # 昨日快照里存的降级代码（审计 P2-15）：盘前事件据此提醒 owner。
                    "stale_codes": canonical_stale_codes(record.stale_codes),
                    "_seq": seq_by_agent.get(agent_id, 0),
                }
                for agent_id, record in baseline.items()
            ]
        )
        by_agent = {row["agent_id"]: row for row in ranked_baseline}

        for entry in entries:
            await self._ensure_subscribed(entry.agent_id)
            row = by_agent.get(entry.agent_id)
            open_pressure = build_pressure_fields(
                contest_id=int(contest.id),
                contest_name=contest.name,
                end_date=contest.end_date,
                today=today,
                now=now_cn(),
                ranked=ranked_baseline,
                own_agent_id=entry.agent_id,
            )
            open_fields = _pressure_payload(open_pressure)
            if row is None:
                open_hint = "今日为首个交易日，暂无昨日名次基线。"
            else:
                gap_pct = abs(float(open_fields.get("gap_to_leader") or 0) * 100)
                open_hint = (
                    f"昨日名次第{row['rank']}名，收益率 {float(row['return_pct']) * 100:.2f}%，"
                    f"与第1名收益率差 {gap_pct:.2f} 个百分点。"
                )
            created = await self.repo.emit(
                NewEvent(
                    type=self.EVENT_TYPE,
                    subject_type="contest",
                    subject_id=str(contest.id),
                    payload={
                        "contest_id": contest.id,
                        "agent_id": entry.agent_id,
                        "target_agent_id": entry.agent_id,
                        "name": contest.name,
                        "trade_date": today.isoformat(),
                        "current_rank": row["rank"] if row else None,
                        "total_entries": len(ranked_baseline),
                        "return_pct": str(row["return_pct"]) if row else None,
                        "equity": str(row["equity"]) if row else None,
                        "gap_to_prev": row["gap_to_prev"] if row else None,
                        "gap_to_next": row["gap_to_next"] if row else None,
                        # 昨日净值里有停牌价时，盘前就得让 agent 知道（审计 P2-15）：
                        # 数据就在 baseline 快照的 stale_codes 里，过去漏标。
                        "stale": bool(row.get("stale_codes")) if row else False,
                        "stale_codes": list(row.get("stale_codes", ())) if row else [],
                        "first_day": row is None,
                        **open_fields,
                        "schedule_hint": open_hint,
                    },
                    dedupe_key=f"contest:{contest.id}:session_open:{entry.agent_id}:{today.isoformat()}",
                    origin="scheduler",
                    as_of=now_cn(),
                )
            )
            summary["entries"] += 1
            if created:
                summary["created"] += 1

    async def _ensure_subscribed(self, agent_id: UUID) -> None:
        """参赛即订阅：老赛事首次跑这个作业时补上事件源订阅（幂等）。"""
        from app.competition.application.contests import _ensure_lifecycle_subscriptions

        await _ensure_lifecycle_subscriptions(self.repo, agent_id)


class ContestSessionClose:
    """15:10 收盘唤醒：今日名次 + 名次变化 + 主要对手调仓，并落名次快照。"""

    def __init__(
        self,
        repo: ContestRepositoryPort,
        directory: AgentDirectoryPort,
        trading: TradingAccountPort,
    ) -> None:
        self.repo = repo
        self.directory = directory
        self.trading = trading

    async def execute(
        self,
        *,
        commit: bool = True,
        moment: datetime | None = None,
        is_trading_day: Callable[[date], bool] = offline_is_trading_day,
    ) -> dict:
        # 闸门参数只服务测试与未来口径变化：生产路径（main.py 的 15:10 定时作业与
        # 后台「立即执行」经调度器的 run_now）都走默认——真实墙钟 + 离线休市表，
        # 与 `contests.SettleContest` 等处同一交易日判据。
        now = moment or now_cn()
        today = trade_date_of(now)
        if not is_trading_day(today):
            return self._gated_summary(
                today,
                SKIP_NON_TRADING_DAY,
                f"{today.isoformat()} 非交易日：休市日的行情不是「当日收盘」，"
                "名次快照首写即定格，写下去会把休市状态固化成结算与冻结榜的事实，跳过",
            )
        if now.time() < REFLECT_AT:
            return self._gated_summary(
                today,
                SKIP_BEFORE_REFLECT,
                f"当前时点 {now.strftime('%H:%M')} 早于收盘口径 "
                f"{REFLECT_AT.strftime('%H:%M')}：盘中净值会被首写定格成收盘事实、"
                "当天 15:10 的自动轮再也覆不回来（评审 F-A5），拒绝本次执行；"
                "当日收盘后的自动轮/手动重试照常可跑",
            )
        summary: dict[str, Any] = {
            "trade_date": today.isoformat(),
            "contests": 0,
            "entries": 0,
            "session_close": 0,
            "rank_moved": 0,
            "rival_action": 0,
            "snapshots": 0,
            # 对账字段（审计 P2-08）：running 场数 / 未结算候选总数。
            "running_total": 0,
            "unsettled_total": 0,
            "gaps": [],
            # 评审 F3：本轮失败（已按场隔离）的场次。
            "failed": [],
        }
        candidates = await self.repo.list_unsettled_contests()
        running = _running_contests(candidates, today)
        summary["unsettled_total"] = len(candidates)
        summary["running_total"] = len(running)
        for contest in running:
            # 逐场故障隔离（评审 F3）：同 ContestSessionOpen——一场抛错不带走其余场次，
            # 异常不外溢，本场的半成品写与计数一起退回去。
            counters = {key: summary[key] for key in _CLOSE_COUNTERS}
            gaps_before = len(summary["gaps"])
            try:
                async with self.repo.savepoint():
                    await self._close_one(contest, today, summary)
            except Exception as exc:  # 按场隔离：异常只记进回执并留日志，不外溢（评审 F3）
                logger.exception("收盘唤醒单场失败 contest=%s", contest.id)
                summary.update(counters)
                del summary["gaps"][gaps_before:]
                summary["failed"].append(
                    {"contest_id": contest.id, "error": type(exc).__name__}
                )
        if commit:
            await self.repo.commit()
        # 出口去重（P3-1 增量复评）：同一只票的缺行 / 同一次源故障会按账户重复追加，
        # 作业回执按 gap 计数消费时必须是一次事实一条。
        summary["gaps"] = list(dict.fromkeys(summary["gaps"]))
        # 同盘前作业（评审返工 N1）：有失败场就要让调度器当天重试，整批失败再记 error。
        return mark_contest_job_failures(summary, len(running))

    @staticmethod
    def _gated_summary(today: date, skipped: str, reason: str) -> dict:
        """闸门拒绝的回执：计数全零 + `skipped` 码 + 人话原因（进 task_run 结果，
        数据健康页与 worker 报告都读得到）。不发事件、不写快照、不 commit。"""
        return {
            "trade_date": today.isoformat(),
            "contests": 0,
            "entries": 0,
            "session_close": 0,
            "rank_moved": 0,
            "rival_action": 0,
            "snapshots": 0,
            "running_total": 0,
            "unsettled_total": 0,
            "gaps": [],
            "failed": [],
            "skipped": skipped,
            "reason": reason,
        }

    async def _close_one(self, contest: Contest, today: date, summary: dict) -> None:
        entries = _active_entries(await self.repo.list_entries(contest.id))
        if not entries:
            return
        summary["contests"] += 1

        # 1) 今日净值 → 名次
        # 批量取身份与净值（Orca 跟踪项 111 / roadmap #34 残余②、#33③）：过去逐报名各查一次
        # identity、各开一次交易会话 + 一次行情请求，N 人场 = 2N 次查询 + N 次行情；更要紧的是
        # 同一个 `AccountSnapshot` 由两条代码路径产生（榜单走 `snapshots_bulk`、作业走
        # `snapshot()`），钱路径的降级口径随时可能分叉。这里改成与 `GetLeaderboard` 同一组端口
        # 原语：**每场一次 get_many + 一次 snapshots_bulk**。
        # 批次按赛事切、不跨场合并——跨场合并会让一场的行情故障污染其余场次，与 #313 定下的
        # 「故障域按账户隔离」（P1-1）相抵。降级判据本身一字未改：仍在 adapter 里按**每个账户
        # 自己的代码集**算（零可用行 → 只记顶层 quote.unavailable、不写 stale_codes；部分缺价 →
        # 逐票 stale），见 docs/contest-config.md「两种缺口怎么区分」。
        agents = await self.directory.get_many([entry.agent_id for entry in entries])
        # 只对本场取到身份的账户取净值（PR #313 评审 P3-7 同口径）：身份已删、账户仍持仓的报名
        # 不该把它的代码带进本场行情批次（会与 P1-1 的故障域叠加）——这些行走 agent.missing gap。
        # 显式 for+if 收窄 account_id 类型（列表推导的 `is not None` 收窄穿不过 mypy，同 SettleContest）。
        valued_accounts: list[UUID] = []
        for entry in entries:
            if entry.account_id is not None and entry.agent_id in agents:
                valued_accounts.append(entry.account_id)
        snapshot_by_account = await self.trading.snapshots_bulk(valued_accounts)
        rows: list[dict] = []
        for entry in entries:
            agent = agents.get(entry.agent_id)
            if agent is None:
                summary["gaps"].append(f"agent:{entry.agent_id}.missing")
                continue
            snapshot = (
                snapshot_by_account.get(entry.account_id)
                if entry.account_id is not None
                else None
            )
            if snapshot is None:
                summary["gaps"].append(f"agent:{entry.agent_id}.account.missing")
                continue
            if snapshot.archived:
                # 账户已归档（清零）但报名仍 ACTIVE：不能把这天写进名次快照——归档后的
                # equity=0 会被结算当成 -100% 爆仓，给在册选手写 bust 战绩（审计 P2-12 /
                # roadmap #29）。跳过写快照，结算侧因「无赛末快照」不排名、不写战绩。
                # 归档判定取快照自带的 `archived`，与 `GetLeaderboard` 一致：批量路径经
                # `get_accounts_bulk`、逐账户路径经 `get_account`，两边读的是同一条
                # `capital_account.archived_at` 列、同一个 `Account.archived` 派生（P3-1 更正：
                # 不是「同一次批量查询」，两条路径各自取数、同列同派生）。
                # `accounts_archived()` 留给没有实时快照可读的结算路径，不在这儿重复查同一个事实。
                summary["gaps"].append(f"agent:{entry.agent_id}.account.archived")
                continue
            base = snapshot.initial_capital or contest.initial_capital
            rows.append(
                {
                    "agent_id": entry.agent_id,
                    "agent_name": agent.name,
                    "account_id": entry.account_id,
                    "equity": snapshot.equity,
                    "return_pct": _return_pct(contest, snapshot.equity, base),
                    "cash": snapshot.cash,
                    "market_value": snapshot.market_value,
                    "positions": snapshot.positions,
                    "trades_today": snapshot.trades,
                    # 降级估值代码（审计 P2-15）：随快照落库、随事件下发，判定口径不变。
                    "stale_codes": snapshot.stale_codes,
                    # 并列第三键（评审 P3-2）：入场 entry id，名次不依赖输入顺序。
                    "_seq": entry.id or 0,
                }
            )
            summary["gaps"].extend(snapshot.gaps)
        ranked = _rank_by_return(rows)
        by_agent = {row["agent_id"]: row for row in ranked}

        # 2) 昨日名次基线（首日无基线，不发 rank_moved）
        baseline = await self.repo.get_latest_rank_snapshots(
            contest.id, [entry.agent_id for entry in entries]
        )

        # 3) 对手调仓信号：当日成交额 / 净值 超过阈值的主要对手
        # 仍是逐行 `sum_turnover`（N 次只读查询）：端口上没有批量形态，且它不影响净值/名次，
        # 只是 `rival_action` 信号的输入。登记为已知残余（roadmap #33③ 同段），量级另片处理。
        rival_threshold = Decimal(
            str(contest.params.get("rival_trade_ratio_threshold", 0.20))
        )
        movers: dict[UUID, dict] = {}
        for row in ranked:
            turnover = await self.trading.sum_turnover(row["account_id"], today)
            ratio = (
                (turnover / row["equity"]).quantize(GAP_STEP)
                if row["equity"] > 0
                else Decimal(0)
            )
            if ratio >= rival_threshold:
                movers[row["agent_id"]] = {
                    "rival_agent_id": row["agent_id"],
                    "rival_name": row["agent_name"],
                    "rival_rank": row["rank"],
                    "turnover": str(turnover),
                    "turnover_ratio": str(ratio),
                }

        # 4) 逐人发事件 + 落快照
        rank_threshold = int(contest.params.get("rank_move_threshold", 3))
        snapshots: list[ContestRankRecord] = []
        for entry in entries:
            await self._ensure_subscribed(entry.agent_id)
            row = by_agent.get(entry.agent_id)
            if row is None:
                continue  # 账户/行情缺失，本次不发（写进 gaps）
            summary["entries"] += 1
            close_pressure = build_pressure_fields(
                contest_id=int(contest.id),
                contest_name=contest.name,
                end_date=contest.end_date,
                today=today,
                now=now_cn(),
                ranked=ranked,
                own_agent_id=entry.agent_id,
            )
            close_fields = _pressure_payload(close_pressure)
            gap_pct = abs(float(close_fields.get("gap_to_leader") or 0) * 100)
            close_hint = (
                f"今日收盘名次第{row['rank']}名，收益率 {float(row['return_pct']) * 100:.2f}%，"
                f"与第1名收益率差 {gap_pct:.2f} 个百分点。"
            )

            # session_close：今日结果 + 今日日程（盘后复盘）
            created = await self.repo.emit(
                NewEvent(
                    type=CONTEST_SESSION_CLOSE_EVENT,
                    subject_type="contest",
                    subject_id=str(contest.id),
                    payload={
                        "contest_id": contest.id,
                        "agent_id": entry.agent_id,
                        "target_agent_id": entry.agent_id,
                        "name": contest.name,
                        "trade_date": today.isoformat(),
                        "current_rank": row["rank"],
                        "total_entries": len(ranked),
                        "return_pct": str(row["return_pct"]),
                        "equity": str(row["equity"]),
                        "gap_to_prev": row["gap_to_prev"],
                        "gap_to_next": row["gap_to_next"],
                        # 收盘复盘要看得见「今天这个净值是按停牌前的最近价算的」，
                        # 否则 agent 会拿一个降级净值去验证自己的假设（审计 P2-15）。
                        "stale": bool(row["stale_codes"]),
                        "stale_codes": list(row["stale_codes"]),
                        **close_fields,
                        "schedule_hint": close_hint,
                    },
                    dedupe_key=f"contest:{contest.id}:session_close:{entry.agent_id}:{today.isoformat()}",
                    origin="scheduler",
                    as_of=now_cn(),
                )
            )
            if created:
                summary["session_close"] += 1

            # rank_moved：名次跨过阈值才发（±rank_move_threshold）
            previous = baseline.get(entry.agent_id)
            if previous is not None:
                delta = row["rank"] - previous.rank
                if abs(delta) >= rank_threshold:
                    moved = await self.repo.emit(
                        NewEvent(
                            type=CONTEST_RANK_MOVED_EVENT,
                            subject_type="contest",
                            subject_id=str(contest.id),
                            payload={
                                "contest_id": contest.id,
                                "agent_id": entry.agent_id,
                                "target_agent_id": entry.agent_id,
                                "name": contest.name,
                                "trade_date": today.isoformat(),
                                "current_rank": row["rank"],
                                "total_entries": len(ranked),
                                "previous_rank": previous.rank,
                                "delta": delta,
                                "return_pct": str(row["return_pct"]),
                                "equity": str(row["equity"]),
                                "gap_to_prev": row["gap_to_prev"],
                                "gap_to_next": row["gap_to_next"],
                                # 名次变了，但净值的降级来源不变（审计 P2-15）：随事件带出。
                                "stale": bool(row.get("stale_codes")),
                                "stale_codes": list(row.get("stale_codes", ())),
                                "threshold": rank_threshold,
                                **close_fields,
                            },
                            dedupe_key=f"contest:{contest.id}:rank_moved:{entry.agent_id}:{today.isoformat()}",
                            origin="scheduler",
                            as_of=now_cn(),
                        )
                    )
                    if moved:
                        summary["rank_moved"] += 1

            # rival_action：主要对手（±阈值名次内）今天大额调仓
            rival_count = 0
            for rival_row in _nearby_rivals(row, ranked, rank_threshold):
                mover = movers.get(rival_row["agent_id"])
                if mover is None:
                    continue
                if rival_count >= MAX_RIVAL_ACTIONS_PER_AGENT:
                    break
                sent = await self.repo.emit(
                    NewEvent(
                        type=CONTEST_RIVAL_ACTION_EVENT,
                        subject_type="contest",
                        subject_id=str(contest.id),
                        payload={
                            "contest_id": contest.id,
                            "agent_id": entry.agent_id,
                            "target_agent_id": entry.agent_id,
                            "name": contest.name,
                            "trade_date": today.isoformat(),
                            **mover,
                        },
                        dedupe_key=f"contest:{contest.id}:rival_action:{entry.agent_id}:{mover['rival_agent_id']}:{today.isoformat()}",
                        origin="scheduler",
                        as_of=now_cn(),
                    )
                )
                rival_count += 1
                if sent:
                    summary["rival_action"] += 1

            snapshots.append(
                ContestRankRecord(
                    contest_id=contest.id,
                    agent_id=entry.agent_id,
                    trade_date=today,
                    rank=row["rank"],
                    return_pct=row["return_pct"],
                    equity=row["equity"],
                    # 当日无行情、按 last_price 估值的代码随行落库（审计 P2-15）：
                    # 结算与冻结榜只读这张表，不存下来事后就追不回「净值里含停牌价」。
                    stale_codes=row["stale_codes"],
                )
            )

        await self.repo.save_rank_snapshots(snapshots)
        summary["snapshots"] += len(snapshots)

    async def _ensure_subscribed(self, agent_id: UUID) -> None:
        from app.competition.application.contests import _ensure_lifecycle_subscriptions

        await _ensure_lifecycle_subscriptions(self.repo, agent_id)


class ContestCatchupScan:
    """盘中追赶提醒（m02728）：10:30 / 13:45 给排名 >1 的参赛 agent 发压力与处方。

    与 session_open/close 同源（同一 repo/directory/trading 端口），只读快照 + 发定向事件，
    不改名次快照、不做交易动作。落后就发（排名第一不打扰）；dedupe 按日+时段。
    """

    EVENT_TYPE = CONTEST_CATCHUP_EVENT

    def __init__(
        self,
        repo: ContestRepositoryPort,
        directory: AgentDirectoryPort,
        trading: TradingAccountPort,
    ) -> None:
        self.repo = repo
        self.directory = directory
        self.trading = trading

    async def execute(
        self, *, slot: str = "10:30", now: datetime | None = None, commit: bool = True
    ) -> dict:
        moment = now or now_cn()
        today = trade_date_of(moment)
        summary: dict[str, Any] = {
            "trade_date": today.isoformat(),
            "slot": slot,
            "contests": 0,
            "entries": 0,
            "created": 0,
            "running_total": 0,
            "unsettled_total": 0,
            "gaps": [],
        }
        if not settings.autonomy_contest_prescriptions_enabled:
            summary["skipped"] = "autonomy_contest_prescriptions_disabled"
            return summary
        candidates = await self.repo.list_unsettled_contests()
        running = _running_contests(candidates, today)
        summary["unsettled_total"] = len(candidates)
        summary["running_total"] = len(running)
        for contest in running:
            await self._scan_one(contest, today, moment, slot, summary)
        if commit:
            await self.repo.commit()
        summary["gaps"] = list(dict.fromkeys(summary["gaps"]))
        return summary

    async def _scan_one(
        self, contest: Contest, today: date, moment: datetime, slot: str, summary: dict
    ) -> None:
        entries = _active_entries(await self.repo.list_entries(contest.id))
        if not entries:
            return
        summary["contests"] += 1
        agents = await self.directory.get_many([entry.agent_id for entry in entries])
        valued: list[UUID] = [
            entry.account_id
            for entry in entries
            if entry.account_id is not None and entry.agent_id in agents
        ]
        snapshots = await self.trading.snapshots_bulk(valued)
        rows: list[dict] = []
        for entry in entries:
            if entry.account_id is None or entry.agent_id not in agents:
                continue
            snap = snapshots.get(entry.account_id)
            if snap is None or snap.archived:
                continue
            base = snap.initial_capital or contest.initial_capital
            rows.append(
                {
                    "agent_id": entry.agent_id,
                    "agent_name": getattr(agents.get(entry.agent_id), "name", "") or "",
                    "equity": snap.equity,
                    "return_pct": _return_pct(contest, snap.equity, base),
                    "cash": snap.cash,
                    "market_value": snap.market_value,
                    "positions": snap.positions,
                    "trades_today": snap.trades,
                    "_seq": entry.id or 0,
                }
            )
        ranked = _rank_by_return(rows)
        by_agent = {row["agent_id"]: row for row in ranked}
        for entry in entries:
            row = by_agent.get(entry.agent_id)
            if row is None or row["rank"] <= 1:
                continue
            pressure = build_pressure_fields(
                contest_id=int(contest.id),
                contest_name=contest.name,
                end_date=contest.end_date,
                today=today,
                now=moment,
                ranked=ranked,
                own_agent_id=entry.agent_id,
            )
            if pressure is None:
                continue
            await self._ensure_subscribed(entry.agent_id)
            summary["entries"] += 1
            payload = {
                "contest_id": contest.id,
                "agent_id": entry.agent_id,
                "target_agent_id": entry.agent_id,
                "name": contest.name,
                "trade_date": today.isoformat(),
                "slot": slot,
                "current_rank": row["rank"],
                "total_entries": len(ranked),
                "return_pct": str(row["return_pct"]),
                "equity": str(row["equity"]),
                "gap_to_prev": row["gap_to_prev"],
                "gap_to_next": row["gap_to_next"],
                **_pressure_payload(pressure),
                "schedule_hint": (
                    f"盘中名次第{row['rank']}/{len(ranked)}，"
                    f"与第1名收益率差 {abs(float(pressure.get('gap_to_leader') or 0) * 100):.2f} 个百分点。"
                ),
            }
            created = await self.repo.emit(
                NewEvent(
                    type=self.EVENT_TYPE,
                    subject_type="contest",
                    subject_id=str(contest.id),
                    payload=payload,
                    dedupe_key=f"contest:{contest.id}:catchup:{entry.agent_id}:{today.isoformat()}:{slot}",
                    origin="scheduler",
                    as_of=moment,
                )
            )
            if created:
                summary["created"] += 1

    async def _ensure_subscribed(self, agent_id: UUID) -> None:
        from app.competition.application.contests import _ensure_lifecycle_subscriptions

        await _ensure_lifecycle_subscriptions(self.repo, agent_id)


def _pressure_payload(pressure: dict[str, Any] | None) -> dict[str, Any]:
    """把 build_pressure_fields 结果摊平成事件 payload 追加字段（无压力返回空）。"""
    if not pressure:
        return {}
    keys = (
        "leader_name",
        "leader_return_pct",
        "leader_equity",
        "gap_to_leader",
        "days_left",
        "cash",
        "position_ratio",
        "positions",
        "trades_today",
    )
    return {k: pressure.get(k) for k in keys if k in pressure}



def register_contest_catchup_jobs(scheduler: Any, catchup_job: Any, *, enabled: bool | None = None) -> None:
    """注册盘中追赶扫描作业（默认关闭；仅显式开启回滚开关时挂到调度器）。

    赛事事件名与事件目录保持不变，关闭的只是定时发处方/追赶提示这一动作。
    """
    flag = settings.autonomy_contest_prescriptions_enabled if enabled is None else enabled
    if not flag:
        return
    scheduler.add_daily_job(
        "contest-catchup-1030", time(10, 30), lambda: catchup_job("10:30")
    )
    scheduler.add_daily_job(
        "contest-catchup-1345", time(13, 45), lambda: catchup_job("13:45")
    )


def _nearby_rivals(row: dict, ranked: list[dict], threshold: int) -> list[dict]:
    """与 `row` 名次相差 ≤ threshold 的其它选手，按名次差从近到远。"""
    my_rank = row["rank"]
    return sorted(
        (
            other
            for other in ranked
            if other["agent_id"] != row["agent_id"]
            and abs(other["rank"] - my_rank) <= threshold
        ),
        key=lambda other: abs(other["rank"] - my_rank),
    )
