"""竞技领域模型：赛事 / 报名 / 排行榜（`docs/contest-config.md`、`docs/agent-cycle-and-arena.md`）。

纯数据 + 不变量，零框架依赖。赛制**全字段参数化**（管理员填表下单，不写死代码），
本模块只定义字段与取值范围，具体数值由创建赛事时传入。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from app.shared.kernel.time import to_beijing_iso

ZERO = Decimal("0.00")

#: 开赛通知事件类型（item 160 下发、下发状态查询读回，同一口径只此一处）。
#: 放 domain 是因为 infrastructure 读事件记录时不能反过来 import application。
CONTEST_ANNOUNCED_EVENT = "contest.announced"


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
    WITHDRAWN = "withdrawn"  # 开赛后主动退赛（报名费不退）
    CANCELLED = "cancelled"  # 开赛前取消报名（报名费原路退回）


#: 默认奖金分配（前三名 50/30/20），创建时可改。
DEFAULT_PRIZE_SPLIT: tuple[float, ...] = (0.5, 0.3, 0.2)

#: 默认交易约束与预算参数（contest-config §2.3–§2.7）。
#: 赛制参数的范围校验（管理员可改，但不能改成越界值）
PARAM_LIMITS: dict[str, tuple[float, float]] = {
    "max_position_pct": (0.0, 1.0),
    "max_gross_pct": (0.0, 1.5),
    "max_daily_loss_pct": (0.0, 0.5),
    "max_trades_per_day": (0, 100),
    "bust_threshold": (-1.0, 0.0),
}

DEFAULT_PARAMS: dict = {
    "allow_boards": "all",
    "forbidden": ["ST", "次新"],
    "max_position_pct": 0.20,
    "max_gross_pct": 1.0,
    "max_daily_loss_pct": 0.05,
    "max_trades_per_day": 5,
    "bust_threshold": -0.90,
    "bust_exit": True,
    "allow_transfer": False,
    "token_per_wake": 30000,
    "token_per_day": 150000,
    "freeze_memory": True,
    "merge_after": True,
}


def _validate_params(params: dict) -> None:
    """赛制参数边界：越界直接 ValueError，由用例转 400。"""
    for key, (low, high) in PARAM_LIMITS.items():
        if key not in params:
            continue
        value = params[key]
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ValueError(f"赛制参数 {key} 必须是数字")  # noqa: TRY004 — 统一由用例转 400
        if not low <= value <= high:
            raise ValueError(f"赛制参数 {key} 必须在 {low} ~ {high}")
    forbidden = params.get("forbidden")
    if forbidden is not None and (
        not isinstance(forbidden, list)
        or any(not isinstance(item, str) or not item.strip() for item in forbidden)
    ):
        raise ValueError("禁买标签必须是非空字符串列表")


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
        if sum(self.prize_split) > 1.0001:
            raise ValueError("奖金分配比例合计不能超过 1")
        _validate_params(self.params)

    def phase(self, today: date) -> ContestStatus:
        """真实赛期状态：人工态优先，日期只推导 applying/running/settling。

        draft/published/cancelled/archived/finished 是管理员显式状态，不随日期变化；
        applying 到期自动 running，running 过 end_date 自动 settling（未结算时）。
        """
        if self.status in (
            ContestStatus.CANCELLED,
            ContestStatus.ARCHIVED,
            ContestStatus.DRAFT,
            ContestStatus.PUBLISHED,
            ContestStatus.FINISHED,
        ):
            return self.status
        if today < self.start_date:
            return ContestStatus.APPLYING
        if today > self.end_date:
            return ContestStatus.SETTLING if self.settled_at is None else ContestStatus.FINISHED
        return ContestStatus.RUNNING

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
            payload["prompt_version"] = self.prompt_version
            payload["prompt"] = self.prompt_text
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
