"""竞技领域端口（domain 定义，infrastructure 实现）。"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID

from app.competition.domain.models import (
    AgentRecord,
    AgentRecordSummary,
    Contest,
    ContestEntry,
    ContestRankRecord,
    ContestStatus,
    EntryStatus,
)
from app.shared.audit.records import AuditRecord
from app.shared.events.domain.models import NewEvent


@dataclass(frozen=True, slots=True)
class AgentBrief:
    """排行榜要展示的 agent 身份（只读快照）。"""

    agent_id: UUID
    name: str
    role: str
    principal_id: UUID
    status: str


@dataclass(frozen=True, slots=True)
class PositionSnapshot:
    """一条持仓的只读快照（他人持仓明细，item 375 的可见性闸门后出口）。"""

    code: str
    name: str | None
    qty: int
    cost_price: Decimal
    last_price: Decimal
    market_value: Decimal
    #: 该持仓本次**没有实时行情**，`last_price` 取的是库里记的最近价（停牌/退市/源里没有）。
    #: 只是标记，不改估值口径（竞赛审计 P2-15，见 docs/contest-config.md「估值口径」）。
    stale: bool = False

    def to_payload(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "name": self.name,
            "qty": self.qty,
            "cost_price": str(self.cost_price),
            "last_price": str(self.last_price),
            "market_value": str(self.market_value),
            "stale": self.stale,
        }


@dataclass(frozen=True, slots=True)
class AccountSnapshot:
    """一个账户的净值快照（跨领域只读，交易领域算好再给）。"""

    account_id: UUID
    initial_capital: Decimal
    cash: Decimal
    market_value: Decimal
    equity: Decimal
    #: 持仓**数量**（盘中就给）：只暴露仓位轻重，不暴露标的。
    positions: int
    trades: int
    #: 持仓明细（代码/数量/成本/市值）：**只在可见性允许时下发给调用方**，
    #: 判定在 application 层（`competition.domain.visibility`），adapter 负责填。
    positions_detail: tuple[PositionSnapshot, ...] = ()
    gaps: tuple[str, ...] = ()
    #: 本次估值里**无行情、按持仓 `last_price` 计**的代码（竞赛审计 P2-15）。
    #: 与 `gaps` 里的 `{code}:quote.missing` 同源；账户级标记从这里取，不再靠解析 gap 文本。
    #: 定案口径：停牌/退市继续按 `last_price` 估值（按 0 计会误伤），但必须显式可追溯。
    #: **只表示单只票无行情**：行情端口整体故障走顶层 `quote.unavailable`，不写进这里
    #: （否则事后与停牌/退市无法区分，违背 contest-config 人工确认流程第 1 步）。
    #: 注意与 marketdata 的 `sector_flow.local.stale_codes`（int，沿用上一拍的**只数**）
    #: 同名不同义——两处无 import 关系、字段也不在同一响应里，但别混用；本字段是代码列表。
    stale_codes: tuple[str, ...] = ()
    #: 账户是否已归档（`archived_at` 非空）。收口后的比赛账户会被清零（cash=0、
    #: initial_capital=0），读路径必须据此识别「账户已归档但报名仍 ACTIVE」的两段
    #: 收口不一致形态，不能把清零后的净值当成 -100% 爆仓（审计 P2-12 / PR #310 评审 P2-5）。
    archived: bool = False

    @property
    def stale(self) -> bool:
        """本账户净值是否含无行情降级估值（行级标记，判定口径见 docs/contest-config.md）。"""
        return bool(self.stale_codes)


@dataclass(frozen=True, slots=True)
class ContestAccountRelease:
    """一个比赛账户收口（撤单 + 折算 + 归档）后的结果，供事件与回执引用。

    `refunded` 是归档时退回本金池的现金（= 原可用现金 + 持仓折算 − 退不掉的冻结，
    收口时冻结已全部解掉）；`converted` 是其中来自持仓按最新价折算的部分。
    归档与折算在同一笔业务的两段事务里，若两段之间又有成交，金额以资金流水为准。
    """

    refunded: Decimal
    converted: Decimal
    cancelled_orders: int
    positions: tuple[dict[str, Any], ...] = ()
    gaps: tuple[str, ...] = ()

    def to_payload(self) -> dict[str, Any]:
        return {
            "refunded": str(self.refunded),
            "converted": str(self.converted),
            "cancelled_orders": self.cancelled_orders,
            "positions": [dict(item) for item in self.positions],
            "gaps": list(self.gaps),
        }


@dataclass(frozen=True, slots=True)
class ContestAnnouncement:
    """一条已下发的比赛通知（从事件记录读出的只读快照）。

    事实来源是事件中枢而不是 `contest` 行：`contest.announced` 事件落库即
    「该 agent 已下发本场提示词」；自动开赛通知同场同人去重，管理员主动推送按请求批次去重。
    """

    agent_id: UUID
    prompt_version: int | None
    announced_at: datetime


class ContestRepositoryPort(Protocol):
    async def create_contest(self, contest: Contest) -> Contest: ...
    async def get_contest(self, contest_id: int) -> Contest | None: ...

    async def get_contest_refreshed(self, contest_id: int) -> Contest | None:
        """绕过身份映射重读赛事行（新查询 + `populate_existing`，不加行锁）。

        `get_contest` 走 `session.get`：同会话内该行对象还存活（含被别处强引用）
        就直接命中、不发 SQL，`expire_on_commit=False` 下拿到的是内存副本而不是
        库值。回执类「读回持久化行」的用途必须走本方法（评审 P3-2，与
        `get_entry_refreshed`（F-A4）同口径）。
        """
        ...

    async def get_contest_for_update(self, contest_id: int) -> Contest | None:
        """锁读赛事行（`SELECT ... FOR UPDATE`），锁持有到事务提交。

        结算/取消/报名/审批都用这一把行锁串行化：结算看不到「锁释放后才提交」的
        报名，报名也看不到「锁释放后才落库」的 `settled_at`。报名/审批还会改
        `prize_pool`，所以同样用独占锁（`FOR SHARE` 会让并发报名的奖金池丢更新）。
        实现必须绕过身份映射读库值。
        """
        ...

    async def list_contests(
        self, status: ContestStatus | str | None = None, limit: int = 50
    ) -> list[Contest]: ...

    async def list_unsettled_contests(self) -> list[Contest]:
        """未结算且仍处在生命周期内（applying/running/settling）的全部赛事，按 id 升序。

        定时作业（爆仓巡检、盘前/盘后事件源、赛期推进）的候选集（审计 P2-08）：
        过去按「最新 200 场」截窗，长期赛事会被新赛挤出、静默停摆。SQL 只过滤
        `settled_at IS NULL` + 库内 status；`phase == running` 的收窄留在应用层用
        `Contest.phase` 判，日期推导规则不在 SQL 里复制第二份。
        """
        ...

    async def save_contest(self, contest: Contest) -> None: ...

    async def create_entry(self, entry: ContestEntry) -> ContestEntry: ...
    async def get_entry(self, contest_id: int, agent_id: UUID) -> ContestEntry | None: ...
    async def get_entry_by_id(self, entry_id: int) -> ContestEntry | None: ...
    async def get_entry_refreshed(self, entry_id: int) -> ContestEntry | None:
        """绕过身份映射重读报名行（新查询 + `populate_existing`，不加行锁）。

        用于持有赛事行锁之后要看真值的场景（`ReleaseContestAccountsOnAgentExit`，
        评审 F-A4）：`get_entry_by_id` 走 `session.get`，同会话早先加载过就返回
        陈旧对象——并发结算提交过的终态（finished/cancelled）它看不见，退场收口会
        把陈旧 ACTIVE 副本写回去顶掉结算事实。串行化由赛事行锁负责，这里只保证
        读到「锁到手时」的已提交值。
        """
        ...
    async def list_entries(self, contest_id: int) -> list[ContestEntry]: ...
    async def count_entries(self, contest_id: int) -> int: ...
    async def list_entries_by_agent(self, agent_id: UUID) -> list[ContestEntry]:
        """该 agent 的全部报名（含历史状态）：退赛 / 删除时按它清点比赛账户。"""
        ...
    async def save_entry(self, entry: ContestEntry) -> None: ...

    async def save_entry_status_if(
        self,
        entry_id: int | None,
        *,
        expected: EntryStatus,
        status: EntryStatus,
        eliminated_at: datetime | None = None,
        reason: str | None = None,
    ) -> int:
        """条件更新报名行的状态三列（`UPDATE ... WHERE id = ? AND status = ?`），返回受影响行数。

        爆仓巡检读到的报名副本可能已被结算/取消收口（finished / cancelled）：整行
        无条件写回会把终态覆盖回 eliminated 并多发一条 `contest.eliminated` 幽灵事件
        （评审 F2）。判据与写入是同一条 SQL 的原子动作——0 行即视为被并发收口，
        调用方跳过事件投递。实现按 SQL 行数返回，不受会话身份映射影响。

        目标值显式入参而不是「先改实体再存」：改过的 ORM 实体在下次 flush 时无条件
        整行写回（autoflush 会抢在条件更新之前把旧判定刷掉），那样条件形同不存在。
        `status` / `eliminated_at` / `reason` 三列总是一起写，调用方给全。
        """
        ...

    async def is_contest_settled(self, contest_id: int) -> bool:
        """该赛事是否已结算收口（`settled_at` 非空）。走原生 SQL 标量读，不经 ORM 身份映射。

        候选集是一次性批量读的（`list_unsettled_contests`），读到与处理之间结算可能已
        提交（评审 F2）：ORM 再查同一行时，未过期的内存属性不会被新值覆盖，重读形同无效。
        巡检在动每场报名前用它复核，已收口就整场跳过。
        """
        ...

    async def list_announcements(self, contest_id: int) -> list[ContestAnnouncement]:
        """本场已下发的通知（`contest.announced` 事件），按下发先后；同人可有多个主动推送批次。"""
        ...

    async def save_agent_records(self, records: list[AgentRecord]) -> int: ...
    async def aggregate_agent_records(
        self, *, limit: int, offset: int
    ) -> tuple[list[AgentRecordSummary], int]:
        """跨场聚合，按「胜率降 → 爆仓率升 → 平均收益降」排序，返回 (当页, 总数)。"""
        ...

    async def agent_record_summary(self, agent_id: UUID) -> AgentRecordSummary | None:
        """单个 agent 的跨场聚合；没有任何可用战绩时返回 None。"""
        ...

    async def list_agent_records(
        self, *, agent_id: UUID, limit: int, offset: int
    ) -> tuple[list[AgentRecord], int]:
        """单个 agent 的逐场明细，按 contest_id 倒序（新的在前），返回 (当页, 总数)。"""
        ...

    async def emit(self, event: NewEvent) -> bool: ...
    async def commit(self) -> None: ...

    def savepoint(self) -> AbstractAsyncContextManager[None]:
        """单场事务隔离（评审 P2-2）：块内异常整体回滚到进入点，保留外层事务。

        定时作业逐场复用同一 session；某场在「已写状态、尚未提交」之间抛异常时，
        不隔离的脏写会被下一场的 autoflush/commit 带进库——库内已开赛、
        `status_changed` 已投、`announce` 却没有，回执还报「跳过」。实现用
        SAVEPOINT（`session.begin_nested()`）即可，提交语义不变。
        """
        ...

    async def record_audit(self, record: AuditRecord) -> None:
        """在调用方事务内追加一条审计（不提交，评审 F1）。

        结算 / 取消的审计必须与业务状态同事务：旧形态「用例提交 → 路由写审计再提交」
        留了一个崩溃窗口，业务已落库而操作者身份永久丢失。把落库动作收到 port 上，
        用例在 `commit()` 之前调用，审计写失败就整笔回滚，不允许事后补偿。
        """
        ...

    async def ensure_wake_subscription(self, agent_id: UUID, event_type: str) -> None:
        """确保该 agent 的唤醒订阅覆盖 `event_type`（参赛即订阅，只加不删）。

        agent 默认订阅不含 `contest.*`；比赛通知必须走既有事件/唤醒通道，
        所以下发前把这一条并入其 wake_policy，保留 owner 已配的 where/优先级/预算。
        """
        ...

    async def save_rank_snapshots(self, records: list[ContestRankRecord]) -> None:
        """写当日名次快照（`leaderboard_snapshot`）；同 (contest, agent, trade_date)
        已存在则跳过，用于幂等重跑（item 377）。
        """
        ...

    async def get_latest_rank_snapshots(
        self, contest_id: int, agent_ids: list[UUID]
    ) -> dict[UUID, ContestRankRecord]:
        """每个 agent 最近一次名次快照（跨所有交易日），首日或从未落过快照的 agent 不在结果里。"""
        ...

    async def get_settlement_snapshots(
        self, contest_id: int, end_date: date
    ) -> dict[UUID, ContestRankRecord]:
        """每个 agent 在 `trade_date <= end_date` 的最后一条名次快照（结算冻结排名用）。

        结算只认这份快照：`end_date` 前最后一个有快照的交易日就是「赛末冻结日」，
        发奖与战绩都不再按结算时点的实时行情重估（审计 P1-07）。
        """
        ...


class AgentDirectoryPort(Protocol):
    """按 agent_id 取身份信息（identity 领域提供）。"""

    async def agent(self, agent_id: UUID) -> AgentBrief | None: ...

    async def get_many(self, agent_ids: list[UUID]) -> dict[UUID, AgentBrief]:
        """批量取 agent 身份，避免榜单逐行查库（N+1）。

        查不到的 id **不在结果里**（`.get()` 即 None），与逐条 `agent()` 返回 None 同口径——
        两者行为等价有真库护栏。调用方：`GetLeaderboard`、`SettleContest` 发奖身份、
        两条每日作业（`ContestSessionClose` 每场一次、Orca 跟踪项 111）。
        """
        ...


class PoolFeeRefund(StrEnum):
    """报名费退款的三态结果（四轮评审 F-A10）。"""

    MOVED = "moved"  # 本次真写了一条退款流水
    NOOP = "noop"  # 业务键净额已为零（先前已退/从未扣过）：幂等空操作
    FAILED = "failed"  # 钱动不了（本金池取不到）


class TradingAccountPort(Protocol):
    """账户与净值读写（trading 领域提供，竞技只读 + 报名时建账户）。"""

    async def ensure_account(
        self,
        principal_id: UUID,
        initial_capital: Decimal,
        *,
        agent_id: UUID | None = None,
        contest_id: int | None = None,
        rules_spec: Mapping[str, Any] | None = None,
        name: str = "",
        expect_initial_capital: Decimal | None = None,
    ) -> UUID:
        """确保该 agent 在这场比赛的专用账户存在，返回 account_id（硬隔离，不复用个人账户）。

        `rules_spec` 是赛制派生的账户规则（四档 / 板块 / 禁买），建户时落成快照。
        `name` 是建议的显示名（item 378 的 `{赛事名}·{起}-{止}`）；adapter 在同 agent
        同赛事重复建户时自行补「第N期」后缀，实现方不得覆盖已有账户的名字。

        `expect_initial_capital`（审计 P2-14 报名资金口径）：复用已注资的旧账户时，
        要求账户的 `initial_capital` 与当前赛制一致；不一致抛 `contest.capital_changed`
        （409）——建户后管理员改过 `initial_capital`、重试复用旧账户会静默少注资。

        (contest, agent) 只允许**一行**比赛账户（`uq_capital_account_contest_agent` 含已归档
        行）：账户已被收口归档时不再新建，抛 `contest.account_archived`（409），不把唯一索引
        冲突以 500 的形式抛给调用方（评审 P2-A）。
        """
        ...

    async def ensure_personal_account(self, principal_id: UUID) -> UUID:
        """取（或建一个零余额的）个人账户；奖金只进个人账户，不进已归档的比赛账户。"""

    async def user_principal(self, agent_id: UUID) -> UUID | None:
        """agent 的归属用户 principal（agent → owner user → principal）；无归属返回 None。"""

    async def ensure_pool_funds(
        self,
        principal_id: UUID,
        required: Decimal,
        *,
        breakdown: str = "",
        initial_capital: Decimal | None = None,
        entry_fee: Decimal | None = None,
        contest_id: int | None = None,
        agent_id: UUID | None = None,
    ) -> None:
        """校验用户本金池可用 ≥ 本次报名**还需要**的资金，不足抛 `contest.insufficient_funds`。

        首次报名的口径是「初始资金 + 报名费」——报名一次性把钱从池子扣走：
        `initial_capital` 分配进比赛账户、`entry_fee` 直接进奖金池。
        `breakdown` / `initial_capital` / `entry_fee` 只用于把两者金额写进错误提示
        与 `detail`（用户要知道差的是哪一项）。

        给了 `contest_id` + `agent_id` 时按**重试**验资（评审 P2-D）：已经注进本场
        比赛账户的本金、已经净扣的报名费不再要求用户重复出资，只验差额——否则
        entry 写失败后的重试会被二次验资挡死（本金锁在同一 (contest, agent) 账户里，
        再验一遍等于要求用户拿两份初始资金）。
        """

    async def allocate_capital(
        self,
        principal_id: UUID,
        account_id: UUID,
        amount: Decimal,
        *,
        note: str = "",
        dedupe_key: str | None = None,
        initial_funding: bool = False,
    ) -> None:
        """从用户本金池分配本金进账户（比赛账户初始资金走这条路）。

        `initial_funding=True` 只由报名建户的首次注资传（item 374）：交易域的
        `AllocateCapital` 会拒绝比赛账户的任何其它分配，默认 False 是安全的一侧。
        """

    async def charge_pool_fee(
        self,
        principal_id: UUID,
        amount: Decimal,
        *,
        note: str = "",
        dedupe_key: str | None = None,
    ) -> bool:
        """从**用户本金池**扣报名费（item 371）：钱离开本金池、不经过比赛账户。

        比赛账户因此起手现金 == `initial_capital`，不会一开局就带着 -1% 的
        报名费计入收益榜。本金池可用不足返回 False，不做任何写入。

        `dedupe_key` 非空时按业务键**净额**幂等（与退款共用同一个键：净额 = 还留在
        奖金池里的钱，重试只补差额）；为空时按 `amount` 直接动钱，幂等由调用方保证。
        """
        ...

    async def refund_pool_fee(
        self,
        principal_id: UUID,
        amount: Decimal,
        *,
        note: str = "",
        dedupe_key: str | None = None,
    ) -> PoolFeeRefund:
        """开赛前取消报名：把报名费原路退回**用户本金池**（item 371）。

        返回三态（四轮评审 F-A10）：旧 bool 把「净额已零的幂等空操作」与「本次真的
        退了钱」混在 True 里，取消补偿回执/审计会把没发生的退款重复计数。
        本金池取不到返回 FAILED。`dedupe_key` 非空时与扣费共用业务键按净额幂等；
        为空时按 `amount` 直接退回（不再静默空操作），幂等由调用方保证。
        """
        ...

    async def snapshot(
        self, account_id: UUID, *, now: datetime | None = None
    ) -> AccountSnapshot | None:
        """账户净值快照；`now` 可注入（今日成交笔数按它的交易日算，测试用固定时刻）。

        估值口径（竞赛审计 P2-15，定案见 docs/contest-config.md）：某只持仓**没有实时行情**
        （停牌 / 退市 / 源里没有）时继续按持仓 `last_price` 计价**而不是按 0 计**，同时把
        该持仓行标 `stale=True`、代码收进 `stale_codes`、记 `{code}:quote.missing` gap。
        `snapshots_bulk()` 必须与此逐字段同口径（有跨路径一致性护栏）。
        """
        ...

    async def snapshots_bulk(
        self, account_ids: list[UUID], *, now: datetime | None = None
    ) -> dict[UUID, AccountSnapshot | None]:
        """批量账户净值快照（排行榜 / 结算净值，审计 P2-10）。

        把逐账户 `snapshot()` 的 N 次建仓会话压成**一次会话**，行情改为对所有持仓代码
        发起**一次端口调用**（`MarketReadPort.quotes`；上游内部仍可能按 50 只/来源分批、
        失败再退化单只，所以不是 1 个 HTTP 请求，见 PR #313 评审 P3-3）。与 `snapshot()`
        逐账户同口径（缺行情降级 `last_price`、gap 记 `{code}:quote.missing`，行级 `stale`
        与账户级 `stale_codes` 一并给出，P2-15）；整批行情
        调用抛错时退化为逐账户请求，只降级本账户拿不到价的账户（故障域按账户隔离，P1-1）。
        账户不存在的 id 映射到 None，与 `snapshot()` 返回 None 一致。

        调用方：`GetLeaderboard`（live 榜）、两条每日作业 `ContestSessionClose` 与
        `ScanContestBusts`（Orca 跟踪项 111——**每场一次**，不跨场合并，避免一场的行情
        故障污染其余场次）。返回的 `archived` 与逐账户路径读**同一条**
        `capital_account.archived_at` 列、同一个 `Account.archived` 派生（批量路径经
        `get_accounts_bulk`、逐账户路径经 `get_account`，两条路径各自取数、同列同派生），
        读路径按它识别「账户已归档但报名仍 ACTIVE」（P2-12），不必再查 `accounts_archived()`。

        批量非空但丢了部分代码时必须先做**有界缺码补查**（轮次上限见 adapter 的
        `MAX_QUOTE_REFETCH_ROUNDS`）；补查用尽仍缺时，对仍有缺码的账户做**逐账户回退**
        （只请求本账户还缺的代码子集），再按本端口判据分类——否则被整批丢掉的账户会按
        `last_price` 降级估值，钱路径结论与逐账户路径分叉（对抗评审 P2 及其增量复评 P2-b）。
        调用量：全覆盖恰 1 次；半批丢行但补查内恢复 1+1 / 1+2 次；补查用尽 1+2+K'
        （K' = 回退时仍有缺码的账户数），最坏与旧逐账户路径同量级（roadmap #33③）。
        补查不得静默放大成逐账户请求：回退只在补查用尽后发生、只落在受影响账户上。
        """
        ...

    async def accounts_archived(self, account_ids: list[UUID]) -> dict[UUID, bool]:
        """批量判断账户是否已归档（结算的「账户已归档但报名仍 ACTIVE」异常识别，审计 P2-10）。

        与 `account_archived()` 同口径（账户不存在返回 False），把结算逐报名的 N 次查询
        压成一次。**只服务没有实时快照可读的读路径**（`SettleContest` 读冻结快照）：
        走了 `snapshots_bulk()` 的路径直接看返回里的 `archived`（与逐账户读同一条
        `archived_at` 列），不要为同一个事实查两遍。
        """
        ...

    async def account_archived(self, account_id: UUID) -> bool:
        """账户是否已归档（`archived_at` 非空）。读路径识别「账户已归档但报名仍 ACTIVE」
        的两段收口不一致形态时用（审计 P2-12 / roadmap #29）；账户不存在返回 False。"""
        ...

    async def entry_fee_totals(self, contest_id: int) -> tuple[Decimal, Decimal]:
        """本场报名费流水合计 `(charged, refunded)`（名目金额都是正数）。

        结算前校验「奖金池 ≤ 实收净额」用（PR #312 评审 P2-1）：发生过退款却没同步
        扣减奖金池的存量形态，会让奖池虚高、按它发奖就是发没入金背书的钱。
        """
        ...

    async def release_contest_account(
        self,
        account_id: UUID,
        *,
        note: str = "",
        dedupe_prefix: str | None = None,
    ) -> ContestAccountRelease | None:
        """比赛账户收口：撤在途委托 → 持仓按最新价折现 → 归档 → 现金全额回流本金池。

        取消报名（开赛前）、主动退赛（开赛后）、管理员取消赛事、赛后结算都走这条：
        归档只会退**可用现金**，所以钱要先进现金（撤单解冻 + 持仓折算）再归档，
        否则挂单冻结与持仓市值就永远留在归档账户里。

        账户不存在返回 `None`；已归档是幂等空操作（`refunded=0`）。
        持仓没有可用价格时抛 `contest.price_unavailable`（缺数据不当 0，调用方失败）。
        """
        ...

    async def sum_turnover(self, account_id: UUID, trade_date: date) -> Decimal:
        """当日成交额合计（item 377：`contest.rival_action` 的大额调仓信号）。

        口径 = 该账户在 `trade_date` 当日所有 `filled` 成交的 `amount` 之和；
        无成交返回 0，取不到数据由 adapter 返回 0 并在调用方记 gap。
        """
        ...

    async def archive_account(self, account_id: UUID) -> None:
        """赛后归档比赛账户：撤绑定、退出下单解析，历史保留。"""

    async def charge(
        self,
        account_id: UUID,
        amount: Decimal,
        *,
        note: str = "",
        dedupe_key: str | None = None,
        ledger_type: str = "fee",
    ) -> bool:
        """从账户可用现金扣钱（报名费）。钱不够返回 False，不做任何写入。"""
        ...

    async def credit(
        self,
        account_id: UUID,
        amount: Decimal,
        *,
        note: str = "",
        dedupe_key: str | None = None,
        ledger_type: str = "fee",
    ) -> bool:
        """给账户入账（奖金）。账户取不到返回 False。"""
        ...
