"""trading 领域的端口（Protocol）：行情只读 + 持久化仓储。

依赖方向：`application → domain ← infrastructure`。应用层只认这里的接口，
测试可以注入内存假实现；`trading/infrastructure` 提供 SQLAlchemy / marketdata 适配器。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from app.shared.audit.records import AuditRecord
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.capabilities import can_trade
from app.shared.kernel.trading_rules import Side
from app.trading.domain.breaker import Breaker, BreakerKind, BreakerStatus
from app.trading.domain.capital import (
    CapitalPoolRow,
    CapitalTransferRecord,
    UserCapitalPool,
)
from app.trading.domain.equity_daily import EquityDaily
from app.trading.domain.fill_probability import FillFeatures
from app.trading.domain.kill_switch import KillSwitch
from app.trading.domain.mandate import AgentProfile
from app.trading.domain.models import (
    Account,
    AccountBinding,
    AuctionSettlement,
    AuctionSnapshot,
    BookView,
    LedgerEntry,
    Order,
    OrderStatus,
    Position,
    QuoteView,
    Security,
    T1Roll,
    Trade,
)
from app.trading.domain.rejections import OrderRejection
from app.trading.domain.selfcheck import CheckResult
from app.trading.domain.trade_rule import RuleType, TradeRule
from app.trading.domain.trigger import OrderTrigger, TriggerStatus


class SelfCheckPort(Protocol):
    """运维自检探针：一个探针回答一个问题，只读。

    `name` 是稳定标识（报告与前端都用它对齐）；`run()` 自己决定 ok/warn/fail，
    但**不记耗时**——`latency_ms` 由用例统一计时，避免每个探针各写一套。
    """

    name: str

    async def run(self) -> CheckResult: ...


class MarketReadPort(Protocol):
    """交易需要的行情切片：最新价 + 五档（matcher 每轮实时读，不落盘）。"""

    async def quote(self, code: str) -> QuoteView: ...

    async def auction_quote(self, code: str) -> QuoteView:
        """竞价时段取价：允许 `price <= 0`（09:15–09:25 尚未产生成交），

        但 `prev_close` 与涨跌停必须可用——竞价挂单的定价基准就是昨收/涨跌停，
        不能因为「最新价为 0」把整段竞价窗口拒掉（研究 R1）。
        """

    async def quotes(self, codes: list[str]) -> dict[str, QuoteView]: ...

    async def book(self, code: str) -> BookView: ...


class AgentProfilePort(Protocol):
    """principal → agent 档案的只读查询（熔断巡检要 agent_id + 该 agent 的 mandate）。

    trading 不认识 identity，由 `trading/infrastructure` 适配；查不到返回 `None`，
    巡检退回 Settings 默认阈值，事件 dedupe 退回 `p{principal_id}`（见 `Breaker.agent_key`）。
    """

    async def profile_of_principal(self, principal_id: UUID) -> AgentProfile | None: ...

    async def profile_of_agent(self, agent_id: UUID) -> AgentProfile | None: ...


@dataclass(frozen=True, slots=True)
class RoleTradingGate:
    """角色闸门的只读投影（来自 strategy `role` 表，经仓储 adapter）。

    只带下单路径需要的三个事实：角色名（报错用）、kind（报错用）、能不能开仓。
    `can_open` 的口径在 `app/shared/kernel/capabilities.py`——判据只有一份，
    `/agent/me`、MCP 工具过滤、这里都调同一个函数。
    """

    role: str
    kind: str
    trading_enabled: bool
    capabilities: tuple[str, ...]

    @property
    def can_open(self) -> bool:
        return can_trade(self.capabilities, self.trading_enabled)


@dataclass(frozen=True, slots=True)
class ContestTradeGate:
    """比赛账户交易闸门的只读投影（来自 competition `contest` 表，经仓储 adapter）。

    item 361：报名即建比赛账户，但**只有赛期内（`phase == running`）允许开仓**，
    报名期锁定、赛后结算/归档后不再放行。

    跨域不 import `competition.domain.models`（依赖方向只允许跨域只读投影），
    所以 `phase` 在这里按同一口径复制一份；两边改规则时必须一起改。原始 `status`
    一并保留，报错里能区分「applying 未开赛」「settling 结算中」「cancelled 取消」。
    """

    contest_id: int
    name: str
    status: str
    start_date: date
    end_date: date
    settled_at: datetime | None

    def phase(self, today: date) -> str:
        """真实赛期状态；口径同 `competition.domain.models.Contest.phase`。"""
        if self.status in ("cancelled", "archived", "draft", "published", "finished"):
            return self.status
        if today < self.start_date:
            return "applying"
        if today > self.end_date:
            return "settling" if self.settled_at is None else "finished"
        return "running"


class TradingRepository(Protocol):
    """交易仓储。写操作由应用层在同一个事务里调用，最后显式 `commit()`。"""

    # 账户
    async def get_account(
        self,
        account_id: UUID,
        *,
        for_update: bool = False,
        refresh: bool = False,
    ) -> Account | None:
        """按 id 取账户。**锁不是刷新**：`for_update` 只加行锁，`refresh` 才读库值。

        写路径不要用 `get_account(for_update=True)` 的返回值做「先读后整行写」：
        命中会话身份映射时它是读前快照（roadmap #20③）。需要锁内新值用
        `get_account_for_update` 或显式 `refresh=True`。会话里有未 flush 的 ORM
        改动时不要用 `refresh=True`：`populate_existing` 会覆盖未 flush 的内存改动。
        """
        ...

    async def get_account_for_update(
        self, account_id: UUID, *, refresh: bool = False
    ) -> Account | None:
        """锁内重读账户最新值（`SELECT ... FOR UPDATE`，绕过会话身份映射）。

        资金校验与冻结必须用这个，不能用 `get_account(for_update=True)` 的会话对象：
        后者命中身份映射时可能返回旧值，整行回写会覆盖并发成交/出入金（item 85 P0-2）。

        `refresh=True` 额外把会话里的 ORM 实例对齐到锁内行；默认 `False` 不碰身份
        映射。`refund_archived_account` 依赖列读看见同一事务刚写下的**未提交**
        `archived_at`（否则退款后的 `save_account` 会清空归档时间）；会话里有未 flush
        的 ORM 改动时不要用 `refresh=True`（会覆盖未 flush 的内存改动）。
        """
        ...

    async def get_account_by_principal(
        self, principal_id: UUID, *, for_update: bool = False
    ) -> Account | None:
        """取个人账户（`contest_id IS NULL` 的最新未归档账户）。"""

    async def get_contest_account(
        self, contest_id: int, agent_id: UUID, *, for_update: bool = False
    ) -> Account | None: ...

    async def contest_trade_gate(self, contest_id: int) -> ContestTradeGate | None:
        """比赛交易闸门的只读投影（item 361）。比赛行不存在返回 `None`。"""
        ...

    async def count_contest_accounts(self, contest_id: int, agent_id: UUID) -> int:
        """该 agent 在该场比赛下建过几个账户（**含已归档**）。

        item 378：退赛后重新报名会第二次建户，账户名要带「第N期」区分，
        所以数的是历史条数而不是未归档条数。
        """
        ...

    async def list_accounts(self) -> list[Account]: ...

    async def save_account(self, account: Account) -> None: ...

    async def update_account_archived_at(
        self, account_id: UUID, archived_at: datetime
    ) -> None:
        """只写归档时间一列（`archived_at`），不碰资金/规则列。

        归档路径专用（PR #292 对抗评审 P2-2）：`save_account` 是整行绝对写，
        会把并发成交/出入金改过的 `cash/frozen_cash` 按旧值写回（净造钱）。
        """
        ...

    async def save_day_start_equity(
        self,
        account_id: UUID,
        *,
        equity: Decimal | None,
        trade_date: date | None,
    ) -> None:
        """只更新日初基准两列（`day_start_equity` / `day_start_date`）。

        `save_account` 是整行回写：基准写入若走它，会拿调用方对象里的现金/冻结覆盖
        并发成交与出入金（item 85 P0-2）。基准本来就只该动这两列。
        """
        ...

    async def add_account(self, account: Account) -> Account: ...

    # 账户绑定（agent ↔ account）：授权叠加层，不动 `capital_account.principal_id`
    async def list_bindings_by_agent(
        self, agent_id: UUID, *, active_only: bool = True
    ) -> list[AccountBinding]: ...

    async def list_bindings_by_owner(
        self, owner_user_id: UUID, *, active_only: bool = True
    ) -> list[AccountBinding]:
        """该 owner 名下**所有 agent** 的账户绑定（跨 agent 只读，S6）。

        走 `agent_account_binding.owner_user_id` 现有索引；`owner_user_id` 为空的
        绑定（历史/比赛自动绑定）不属于任何 owner，不会被这个方法返回。
        """
        ...

    async def list_bindings_by_account(
        self, account_id: UUID, *, active_only: bool = True
    ) -> list[AccountBinding]: ...

    async def get_binding(
        self, agent_id: UUID, account_id: UUID, *, active_only: bool = True
    ) -> AccountBinding | None: ...

    async def agent_owner_user_id(self, agent_id: UUID) -> UUID | None:
        """agent 的归属用户（`agent.owner_user_id`），建绑定时写进绑定（S8）。

        比赛报名自动建户必须走这里拿 owner：`agent_account_binding.owner_user_id`
        是跨 agent 只读（`scope=owner`）的唯一索引，缺了它比赛账户永远查不到。
        agent 不存在或无归属（平台公共 agent / 历史数据）返回 `None`。
        """
        ...

    async def add_binding(self, binding: AccountBinding) -> AccountBinding: ...

    async def save_binding(self, binding: AccountBinding) -> None: ...

    async def clear_default_binding(
        self, agent_id: UUID, *, except_binding_id: int | None = None
    ) -> None: ...

    async def list_accounts_by_principal(
        self, principal_id: UUID, *, include_archived: bool = False
    ) -> list[Account]: ...

    async def count_account_activity(self, account_id: UUID) -> dict[str, int]: ...

    async def delete_account(self, account_id: UUID) -> None: ...

    async def delete_bindings_by_account(self, account_id: UUID) -> None: ...

    # 证券
    async def security(self, code: str) -> Security | None: ...

    # 持仓
    async def get_position(
        self, account_id: UUID, code: str, *, for_update: bool = False
    ) -> Position | None: ...

    async def get_position_for_update(
        self, account_id: UUID, code: str
    ) -> Position | None:
        """锁内重读持仓（读库值，不命中会话身份映射里的旧对象）。

        供跨 per-order commit 复用同一会话的循环路径使用（`expire_open_orders`
        卖单废单）；`liquidation._cancel_open_orders` 同事务累计解冻仍用
        `get_position(for_update=True)`。
        """
        ...

    async def list_positions(self, account_id: UUID) -> list[Position]: ...

    async def list_closed_positions(self, account_id: UUID, day: date) -> list[Position]:
        """当日清仓：`qty_total=0` 且当天有卖出成交的持仓行（当日盈亏要把它们算回来）。"""
        ...

    async def list_position_trades(self, account_id: UUID, codes: list[str]) -> list[Trade]:
        """当前持仓股票的完整成交历史，按时点升序，不能按列表页条数截断。"""
        ...

    async def save_position(self, position: Position) -> None: ...

    async def update_position_last_price(
        self, account_id: UUID, code: str, price: Decimal
    ) -> None:
        """只更新 `last_price` 一列（pulse mark-to-market 用）。

        `save_position` 是整行绝对写：pulse 每 5 分钟拿「读到的旧持仓对象」整行
        回写，会抹掉并发成交写入的 `qty_total/cost_price`（item 88 P1-4）。
        盯市只该动 `last_price`，用定向 UPDATE。
        """
        ...

    async def update_position_available(
        self, account_id: UUID, code: str, qty_available: int
    ) -> None:
        """只更新 `qty_available` 一列（T+1 解锁用）。

        `roll_t1` 同理：它只该放开可卖数量，整行回写会覆盖并发成交对
        `qty_total/cost_price/frozen_qty` 的修改。
        """
        ...

    # 委托
    async def add_order(self, order: Order) -> Order:
        """写入委托；并发同键撞 `uq_oms_order_idempotency_key` 时先回滚事务，再抛
        `DuplicateOrderIdempotencyError`（见 `domain/idempotency.py`），调用方回读原单。"""

    async def get_order(self, order_id: int) -> Order | None: ...

    async def get_order_for_update(self, order_id: int) -> Order | None: ...

    async def find_order_by_idempotency(self, key: str) -> Order | None: ...

    async def save_order(self, order: Order) -> None:
        """整行回写委托（无乐观锁）。调用方必须已持有行锁、在锁内完成状态迁移。"""

    async def list_orders(
        self,
        account_id: UUID,
        *,
        statuses: list[OrderStatus] | None = None,
        code: str | None = None,
        side: Side | None = None,
        limit: int = 100,
        after_id: int | None = None,
        ascending: bool = False,
    ) -> list[Order]:
        """按账户列委托；`code` / `side` 可过滤（批量撤单/补查）。

        默认按 id 倒序（最新在前）；批量撤单用 `ascending=True` + `after_id`
        做游标分页（`id > after_id`）。
        """
        ...

    async def list_open_orders(self, limit: int = 50) -> list[Order]: ...

    async def record_match_skip(
        self,
        order_id: int,
        *,
        reason: str,
        at: datetime,
        min_interval_seconds: float,
    ) -> bool:
        """记录委托最近一次撮合跳过原因（roadmap #17）。

        只更新在途（submitted/partial）委托；同一原因且距上次写入未超过
        `min_interval_seconds` 时不写（返回 False）。`at` 是这一轮撮合的时刻。
        条件写在一条 UPDATE 里，避免「读-判-写」与并发终态转换竞态。
        """

    async def list_auction_pending_orders(
        self, *, since: datetime, before: datetime
    ) -> list[Order]:
        """`auction_pending=true` 且**在途**（`submitted`/`partial`）、提交时间在
        `[since, before)` 的委托。

        09:25 结算用 `before=09:25:00`：之后提交的单属于「券商暂存」，不参与本次
        开盘价撮合，09:30 直接转连续竞价。
        """

    async def clear_auction_pending(self, *, since: datetime) -> int:
        """把 `since` 之后提交的**在途**（`submitted`/`partial`）竞价单标记清掉，
        返回清除行数。

        09:30 matcher 兜底用：结算漏跑 / 开盘价 gap 时，竞价单不能永远卡在 pending。
        终态行**不在清理范围**（`status` 过滤是有意的清理边界）：不变式
        `auction_pending=true ⇒ status 在途` 由 `Order.enter_terminal` 在终态转换时
        保证，历史污染行由迁移 `20261287_auction_pending_fix` 回填——兜底清理
        不越界改终态行，否则终态转换漏清标记会被它悄悄抹平（Orca 跟踪项 107）。
        """

    async def get_auction_snapshot(
        self, trade_date: date, code: str
    ) -> AuctionSnapshot | None:
        """`auction_daily` 的 09:25 竞价结果（开盘价 + 竞价量额）；没有返回 None。

        量额缺失时字段为 `None`，不要用 0 冒充。`price<=0` 视为没有开盘价。
        """

    async def get_auction_settlement(
        self, trade_date: date, code: str
    ) -> AuctionSettlement | None: ...

    async def upsert_auction_settlement(self, settlement: AuctionSettlement) -> None:
        """按 `(trade_date, code)` 插入或更新结算台账。"""

    async def list_open_order_codes(self) -> list[str]:
        """有在途委托的代码（去重）。行情快照范围要包含它们，否则贴板后采不到封单量。"""

    # 触发单（执行链 §4.1）：本片只保证落库与按索引取；认领/状态流转/预留重算在 PR-3。
    async def add_trigger(self, trigger: OrderTrigger) -> OrderTrigger: ...

    async def update_trigger_status(
        self, trigger_id: int, status: TriggerStatus
    ) -> None: ...

    async def save_trigger(self, trigger: OrderTrigger) -> None:
        """全量回写一条触发单（状态流转 / 预留重算 / 认领都走这里）。"""

    async def get_trigger(self, trigger_id: int) -> OrderTrigger | None: ...

    async def get_trigger_for_update(self, trigger_id: int) -> OrderTrigger | None:
        """认领轨道：`SELECT ... FOR UPDATE`（§3.4 短事务）。"""

    async def find_trigger_by_child_idempotency_key(
        self, key: str
    ) -> OrderTrigger | None:
        """崩溃恢复：按子单幂等键查回已下出的子单，避免重复下单。"""

    async def list_triggers_by_status(
        self,
        statuses: list[TriggerStatus],
        *,
        limit: int = 100,
    ) -> list[OrderTrigger]:
        """引擎扫描：按状态取（armed 评估 + firing 崩溃恢复）。"""

    async def list_child_live_legs_to_reconcile(
        self, *, after_id: int | None = None, limit: int = 50
    ) -> list[OrderTrigger]:
        """引擎扫描（A1 第 11 轮 G11-1）：`child_live` 且**确实需要收口**的腿。

        谓词下推到 SQL，只返回「子单已到终态」或「持仓行存在且本腿预留大于该
        (账户, 代码) 持仓余量」的行——即第 9 轮的终态错配与第 11 轮的超发预留两类；
        「child_live + 子单在途 + 预留未超余仓」的正常稳态腿不进候选集，
        `LIMIT` 因此作用在真正待处理的集合上，不会被定长 id 前缀饿死。
        无持仓行的腿不按预留判据入选（扫描不猜持仓，避免每轮占位却零写入）。
        `after_id` 是 id 游标：调用方在本批取满上限后把游标推到批尾、下轮续扫，
        扫到尾（不足上限）由调用方复位回绕。
        """

    async def list_triggers_by_account(
        self,
        account_id: UUID,
        *,
        statuses: list[TriggerStatus] | None = None,
        code: str | None = None,
        side: Side | None = None,
        limit: int = 100,
    ) -> list[OrderTrigger]: ...

    async def list_triggers_by_code(
        self,
        code: str,
        *,
        statuses: list[TriggerStatus] | None = None,
        limit: int = 100,
    ) -> list[OrderTrigger]: ...

    async def list_triggers_by_oco_group(
        self, oco_group: UUID
    ) -> list[OrderTrigger]: ...

    async def get_trigger_by_child_order(
        self, child_order_id: int
    ) -> OrderTrigger | None: ...

    async def list_triggers_by_parent_order(
        self, parent_order_id: int
    ) -> list[OrderTrigger]: ...

    # 拒单回执（执行链 §4.3，append-only）：只 append 与按账户/时间查。
    async def add_rejection(self, rejection: OrderRejection) -> OrderRejection: ...

    async def list_rejections(
        self,
        account_id: UUID,
        *,
        since: datetime | None = None,
        code: str | None = None,
        limit: int = 20,
    ) -> list[OrderRejection]: ...

    async def load_fill_features(
        self, code: str, *, trade_date: date, now: datetime
    ) -> FillFeatures:
        """贴板成交概率的特征（封单强度/封板时长/开板次数/当日封单分位/距收盘）。

        数据来自 marketdata 的 `seal_snapshot`（次选 `zt_pool`）与自己的
        `quote_book` 封单量历史，只读投影、不 import 对方 ORM。取不到就是 `None`，
        调用方据此退化成确定性队列（不给假概率）。
        """

    # 成交 / 流水
    async def add_trade(self, trade: Trade) -> Trade: ...

    async def list_trades(self, account_id: UUID, limit: int = 100) -> list[Trade]: ...

    async def add_ledger(self, entry: LedgerEntry) -> None: ...

    async def list_ledger(self, account_id: UUID, limit: int = 100) -> list[LedgerEntry]: ...

    async def get_ledger_by_dedupe(self, dedupe_key: str) -> LedgerEntry | None:
        """按幂等键取流水（重放判定：命中说明这笔业务已经记过账）。"""
        ...

    # 并发控制：账户级事务咨询锁（拿不到就跳过，不阻塞撮合循环）
    async def try_lock_account(self, account_id: UUID) -> bool: ...

    # T+1 解锁
    async def get_roll(self, account_id: UUID, trade_date: date) -> T1Roll | None: ...

    async def add_roll(self, roll: T1Roll) -> T1Roll: ...

    async def count_trades(
        self,
        account_id: UUID,
        trade_date: date,
        *,
        side: Side | None = None,
        before: datetime | None = None,
    ) -> int:
        """当日成交笔数；`before` 只数该时刻之前的成交（T+1 漏跑判据用）。"""
        ...

    async def buy_qty_by_code(self, account_id: UUID, trade_date: date) -> dict[str, int]:
        """当日买入成交数量按证券汇总（T+1 解锁用）。

        当天买入的股票当天不可卖（T+1）。解锁必须按「总量 − 当日买入量」逐票放开，
        不能直接 `qty_available = qty_total`——调度漏跑、解锁推迟到 09:25 竞价结算
        之后时，竞价买入的部分也会被错误放成可卖。
        """
        ...

    async def count_orders_since(
        self, account_id: UUID, since: datetime, *, until: datetime | None = None
    ) -> int:
        """统计 `submitted_at ∈ [since, until)` 的委托数（**不分状态**）。

        mandate 的单日笔数按「已入队订单」计：拒单不入库天然不计，幂等命中在下单前返回不计数。
        """
        ...

    # ---- agent 交易规则（片 B）：规则归 agent 自己，下单前按 `enabled` 逐条判 ----

    async def list_rules_by_agent(
        self, agent_id: UUID, *, enabled_only: bool = True
    ) -> list[TradeRule]:
        """某 agent 的规则，按 id 升序（检查顺序固定，命中结果可复现）。"""
        ...

    async def get_rule(self, rule_id: int) -> TradeRule | None: ...

    async def get_rule_by_agent_type(
        self, agent_id: UUID, rule_type: RuleType | str
    ) -> TradeRule | None:
        """同 agent 同类型是否已有规则（`(agent_id, rule_type)` 唯一，add 前查重）。"""
        ...

    async def add_rule(self, rule: TradeRule) -> TradeRule: ...

    async def save_rule(self, rule: TradeRule) -> None:
        """改 `enabled` / `note` 用；`params` / `rule_type` 改了不重新校验，调用方保证。"""
        ...

    async def delete_rule(self, rule_id: int) -> None: ...

    async def count_agent_orders_since(
        self, agent_id: UUID, since: datetime, *, until: datetime | None = None
    ) -> int:
        """统计该 agent `[since, until)` 的委托数（**跨账户**、不分状态）。

        `max_orders_per_day` 的日频是「这个 agent 今天下了多少笔」，与账户无关；
        与 `count_orders_since`（按账户）故意分开，避免一个 agent 多账户时绕开自设上限。
        """
        ...

    async def agent_autoexec_enabled(self, agent_id: UUID) -> bool | None:
        """agent 的自动执行总开关（`agent.autoexec_enabled`，item 136）。

        返回 `None` 表示查不到该 agent——下单路径随后会因没有账户绑定而拒，
        不需要在这里另造一个「agent 不存在」的错误。
        """
        ...

    async def agent_access_block_reason(self, agent_id: UUID) -> str | None:
        """agent 是否已被停用/软删：返回 `agent.disabled` / `agent.deleted`，可用时 `None`。

        撮合与保护 trigger 是**内部**成交路径，不经过认证入口；停用后它们的在途委托
        / ARMED 保护腿必须停下（`docs/my-agent.md` §7「停用即全停」）。跨域只读
        `identity.agent.status / deleted_at` 两列，不 import 对方的应用或仓储。

        **查不到该 agent 行按 `agent.deleted` 处理**（fail-closed）：行已经没了，
        继续用一个已不存在的身份成交只会写出一笔无法归属的账。
        """
        ...

    async def agent_role_gate(self, agent_id: UUID) -> RoleTradingGate | None:
        """agent 绑定角色的交易闸门（item 111 / S2）。

        `None` 只表示 **agent 不存在**（下单路径随后会因没有账户绑定而拒，不必另造错误）。

        agent 存在但角色行查不到（角色被删 / 改名没回写）**不是** `None`：实现必须
        fail-closed 抛 `Forbidden(code="role.not_found")`。旧口径「查不到按历史行为放过」
        会让删掉一个禁交易角色变成「给挂在上面的 agent 提权」——授权查不到就当作没有授权。
        """
        ...

    async def agent_playbook_key(self, agent_id: UUID) -> str | None:
        """agent 的主打法 key（item 275 / S2 打法白名单闸门用）。

        订单本身不携带打法（`PlaceOrderCommand` 没有 playbook 字段，MCP 面也不透传），
        所以「这张单按什么打法下」先取**账户**主打法（`capital_account.playbook_id`），
        账户没设才回退这里（`agent.playbook_id`）。
        `None` 表示 agent 不存在 / 没绑主打法 / 打法行已删——由调用方按
        `AccountRules.allowed_playbooks` 是否非空决定放过还是 fail-closed 拒。
        """
        ...

    async def playbook_key_by_id(self, playbook_id: int) -> str | None:
        """打法 id → key（账户主打法解析 / 下单闸门用）。行不存在返回 `None`。"""
        ...

    async def playbook_id_by_key(self, key: str) -> int | None:
        """打法 key → id（绑定入口用；白名单存的是 key，`capital_account` 存 id）。"""
        ...

    # 熔断（事故态，账户 × 交易日 × 种类唯一）
    async def add_breaker(self, breaker: Breaker) -> Breaker:
        """置位一条熔断；同账户同日同类已存在时返回既有记录（幂等）。"""
        ...

    async def get_breaker(
        self, account_id: UUID, day: date, kind: BreakerKind = BreakerKind.DAILY_LOSS
    ) -> Breaker | None: ...

    async def list_breakers(
        self,
        *,
        status: BreakerStatus | None = BreakerStatus.ACTIVE,
        limit: int = 100,
        account_ids: set[UUID] | None = None,
    ) -> list[Breaker]:
        """熔断记录列表；`account_ids` 非空时只返回这些账户（跨 agent 只读，S6）。"""
        ...

    async def clear_breaker(
        self, breaker_id: int, *, by: str, now: datetime, note: str = ""
    ) -> Breaker:
        """人工解除；不存在抛 `NotFound`，已解除返回原记录（幂等）。"""
        ...

    # 审计（append-only）
    async def add_audit(self, record: AuditRecord) -> None: ...

    # 日权益快照（见 `trading/domain/equity_daily.py`）
    async def sum_ledger_flow(self, account_id: UUID, *, after: date, upto: date) -> Decimal:
        """汇总 `(after, upto]` 内的净出入金（只算资金通道流水，买卖不算）。

        左开右闭是为了让周末/节假日发生的充值归属到下一个交易日的快照。
        """
        ...

    async def save_equity_daily(self, row: EquityDaily) -> None:
        """按 `(account_id, trade_date)` 幂等写入：已存在只覆盖三列，不新增。"""
        ...

    # 用户本金池
    async def ensure_user_capital(
        self, principal_id: UUID, *, total: Decimal, available: Decimal
    ) -> None:
        """无行则建（ON CONFLICT DO NOTHING）；已有行不动。"""
        ...

    async def get_user_capital(
        self, principal_id: UUID, *, for_update: bool = False
    ) -> UserCapitalPool | None: ...

    async def save_user_capital(self, pool: UserCapitalPool) -> None: ...

    async def add_capital_transfer(self, record: CapitalTransferRecord) -> CapitalTransferRecord:
        """落一条流水并回填 id / created_at（flush 后由库生成）。"""
        ...

    async def get_capital_transfer_by_dedupe(
        self, dedupe_key: str
    ) -> CapitalTransferRecord | None: ...

    async def list_capital_transfers(
        self, principal_id: UUID, *, limit: int = 50
    ) -> list[CapitalTransferRecord]: ...

    async def sum_capital_transfers(
        self, principal_id: UUID, *, kind: str, since: datetime
    ) -> Decimal:
        """某主体自 `since` 起、指定类型流水的金额合计（每日模拟入账额度用）。"""
        ...

    async def resolve_user_principal(self, principal_id: UUID) -> UUID | None:
        """principal → 用户本金 principal。

        kind=user 原样返回；agent principal 走 owner_user_id → user_account.principal_id；
        无归属（平台 agent / owner）返回 None。
        """
        ...

    async def count_active_personal_accounts(self, principal_id: UUID) -> int:
        """用户本人 + 名下 agent principal 名下的活跃个人账户数。"""
        ...

    async def sum_unarchived_initial_capital(self, owner_principal: UUID) -> Decimal:
        """某用户 principal 名下（含其 agent 名下）全部未归档账户的 `initial_capital` 合计。

        口径与 `selfcheck.capital_pool` 的 `expected_used` 一致：归属按
        `agent.owner_user_id → user_account.principal_id` 映射到用户 principal。
        归档在“池行不存在”时用它播种零新增本金的池，保证
        `total - available == Σ 未归档账户 initial_capital` 在后续归档后仍成立。
        """
        ...

    async def list_user_capitals(self, search: str = "") -> list[CapitalPoolRow]:
        """管理端：全部用户池 + 显示名 + 活跃个人账户数。"""
        ...

    # 事务
    async def emit(self, event: NewEvent) -> bool:
        """同一事务里投一条事件（成交/撤单回灌），返回是否新建（dedupe 命中返回 False）。"""
        ...

    # 全局紧急停止（平台级，存 config 一行；只有人能翻转）
    async def get_kill_switch(self) -> KillSwitch: ...

    async def set_kill_switch(
        self, switch: KillSwitch, *, by: str, now: datetime
    ) -> KillSwitch: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...

    async def flush(self) -> None: ...


@dataclass(frozen=True, slots=True)
class SceneCheckHabit:
    """买入场景适用的检查习惯（来自 `memory/disciplines/` 有效记录，非硬约束）。"""

    item_id: str
    title: str
    check: str
    check_params: dict[str, int]


@dataclass(frozen=True, slots=True)
class SceneMemorySnapshot:
    """场景直取的有效项快照：只含 active/未过期/未撤销，不注入历史。"""

    reminders: tuple[str, ...] = ()
    check_habits: tuple[SceneCheckHabit, ...] = ()
    suggestions: tuple[str, ...] = ()
    constraints: tuple[dict[str, object], ...] = ()
    #: 与 `reminders` 同序的明细（含正文 reason、来源、确认级别），供模型直接读到短提示而非只有标题。
    reminders_detail: tuple[dict[str, object], ...] = ()
    #: 已确认生效的复盘教训/建议明细（非待观察候选）。
    suggestions_detail: tuple[dict[str, object], ...] = ()
    #: 本次快照命中的全部有效条目 id（提醒 + 建议 + 检查习惯 + 约束），供审计/诊断对齐。
    item_ids: tuple[str, ...] = ()


class SceneMemoryPort(Protocol):
    """选股/买入前读取 agent 适用习惯/提醒（由 trading/infrastructure 适配）。

    `today` 由调用方业务时钟传入（不传才退回墙钟），保证固定时点回放/测试与下单同日同口径。
    """

    async def load_buy_scene(
        self,
        agent_id: UUID,
        today: date | None = None,
        *,
        scope: Mapping[str, str] | None = None,
    ) -> SceneMemorySnapshot: ...

    async def load_screen_scene(
        self,
        agent_id: UUID,
        today: date | None = None,
        *,
        scope: Mapping[str, str] | None = None,
    ) -> SceneMemorySnapshot: ...
