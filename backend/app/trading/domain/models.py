"""交易领域模型：账户 / 委托 / 成交 / 持仓 / 流水。

纯数据 + 不变量，**不依赖任何框架**（`backend/CLAUDE.md` §1）。金额一律 `Decimal`，
对外序列化由 `shared.kernel.result.jsonable` 转成字符串，避免前端二进制浮点误差。

口径（docs/data-model.md §5、docs/account-ledger.md）：
- `available_cash = cash - frozen_cash`（挂单买入先冻结，成交按实际价扣）
- `sellable_qty = qty_available - frozen_qty`（T+1 决定 `qty_available`，挂单卖出冻结 `frozen_qty`）
- 订单状态只有 `submitted → partial → filled / cancelled / expired`，拒单在前置检查，不入队
- 终态行不得留在竞价池：`auction_pending=true ⇒ status 在途`（`Order.enter_terminal`）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import TYPE_CHECKING
from uuid import UUID

from app.shared.kernel.errors import Conflict, Forbidden, InvalidArgument
from app.shared.kernel.time import to_beijing_iso
from app.shared.kernel.trading_rules import Fee, Side

if TYPE_CHECKING:  # 循环 import：account_rules → mandate → models，只能声明期引用
    from app.trading.domain.account_rules import AccountRules

ZERO = Decimal("0.00")


def money(value: Decimal | int | str) -> Decimal:
    """金额/价格统一四舍五入到分（ROUND_HALF_UP）。"""
    return Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class OrderStatus(StrEnum):
    SUBMITTED = "submitted"
    PARTIAL = "partial"
    FILLED = "filled"
    CANCELLED = "cancelled"
    # 收盘废单：A 股委托当日有效，收盘后未成交部分由日终作业自动失效（不是用户撤单）
    EXPIRED = "expired"

    @property
    def is_open(self) -> bool:
        return self in (OrderStatus.SUBMITTED, OrderStatus.PARTIAL)

    @property
    def is_terminal(self) -> bool:
        return self in (OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.EXPIRED)


class LedgerType(StrEnum):
    BUY = "buy"
    SELL = "sell"
    FEE = "fee"
    # 比赛域资金通道：报名费 / 奖金 / 报名费退款（其他进出用 fee）
    CONTEST_ENTRY = "contest_entry"
    CONTEST_PRIZE = "contest_prize"
    CONTEST_REFUND = "contest_refund"
    # 用户本金池 ↔ 账户的资金通道（分配 / 转出 / 归档回流）
    CAPITAL_IN = "capital_in"
    CAPITAL_OUT = "capital_out"
    # 按最新价折算清仓（退赛/取消报名收口，item 373）：现金 ↔ 持仓的内部转换，
    # 不是真实成交（无对手方、不计佣金印花），所以不叫 sell，也不算出入金。
    LIQUIDATE = "liquidate"
    # 运维清零已归档账户余额（item 385 起由脚本写流水）：余额消失不是交易亏损，
    # 必须算「资金流出」，否则日终净出入金为 0，日历会把清零当成 -100% 的当日亏损。
    WRITEOFF = "writeoff"


# --------------------------------------------------------------------------- 账户


def _default_account_rules() -> AccountRules:
    """缺省账户规则。函数内 import：`account_rules → mandate → models` 是循环链，
    模块顶层直接 import 会在 models 尚未定义 `ZERO`/`Position` 时炸掉。"""
    from app.trading.domain.account_rules import AccountRules

    return AccountRules.default()


@dataclass(slots=True)
class Account:
    """资金账户（一个 principal 下可以有多个，各自独立核算）。"""

    id: UUID | None
    principal_id: UUID
    currency: str = "CNY"
    initial_capital: Decimal = Decimal("1000000.00")
    cash: Decimal = Decimal("1000000.00")
    frozen_cash: Decimal = ZERO
    withdrawable_cash: Decimal = Decimal("1000000.00")
    source: str = "personal"
    # 当日基准权益：09:20 调度记录 / 首次买入惰性补齐，mandate 单日亏损用它算
    day_start_equity: Decimal | None = None
    day_start_date: date | None = None
    # 账户显示名：列表/详情页要认得出（迁移里给历史账户补「账户 #id」）
    name: str = ""
    # 归档时间：有交易记录的账户不能删，只能归档；归档后不再参与下单解析与汇总
    archived_at: datetime | None = None
    # 比赛账户归属：contest_id 非空即比赛账户（与个人账户硬隔离，不复用）
    contest_id: int | None = None
    owner_agent_id: UUID | None = None
    # 账户级主打法（D2）：非空 = 该账户自己的主打法；None = 回退 agent 主打法。
    # 只存 id 不建 FK（与 `agent.playbook_id` 同口径），key 由应用层按 id 解析。
    playbook_id: int | None = None
    # 账户级交易规则（item 275）：缺省按 fail-closed 兜底，历史账户也能直接读
    rules: AccountRules = field(default_factory=_default_account_rules)

    @property
    def available_cash(self) -> Decimal:
        return money(self.cash - self.frozen_cash)

    @property
    def archived(self) -> bool:
        return self.archived_at is not None

    @property
    def is_contest(self) -> bool:
        return self.contest_id is not None

    def sync_withdrawable(self) -> None:
        """比赛账户可提现恒为 0（资金只在赛内流转）；个人账户随可用现金走。"""
        self.withdrawable_cash = ZERO if self.is_contest else money(self.cash - self.frozen_cash)

    def set_playbook(self, playbook_id: int | None, *, key: str | None = None) -> None:
        """绑定/清除账户主打法（`None` = 回退 agent 主打法）。

        校验放在领域：主打法必须落在该账户自己的 `allowed_playbooks` 白名单内
        （空数组 = 不限，与 `check_account_rules` 同口径）。`key` 由用例按 id 解析后
        传入——领域不查库；解析不到 key 视为打法不存在，不能把悬空 id 写进账户。
        """
        if playbook_id is None:
            self.playbook_id = None
            return
        if playbook_id <= 0:
            raise InvalidArgument("playbook_id 必须是正整数", code="playbook.invalid")
        if self.archived:
            raise Conflict("账户已归档，不能绑定打法", code="account.archived")
        if key is None:
            raise InvalidArgument(f"打法 {playbook_id} 不存在", code="playbook.not_found")
        allowed = self.rules.allowed_playbooks
        if allowed and key not in allowed:
            raise Forbidden(
                f"打法 {key} 不在该账户的允许打法内（允许：{' / '.join(allowed)}）",
                code="risk.mandate.playbook",
                detail={"playbook": key, "allowed": list(allowed)},
            )
        self.playbook_id = playbook_id

    def to_payload(self) -> dict:
        return {
            "id": self.id,
            "account_id": self.id,
            "principal_id": self.principal_id,
            "name": self.name,
            "currency": self.currency,
            "initial_capital": self.initial_capital,
            "cash": self.cash,
            "frozen_cash": self.frozen_cash,
            "available_cash": self.available_cash,
            "withdrawable_cash": self.withdrawable_cash,
            "source": self.source,
            "day_start_equity": self.day_start_equity,
            "day_start_date": self.day_start_date,
            "archived_at": self.archived_at,
            "contest_id": self.contest_id,
            "owner_agent_id": self.owner_agent_id,
            "playbook_id": self.playbook_id,
            "rules": self.rules.to_payload(),
        }


# --------------------------------------------------------------------------- 持仓


@dataclass(frozen=True, slots=True)
class AccountBinding:
    """agent ↔ 证券账户的授权关系（`docs/data-model.md` §5）。

    账户归属人仍是 `capital_account.principal_id`；绑定回答的是「谁在用这个账户」。
    一个 agent 可以绑多个账户（下单时指定），但**一个账户同时只能绑一个 agent**
    （`uq_agent_account_binding_account_active` 部分唯一索引兜底）。
    `revoked_at` 为软撤销：保留授权历史，重绑同一对时清空即可。
    """

    agent_id: UUID
    account_id: UUID
    id: int | None = None
    owner_user_id: UUID | None = None
    is_default: bool = False
    source: str = "user"
    created_by: str = ""
    created_at: datetime | None = None
    updated_at: datetime | None = None
    revoked_at: datetime | None = None

    @property
    def active(self) -> bool:
        return self.revoked_at is None

    def to_payload(self) -> dict[str, object]:
        return {
            "binding_id": self.id,
            "agent_id": self.agent_id,
            "account_id": self.account_id,
            "owner_user_id": self.owner_user_id,
            "is_default": self.is_default,
            "source": self.source,
            "created_at": to_beijing_iso(self.created_at) if self.created_at else None,
            "revoked_at": to_beijing_iso(self.revoked_at) if self.revoked_at else None,
        }


@dataclass(slots=True)
class Position:
    account_id: UUID
    code: str
    qty_total: int = 0  # 总持仓
    qty_available: int = 0  # 可卖（T+1 之前买入的不计入）
    frozen_qty: int = 0  # 挂单卖出冻结
    cost_price: Decimal = ZERO  # 含费摊薄成本
    last_price: Decimal = ZERO  # 最近成交/快照价（估值用）

    @property
    def sellable_qty(self) -> int:
        return max(0, self.qty_available - self.frozen_qty)

    @property
    def market_value(self) -> Decimal:
        return money(self.last_price * self.qty_total)

    @property
    def pnl(self) -> Decimal:
        return money((self.last_price - self.cost_price) * self.qty_total)

    def to_payload(self) -> dict:
        return {
            "code": self.code,
            "qty_total": self.qty_total,
            "qty_available": self.qty_available,
            "frozen_qty": self.frozen_qty,
            "sellable_qty": self.sellable_qty,
            "cost_price": self.cost_price,
            "last_price": self.last_price,
            "market_value": self.market_value,
            "pnl": self.pnl,
        }


# --------------------------------------------------------------------------- 委托


@dataclass(slots=True)
class Order:
    account_id: UUID
    code: str
    side: Side
    price: Decimal  # 限价（拦截线）
    qty: int
    id: int | None = None
    filled_qty: int = 0
    filled_amount: Decimal = ZERO  # 累计成交额（算均价 / 累计费用）
    est_fee: Decimal = ZERO  # 下单时按限价预估的费用（解冻用）
    status: OrderStatus = OrderStatus.SUBMITTED
    reason: str = ""
    idempotency_key: str | None = None
    submitted_at: datetime | None = None
    filled_at: datetime | None = None
    cancelled_at: datetime | None = None
    expired_at: datetime | None = None  # 收盘废单时间（日终作业写入）
    agent_id: UUID | None = None  # 哪个 agent 下的单（归因；脚本路径为 None）
    # 贴板排队状态（item 209）：涨停/跌停贴板时按队列推进，而不是一律不成交。
    # `queue_ahead is None` = 不在队列；四个字段同事务随成交/推进落库。
    queue_ahead: int | None = None  # 本单前面还有多少股（含让位后的剩余）
    queued_at: datetime | None = None  # 首次入队时刻
    queue_ref_volume: int | None = None  # 上一轮的累计成交量基准（差分出区间成交）
    queue_ref_seal: int | None = None  # 上一轮的封单量基准（差分出撤单让位）
    # 最近一次撮合尝试被跳过的原因码（roadmap #17）：`book.stale` / `quote.missing`
    # 等与 `docs/trading-engine.md` §八 gap 全表同口径；`None` = 没在跳过。
    # 数据可用的轮次刷新旧原因（本轮仍成立的持久化 gap 保留）；终态由 `enter_terminal` 清空。
    last_match_skip: str | None = None
    last_match_at: datetime | None = None  # 该状态最近一次写入/清除的撮合轮时刻
    # 执行链增量（docs/design/execution-chain.md §4.2）：只做归因/排序，不参与账务。
    origin: str = "agent"  # agent|risk_trigger|conditional|replace|admin|liquidation
    parent_trigger_id: int | None = None  # 子单指回 oms_order_trigger.id
    replaces_order_id: int | None = None  # 改单：旧订单 id
    replaced_by_order_id: int | None = None  # 改单：旧单被哪张新单替换（旧单指向新单）
    priority: int = 100  # 撮合排序：保护子单 10、条件子单 50、普通单 100
    # 开盘集合竞价挂单（09:15–09:30 下的 full 单）：09:25 由 `SettleOpenAuction`
    # 按真实开盘价一次性撮合；09:30 后必须清标记，连续竞价不再看它。
    auction_pending: bool = False
    # 策略试验预算归属（item 635）：由试验预算约束下单时写入，随单不可变；
    # 账户主打法/普通单为 None。执行端只做约束校验与成交归属，不改变账务。
    trial_budget_id: int | None = None
    playbook_key: str | None = None
    playbook_version: int | None = None
    # 策略模拟盘归属（item 641 S3）：由策略执行守卫下单时写入，随单不可变；
    # SELL 与 OCO 保护子单继承同版本，成交后按版本归属 `strategy_fill`。
    strategy_rule_id: int | None = None
    strategy_version_id: int | None = None
    strategy_signal_id: int | None = None

    @property
    def remaining_qty(self) -> int:
        return max(0, self.qty - self.filled_qty)

    @property
    def avg_fill_price(self) -> Decimal | None:
        if self.filled_qty <= 0:
            return None
        return money(self.filled_amount / Decimal(self.filled_qty))

    @property
    def frozen_total(self) -> Decimal:
        """该委托占用的全部冻结（买单 = 限价×数量 + 预估费；卖单不冻资金）。"""
        if self.side is not Side.BUY:
            return ZERO
        return money(self.price * self.qty + self.est_fee)

    def frozen_target(self, filled_qty: int | None = None) -> Decimal:
        """累计成交 `filled_qty` 后仍应冻结的买单金额（望远镜法解冻）。

        `target(0) = 限价×数量 + 预估费 = frozen_total`，`target(qty) = 0`；
        每次成交解冻 `target(after) - target(before)`，最后正好清零，
        不会因为逐档四舍五入留下 ±0.01 的尾巴。
        """
        if self.side is not Side.BUY or self.qty <= 0:
            return ZERO
        filled = self.filled_qty if filled_qty is None else filled_qty
        return buy_frozen_remaining(
            price=self.price, qty=self.qty, est_fee=self.est_fee, filled_qty=filled
        )

    def frozen_remaining(self) -> Decimal:
        return money(self.frozen_target(self.filled_qty))

    def enter_terminal(self, status: OrderStatus, *, at: datetime) -> None:
        """把委托从**在途**推进到终态：置状态 + 盖对应终态时间戳 + 退出竞价池。

        不变式（Orca 跟踪项 107）：**`auction_pending=true ⇒ status 在途`**
        （submitted / partial）。竞价池（部分索引 `ix_oms_order_auction_pending`、
        09:25 结算入口）只收在途委托；终态行留着标记，agent 就会收到
        「已撤但还在竞价池」这种自相矛盾的回执，索引也持续吃终态行、选择性只降不升。
        撮合与结算一律按 `status` 过滤，漏清不改账务，所以这条只能靠
        「终态转换只有一个入口」来守——别在调用处散写 `order.status = OrderStatus.X`
        （守卫见 `tests/test_trading_auction_pending_terminal.py`）。

        来源契约：只接受**在途**来源。终态→终态抛 `order.status_not_open`——
        重复调用不得把终态时间戳覆盖成更晚的值，换终态不得产出「status=filled
        且 cancelled_at 有值」这类矛盾行。调用方仍须在账户锁 + 行锁内先复检在途，
        这里只是契约兜底，不承担并发控制（PR #309 评审 P3-1）。

        目标契约：非终态直接抛错——`partial` 之后还要继续吃单，它的
        `auction_pending` 是业务状态（09:25 结算按它选单），静默清掉等于把竞价单
        踢出池子。未来新增终态必须先在这里补时间戳口径，否则抛
        `order.terminal_status_unhandled`，不允许静默落成 `expired_at`（评审 P3-2）。
        """
        if not status.is_terminal:
            raise InvalidArgument(
                f"终态转换只接受 filled / cancelled / expired，收到 {status}",
                code="order.status_not_terminal",
            )
        if not self.status.is_open:
            raise Conflict(
                f"只有在途委托（submitted / partial）能进终态，当前 {self.status}",
                code="order.status_not_open",
            )
        if status is OrderStatus.FILLED:
            self.filled_at = at
        elif status is OrderStatus.CANCELLED:
            self.cancelled_at = at
        elif status is OrderStatus.EXPIRED:
            self.expired_at = at
        else:  # 三个已知终态都没命中：在写任何字段之前显式报错，不许静默盖 expired_at
            raise InvalidArgument(
                f"终态 {status} 没有定义时间戳口径，enter_terminal 缺对应分支",
                code="order.terminal_status_unhandled",
            )
        self.status = status
        self.auction_pending = False
        # 终态不再等待撮合，跳过原因没有意义（roadmap #17）。
        self.last_match_skip = None
        self.last_match_at = None

    def to_payload(self) -> dict:
        return {
            "id": self.id,
            "account_id": self.account_id,
            "agent_id": self.agent_id,
            "code": self.code,
            "side": str(self.side),
            "price": self.price,
            "qty": self.qty,
            "filled_qty": self.filled_qty,
            "remaining_qty": self.remaining_qty,
            "avg_fill_price": self.avg_fill_price,
            "status": str(self.status),
            "reason": self.reason,
            "submitted_at": self.submitted_at,
            "filled_at": self.filled_at,
            "cancelled_at": self.cancelled_at,
            "expired_at": self.expired_at,
            "queue_ahead": self.queue_ahead,
            "queued_at": self.queued_at,
            "last_match_skip": self.last_match_skip,
            "last_match_at": self.last_match_at,
            # 执行链 §4.2：归因与排序字段（只读展示，不参与账务）
            "origin": self.origin,
            "parent_trigger_id": self.parent_trigger_id,
            "replaces_order_id": self.replaces_order_id,
            "replaced_by_order_id": self.replaced_by_order_id,
            "priority": self.priority,
            "auction_pending": self.auction_pending,
            "trial_budget_id": self.trial_budget_id,
            "playbook_key": self.playbook_key,
            "playbook_version": self.playbook_version,
        }


def buy_frozen_remaining(
    *,
    price: Decimal,
    qty: int,
    est_fee: Decimal,
    filled_qty: int,
) -> Decimal:
    """买单在累计成交 `filled_qty` 后仍应冻结的金额（望远镜法的纯函数形态）。

    `target(0) = 限价×数量 + 预估费`，`target(qty) = 0`；每笔成交解冻
    `target(after) - target(before)`，最后正好清零。改单差额复用它，保证
    新单的冻结与撮合逐笔解冻使用同一口径。
    """
    if qty <= 0:
        return ZERO
    filled = max(0, min(qty, filled_qty))
    if filled >= qty:
        return ZERO
    left = Decimal(qty - filled)
    reserved = price * left + est_fee * left / Decimal(qty)
    return money(reserved)


def buy_replace_frozen_delta(
    *,
    old_price: Decimal,
    old_qty: int,
    old_filled_qty: int,
    old_est_fee: Decimal,
    new_price: Decimal,
    new_qty: int,
    new_est_fee: Decimal,
) -> Decimal:
    """改买单的现金冻结差额 = 新单剩余冻结 − 旧单剩余冻结（纯函数）。

    新单继承旧单累计成交，因此新旧两张单都用同一个 `filled_qty` 计算剩余冻结。
    `delta > 0` 需要额外可用资金，`delta < 0` 解冻差额。
    """
    old_frozen = buy_frozen_remaining(
        price=old_price, qty=old_qty, est_fee=old_est_fee, filled_qty=old_filled_qty
    )
    new_frozen = buy_frozen_remaining(
        price=new_price, qty=new_qty, est_fee=new_est_fee, filled_qty=old_filled_qty
    )
    return money(new_frozen - old_frozen)


def sell_replace_frozen_qty_delta(
    *, old_qty: int, old_filled_qty: int, new_qty: int
) -> int:
    """改卖单的持仓冻结差额 = 新剩余 − 旧剩余（纯函数，单位：股）。

    新单继承旧单累计成交 `filled_qty`；两者剩余相减后成交抵消，等价于
    `new_qty - old_qty`，但保留逐步计算让「已成交不重复冻结」一目了然。
    """
    filled = max(0, min(old_qty, old_filled_qty))
    new_remaining = new_qty - filled
    old_remaining = old_qty - filled
    return new_remaining - old_remaining


def replace_delta(
    side: Side,
    *,
    old_price: Decimal,
    old_qty: int,
    old_filled_qty: int,
    old_est_fee: Decimal,
    new_price: Decimal,
    new_qty: int,
    new_est_fee: Decimal,
) -> Decimal | int:
    """改单冻结差额统一入口（买单返回资金差额，卖单返回持仓数量差额）。"""
    if side is Side.BUY:
        return buy_replace_frozen_delta(
            old_price=old_price,
            old_qty=old_qty,
            old_filled_qty=old_filled_qty,
            old_est_fee=old_est_fee,
            new_price=new_price,
            new_qty=new_qty,
            new_est_fee=new_est_fee,
        )
    return sell_replace_frozen_qty_delta(
        old_qty=old_qty, old_filled_qty=old_filled_qty, new_qty=new_qty
    )


# --------------------------------------------------------------------------- 成交 / 流水


@dataclass(slots=True)
class Trade:
    order_id: int
    account_id: UUID
    code: str
    side: Side
    price: Decimal
    qty: int
    amount: Decimal
    fee: Fee
    id: int | None = None
    traded_at: datetime | None = None
    #: `continuous`（连续竞价五档吃单）/ `open_auction`（09:25 开盘价一次性撮合）。
    #: 开盘竞价成交同一订单只允许一笔（唯一索引 `uq_oms_trade_open_auction_order`）。
    match_type: str = "continuous"
    #: 卖出成交相对成本的已实现盈亏（费用已扣；由撮合结算按成本价计算，item 635 试验预算用）。
    realized_pnl: Decimal = ZERO

    def to_payload(self) -> dict:
        return {
            "id": self.id,
            "order_id": self.order_id,
            "code": self.code,
            "side": str(self.side),
            "price": self.price,
            "qty": self.qty,
            "amount": self.amount,
            "fee": self.fee.total,
            "commission": self.fee.commission,
            "stamp_tax": self.fee.stamp_tax,
            "transfer_fee": self.fee.transfer_fee,
            "traded_at": self.traded_at,
            "match_type": self.match_type,
            "realized_pnl": self.realized_pnl,
        }


@dataclass(frozen=True, slots=True)
class AuctionSnapshot:
    """`auction_daily` 的一条竞价结果：开盘价 + 竞价量额。

    量额允许缺失（旧行没有这两列 / 上游没返回），缺就是 `None`——不能当 0
    写进事件，否则 agent 会把「没采到」读成「没人参与竞价」。
    """

    price: Decimal
    volume: int | None = None
    amount: Decimal | None = None


@dataclass(slots=True)
class AuctionSettlement:
    """开盘集合竞价结算台账：`(trade_date, code)` 一条，保幂等与可追溯。

    `status="settled"` 表示该票当日已按开盘价结算且无未收口缺口；
    `status="partial"` 表示本轮存在未收口缺口（账户忙 / 结算失败 / 零成交），
    成交与台账同事务落库、计数跨轮累计，重跑（补跑任务或后台触发）会继续结
    该 code 的剩余委托；`status="gap"` 表示拿不到开盘价（auction_daily 与实时
    行情都缺），本片按 D3=A 跳过不猜——09:30 的 matcher 兜底会把
    `auction_pending` 清掉、让这些单转连续竞价。
    """

    trade_date: date
    code: str
    auction_price: Decimal | None
    status: str  # settled | partial | gap
    source: str = ""  # auction_daily | quote
    filled_orders: int = 0
    filled_qty: int = 0
    gap: str = ""
    id: int | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(slots=True)
class LedgerEntry:
    account_id: UUID
    trade_date: date
    type: LedgerType
    delta_cash: Decimal
    delta_qty: int
    balance_after: Decimal
    ref_id: int | None = None
    note: str = ""
    # 幂等键：非空时同键只允许落一笔（比赛发奖/报名费重放不会二次入账）
    dedupe_key: str | None = None
    id: int | None = None

    def to_payload(self) -> dict:
        return {
            "id": self.id,
            "trade_date": self.trade_date,
            "type": str(self.type),
            "delta_cash": self.delta_cash,
            "delta_qty": self.delta_qty,
            "balance_after": self.balance_after,
            "ref_id": self.ref_id,
            "note": self.note,
            "dedupe_key": self.dedupe_key,
        }


@dataclass(slots=True)
class T1Roll:
    """T+1 解锁记录（幂等表，一天一账户一行）。"""

    account_id: UUID
    trade_date: date
    status: str = "done"  # done / skipped
    skip_reason: str | None = None
    id: int | None = None


# --------------------------------------------------------------------------- 行情视图


@dataclass(frozen=True, slots=True)
class QuoteView:
    """下单/估值用的行情切片（trading 自己的端口模型，不直接依赖 marketdata）。"""

    code: str
    name: str
    price: Decimal
    prev_close: Decimal
    # 上市初期无涨跌幅（北交所首日 / 科创创业与主板注册制新股前 5 个交易日）时为 None
    limit_up: Decimal | None
    limit_down: Decimal | None
    as_of: datetime
    ingested_at: datetime
    trade_date: date
    # 当日累计成交量（股）：贴板排队用「本轮累计量 − 上轮累计量」推算区间成交。
    # 数据源没给就是 None（不当 0——那会让队列原地不动还看不出原因）。
    volume: int | None = None
    #: 这条行情是哪个数据源给的（eastmoney/tencent/sina…）。事故复盘要能回答
    #: 「当时喂给引擎的是谁的哪条数据」——只记 as_of 复不原串号。
    source: str = ""


@dataclass(frozen=True, slots=True)
class BookLevel:
    price: Decimal
    qty: int


@dataclass(frozen=True, slots=True)
class BookView:
    """五档盘口。bids 由高到低、asks 由低到高，撮合直接顺序吃。"""

    code: str
    bids: tuple[BookLevel, ...]
    asks: tuple[BookLevel, ...]
    ts: datetime | None
    ingested_at: datetime
    trade_date: date | None
    source: str = ""

    @property
    def ask1(self) -> Decimal | None:
        return self.asks[0].price if self.asks else None

    @property
    def bid1(self) -> Decimal | None:
        return self.bids[0].price if self.bids else None

    @property
    def mid(self) -> Decimal | None:
        if self.asks and self.bids:
            return (self.asks[0].price + self.bids[0].price) / Decimal(2)
        return self.ask1 or self.bid1


@dataclass(frozen=True, slots=True)
class Security:
    code: str
    name: str
    market: str
    board: str | None
    is_st: bool
    status: str


@dataclass(slots=True)
class MatchSummary:
    """一轮撮合的账（可观测：扫了多少、成了多少、剩下什么 gap）。"""

    scanned: int = 0
    filled_orders: int = 0
    filled_trades: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    gaps: list[str] = field(default_factory=list)
    # 贴板排队的逐单进度（queue_ahead / 本轮推进量 / 区间成交量），便于 agent 与
    # 后台看出「在队里，前面还有 N 股」。不进 skipped（那是 gap 计数）。
    queue_progress: list[dict] = field(default_factory=list)
    # 触发引擎本轮结果（scanned/fired/blocked/errors），进 task_run 与 health
    triggers: dict = field(default_factory=dict)

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1
