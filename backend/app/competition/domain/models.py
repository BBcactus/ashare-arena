"""竞技领域模型：赛事 / 报名 / 排行榜（`docs/contest-config.md`、`docs/agent-cycle-and-arena.md`）。

纯数据 + 不变量，零框架依赖。赛制**全字段参数化**（管理员填表下单，不写死代码），
本模块只定义字段与取值范围，具体数值由创建赛事时传入。
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from app.competition.domain import contest_params
from app.shared.kernel.time import to_beijing_iso

ZERO = Decimal("0.00")

#: 开赛通知事件类型（item 160 下发、下发状态查询读回，同一口径只此一处）。
#: 放 domain 是因为 infrastructure 读事件记录时不能反过来 import application。
CONTEST_ANNOUNCED_EVENT = "contest.announced"

#: 赛事事件源（item 377）：比赛不靠背规则、靠「给输入 + 逼自驱」。
#: 这四类按参赛名单定向投递（payload 带 `target_agent_id`），由日终/定时作业产出，
#: 走既有事件中枢，不新建与 `contest.joined` / `contest.announced` 等生命周期事件同义的类型。
CONTEST_RANK_MOVED_EVENT = "contest.rank_moved"
CONTEST_SESSION_OPEN_EVENT = "contest.session_open"
CONTEST_SESSION_CLOSE_EVENT = "contest.session_close"
CONTEST_RIVAL_ACTION_EVENT = "contest.rival_action"
#: 盘中追赶提醒（m02728）：落后选手在 10:30 / 13:45 收到差距与行动处方。
CONTEST_CATCHUP_EVENT = "contest.catchup"


def canonical_stale_codes(codes: Iterable[str]) -> tuple[str, ...]:
    """降级代码的规范形态：去重 + 按代码升序。

    写侧（逐持仓降级）与读侧（快照读回）都走这里，保证同一份事实无论在榜单实时算、
    还是次日从冻结快照读回，`stale_codes` 与由它拼出的 gaps 都逐字节相同。
    """
    return tuple(sorted({str(code) for code in codes}))


def quote_missing_gap(code: str) -> str:
    """「该代码当日无行情、估值已降级到持仓 `last_price`」的 gap 口径（竞赛审计 P2-15）。

    写入侧（`TradingAccountAdapter.snapshot` / `snapshots_bulk` 逐持仓降级）与读回侧
    （冻结榜、结算回执从 `leaderboard_snapshot.stale_codes` 还原）共用此一处，防止
    同一事实两种字面量。**只是标记**：不改名次、不改奖金、不改爆仓阈值判定。
    """
    return f"{code}:quote.missing"


def quote_missing_gaps(codes: Iterable[str]) -> list[str]:
    """把一组降级代码还原成 gap 文本（口径见 `canonical_stale_codes` / `quote_missing_gap`）。

    读回侧（冻结榜、结算回执）从 `leaderboard_snapshot.stale_codes` 取到的只是代码，
    要拼成与写入侧逐持仓降级完全同款的 `{code}:quote.missing` 才不会被下游当成两类缺口。
    """
    return [quote_missing_gap(code) for code in canonical_stale_codes(codes)]

#: 参赛即需订阅的赛事事件源（item 377）：与生命周期订阅同一策略——只补这几条定向事件，
#: 不订排行榜（排名天天变，订阅了就是给自己刷唤醒）。
CONTEST_AUTONOMY_EVENTS: tuple[str, ...] = (
    CONTEST_RANK_MOVED_EVENT,
    CONTEST_SESSION_OPEN_EVENT,
    CONTEST_SESSION_CLOSE_EVENT,
    CONTEST_RIVAL_ACTION_EVENT,
    CONTEST_CATCHUP_EVENT,
)


class ContestStatus(StrEnum):
    """七态 + 取消（contest-config §4）。只允许顺向流转。"""

    DRAFT = "draft"  # 草稿，仅管理员可见
    PUBLISHED = "published"  # 已发布，未开始报名
    APPLYING = "applying"  # 报名中
    RUNNING = "running"  # 进行中
    SETTLING = "settling"  # 赛末结算中
    FINISHED = "finished"  # 已结算
    ARCHIVED = "archived"  # 已归档
    CANCELLED = "cancelled"  # 取消（终止态，可从任意未结算态进入）


class Duration(StrEnum):
    """赛期类型（对齐 contest-config §2.1）。"""

    WEEK_7 = "week_7"
    SPRINT_30 = "sprint_30"
    SEASON_90 = "season_90"
    HALF_180 = "half_180"
    ANNUAL_365 = "annual_365"


DURATION_DAYS: dict[Duration, int] = {
    Duration.WEEK_7: 7,
    Duration.SPRINT_30: 30,
    Duration.SEASON_90: 90,
    Duration.HALF_180: 180,
    Duration.ANNUAL_365: 365,
}


class Eligibility(StrEnum):
    OPEN = "open"  # 开放报名
    APPROVAL = "approval"  # 需审批
    INVITE = "invite"  # 邀请制


class EntryStatus(StrEnum):
    PENDING_APPROVAL = "pending"  # 审批制赛事：已报名，待管理员通过
    ACTIVE = "active"  # 已通过，扣费并建比赛账户
    REJECTED = "rejected"  # 审批未通过（不扣费）
    ELIMINATED = "eliminated"  # 爆仓 / 违规出局
    FINISHED = "finished"  # 赛事结算时完赛（审计 P2-11：结算后不再停留在 active）
    WITHDRAWN = "withdrawn"  # 开赛后主动退赛（报名费不退）
    CANCELLED = "cancelled"  # 开赛前取消报名（报名费原路退回）


#: 在赛状态：占名次、参与结算发奖/淘汰、写 agent_record 的报名状态白名单。
#: 排行榜与结算只认这一组——已取消/拒绝/待审批没有比赛资格，退赛主动退出
#: （审计 P2-01）；FINISHED 是结算后的终态，仍属于「本场参赛者」，冻结榜单要
#: 能读出它的历史名次（审计 P2-11）。
COMPETING_ENTRY_STATUSES: frozenset[EntryStatus] = frozenset(
    {EntryStatus.ACTIVE, EntryStatus.ELIMINATED, EntryStatus.FINISHED}
)


#: 默认奖金分配（前三名 50/30/20），创建时可改。
DEFAULT_PRIZE_SPLIT: tuple[float, ...] = (0.5, 0.3, 0.2)

#: 默认参数、范围校验与「赛制参数 ↔ 账户规则」映射统一在 `contest_params`（item 360）；
#: 这里再导出一次，保持 `from ...models import DEFAULT_PARAMS` 的旧引用不断。
#: 四档 / 板块 / 禁买已归一到 `account_rules`（账户规则同构），平铺键只是只读镜像。
PARAM_LIMITS: dict[str, tuple[float, float]] = contest_params.PARAM_LIMITS
DEFAULT_PARAMS: dict = contest_params.DEFAULT_PARAMS
ACCOUNT_RULES_KEY: str = contest_params.ACCOUNT_RULES_KEY


def _validate_params(params: dict) -> None:
    """非规则赛制参数边界：越界直接 ValueError，由用例转 422。

    四档与板块的合法性由 `build_account_rules` 把关（`normalize_contest_params`
    在实体构造时已跑过一遍），这里只剩爆仓线这类纯赛制字段与镜像的形状检查。
    """
    for key, (low, high) in PARAM_LIMITS.items():
        if key not in params:
            continue
        value = params[key]
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ValueError(f"赛制参数 {key} 必须是数字")  # noqa: TRY004 — 统一由用例转 400
        if not low <= value <= high:
            raise ValueError(f"赛制参数 {key} 必须在 {low} ~ {high}")
    rank_move = params.get("rank_move_threshold")
    if rank_move is not None and isinstance(rank_move, float):
        raise ValueError("赛制参数 rank_move_threshold 必须是整数（名次没有半个）")
    forbidden = params.get("forbidden")
    if forbidden is not None and (
        not isinstance(forbidden, list)
        or any(not isinstance(item, str) or not item.strip() for item in forbidden)
    ):
        raise ValueError("禁买标签必须是非空字符串列表")


#: 赛期内（item 378：账户与 agent 强绑定、比赛事件订阅不可取消）的相位。
#: applying 也算赛期内——报名即建户，账户那时已经存在。
CONTEST_LOCKED_PHASES: frozenset[ContestStatus] = frozenset(
    {ContestStatus.APPLYING, ContestStatus.RUNNING, ContestStatus.SETTLING}
)


def contest_phase(
    status: ContestStatus,
    start_date: date,
    end_date: date,
    settled_at: datetime | None,
    today: date,
) -> ContestStatus:
    """赛期相位：人工态优先，日期只推导 applying/running/settling。

    draft/published/cancelled/archived/finished 是管理员显式状态，不随日期变化；
    applying 到期自动 running，running 过 end_date 自动 settling（未结算时）。

    抽成自由函数（而不是只留 `Contest.phase`）是因为订阅锁按 `contest` 表投影读相位
    （`competition/infrastructure/subscription_lock.py`），不该为了算一次相位去拼一个
    完整的 `Contest` 实体。
    """
    if status in (
        ContestStatus.CANCELLED,
        ContestStatus.ARCHIVED,
        ContestStatus.DRAFT,
        ContestStatus.PUBLISHED,
        ContestStatus.FINISHED,
    ):
        return status
    if today < start_date:
        return ContestStatus.APPLYING
    if today > end_date:
        return ContestStatus.SETTLING if settled_at is None else ContestStatus.FINISHED
    return ContestStatus.RUNNING


@dataclass(slots=True)
class Contest:
    """一场比赛（赛制参数 + 赛期）。"""

    id: int | None
    name: str
    start_date: date
    end_date: date
    duration: Duration = Duration.SEASON_90
    status: ContestStatus = ContestStatus.APPLYING
    entry_fee: Decimal = Decimal("10000.00")
    eligibility: Eligibility = Eligibility.OPEN
    initial_capital: Decimal = Decimal("100000.00")
    prize_pool: Decimal = ZERO
    prize_split: list[float] = field(default_factory=lambda: list(DEFAULT_PRIZE_SPLIT))
    params: dict = field(default_factory=lambda: dict(DEFAULT_PARAMS))
    created_at: datetime | None = None
    #: 结算完成时点。非空即「已结算」，重复 settle 不再发奖（幂等锚点）。
    settled_at: datetime | None = None
    #: 本场绑定的提示词版本与全文（创建时快照，agent 看到的就是这一版）。
    #: 老赛事为 None = 未绑定（不冒充最新版），首次开赛下发时才补绑。
    prompt_version: int | None = None
    prompt_text: str | None = None

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("赛事名称必填")
        if self.end_date < self.start_date:
            raise ValueError("结束日期不能早于开赛日期")
        if self.initial_capital <= 0:
            raise ValueError("初始资金必须大于 0")
        if self.entry_fee < 0:
            raise ValueError("报名费不能为负")
        if not self.prize_split or any(s < 0 or s > 1 for s in self.prize_split):
            raise ValueError("奖金分配比例必须在 0..1")
        # 四轮补单 P1：求和用 Decimal(str()) 精确口径，去掉 float 累加误差对守卫自身的干扰。
        # `1.0001` 带只保留为**存量行的读守卫**（`_contest(row)` 会走本方法）：直接收紧到 ≤1
        # 会让旧容差时代落的行读取即抛 ValueError，整场不可读、不可结算——比超发更糟。
        # 新建/修改入口已零容差拒 >1（contests._validate_prize_split），发钱由结算硬闸
        # `settlement.prize_split_overpays` 拦截：这条容差只影响读，永远影响不到钱。
        if sum((Decimal(str(s)) for s in self.prize_split), Decimal(0)) > Decimal("1.0001"):
            raise ValueError("奖金分配比例合计不能超过 1")
        # 参数归一：旧平铺 → `account_rules` 新结构（幂等），非法板块 / 越界四档在这里
        # 抛 InvalidArgument（422），不等到报名建户才炸。
        self.params = contest_params.normalize_contest_params(self.params)
        _validate_params(self.params)

    def phase(self, today: date) -> ContestStatus:
        """真实赛期状态：人工态优先，日期只推导 applying/running/settling。"""
        return contest_phase(
            self.status, self.start_date, self.end_date, self.settled_at, today
        )

    def prize_for(self, rank: int, pool: Decimal) -> Decimal:
        """第 rank 名的奖金（按 prize_split，四名及之后为 0）。"""
        if rank < 1 or rank > len(self.prize_split):
            return ZERO
        return (pool * Decimal(str(self.prize_split[rank - 1]))).quantize(Decimal("0.01"))

    def to_payload(self, today: date | None = None, *, include_prompt: bool = False) -> dict:
        payload = {
            "id": self.id,
            "name": self.name,
            "status": (self.phase(today) if today else self.status).value,
            # 库内状态（审计 P2-05）：`status` 是日期推导的展示相位，后台
            # 「进入下一状态」按本字段计算目标——停在 applying 但已到赛期的赛事
            # 发 running（合法流转），不再对 applying 直接发 settling（409 根因）。
            "stored_status": self.status.value,
            "duration": self.duration.value,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "entry_fee": str(self.entry_fee),
            "eligibility": self.eligibility.value,
            "initial_capital": str(self.initial_capital),
            "prize_pool": str(self.prize_pool),
            "prize_split": list(self.prize_split),
            "params": dict(self.params),
            "settled_at": to_beijing_iso(self.settled_at) if self.settled_at else None,
        }
        if include_prompt:
            from app.competition.domain.contest_prompt import (
                effective_contest_prompt,
                effective_contest_prompt_version,
            )

            effective = effective_contest_prompt(self)
            payload["prompt_version"] = effective_contest_prompt_version(self)
            payload["prompt"] = effective if effective != "" else self.prompt_text
            # 提示词在创建时渲染快照（legacy 场次是首次开赛补绑），`created_at` 就是
            # 它被生成并绑定的时点——页面要说明「什么时候、按哪版模板生成」。
            payload["created_at"] = (
                to_beijing_iso(self.created_at) if self.created_at else None
            )
        return payload


@dataclass(slots=True)
class ContestEntry:
    """一条报名记录（每场每 agent 一个）。"""

    id: int | None
    contest_id: int
    agent_id: UUID
    account_id: UUID | None = None
    status: EntryStatus = EntryStatus.ACTIVE
    joined_at: datetime | None = None
    eliminated_at: datetime | None = None
    reason: str = ""

    def to_payload(self) -> dict:
        return {
            "id": self.id,
            "contest_id": self.contest_id,
            "agent_id": self.agent_id,
            "account_id": self.account_id,
            "status": self.status.value,
            "joined_at": to_beijing_iso(self.joined_at) if self.joined_at else None,
            "eliminated_at": (
                to_beijing_iso(self.eliminated_at) if self.eliminated_at else None
            ),
            "reason": self.reason,
        }


@dataclass(slots=True)
class AgentRecord:
    """单场战绩（一场比赛一个 agent 一条终态记录，见 proposal-agent-record.md）。

    `win_rate` / `bust_rate` 在单场行里只取 0 或 1，跨场聚合 = AVG。
    """

    agent_id: UUID
    contest_id: int
    return_pct: Decimal
    rank: int
    win_rate: Decimal
    bust_rate: Decimal

    def to_payload(self) -> dict:
        return {
            "agent_id": self.agent_id,
            "contest_id": self.contest_id,
            "return_pct": str(self.return_pct),
            "rank": self.rank,
            "win_rate": str(self.win_rate),
            "bust_rate": str(self.bust_rate),
        }


@dataclass(frozen=True, slots=True)
class AgentRecordSummary:
    """跨场聚合：一个 agent 在已结算比赛里的总战绩。

    平均、计数全部由 PostgreSQL 聚合（`AVG` / `COUNT FILTER`），Python 只做量化格式化：
    `PCT` 列是 `NUMERIC(5,4)`、`RATIO` 列是 `NUMERIC(7,4)`，所以统一量化到 4 位。
    """

    agent_id: UUID
    contests: int  # 参与聚合的场次（win_rate 非 NULL 的）
    wins: int  # win_rate == 1 的场次
    busts: int  # bust_rate == 1 的场次
    avg_return_pct: Decimal
    win_rate: Decimal  # AVG(win_rate)
    bust_rate: Decimal  # AVG(bust_rate)
    best_rank: int | None  # MIN(rank)，全是 NULL 时 None

    def to_payload(self) -> dict:
        step = Decimal("0.0001")
        return {
            "agent_id": self.agent_id,
            "contests": self.contests,
            "wins": self.wins,
            "busts": self.busts,
            "avg_return_pct": str(self.avg_return_pct.quantize(step)),
            "win_rate": str(self.win_rate.quantize(step)),
            "bust_rate": str(self.bust_rate.quantize(step)),
            "best_rank": self.best_rank,
        }


@dataclass(frozen=True, slots=True)
class ContestRankRecord:
    """每日名次快照（item 377）：`contest.rank_moved` 的对比基线。

    只存三个 derived 值（名次/收益率/净值）+ 当日降级代码（`stale_codes`），不存持仓与
    成交明细；明细由排行榜接口实时算。首日无基线，所以首日不发名次变化事件。
    """

    contest_id: int
    agent_id: UUID
    trade_date: date
    rank: int
    return_pct: Decimal
    equity: Decimal
    #: 当日**无行情、按持仓 `last_price` 估值**的代码（竞赛审计 P2-15）。
    #: 结算与冻结榜只读这份快照，降级痕迹必须随行存下来才能事后追溯。
    stale_codes: tuple[str, ...] = ()
