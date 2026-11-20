"""trading 领域的端口（Protocol）：行情只读 + 持久化仓储。

依赖方向：`application → domain ← infrastructure`。应用层只认这里的接口，
测试可以注入内存假实现；`trading/infrastructure` 提供 SQLAlchemy / marketdata 适配器。
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Protocol

from app.shared.audit.records import AuditRecord
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.trading_rules import Side
from app.trading.domain.models import (
    Account,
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


class MarketReadPort(Protocol):
    """交易需要的行情切片：最新价 + 五档（matcher 每轮实时读，不落盘）。"""

    async def quote(self, code: str) -> QuoteView: ...

    async def quotes(self, codes: list[str]) -> dict[str, QuoteView]: ...

    async def book(self, code: str) -> BookView: ...


class TradingRepository(Protocol):
    """交易仓储。写操作由应用层在同一个事务里调用，最后显式 `commit()`。"""

    # 账户
    async def get_account(
        self, account_id: int, *, for_update: bool = False
    ) -> Account | None: ...

    async def get_account_by_principal(
        self, principal_id: int, *, for_update: bool = False
    ) -> Account | None: ...

    async def list_accounts(self) -> list[Account]: ...

    async def save_account(self, account: Account) -> None: ...

    async def add_account(self, account: Account) -> Account: ...

    # 证券
    async def security(self, code: str) -> Security | None: ...

    # 持仓
    async def get_position(
        self, account_id: int, code: str, *, for_update: bool = False
    ) -> Position | None: ...

    async def list_positions(self, account_id: int) -> list[Position]: ...

    async def save_position(self, position: Position) -> None: ...

    # 委托
    async def add_order(self, order: Order) -> Order: ...

    async def get_order(self, order_id: int) -> Order | None: ...

    async def get_order_for_update(self, order_id: int) -> Order | None: ...

    async def find_order_by_idempotency(self, key: str) -> Order | None: ...

    async def save_order(self, order: Order) -> None: ...

    async def list_orders(
        self,
        account_id: int,
        *,
        statuses: list[OrderStatus] | None = None,
        limit: int = 100,
    ) -> list[Order]: ...

    async def list_open_orders(self, limit: int = 50) -> list[Order]: ...

    # 成交 / 流水
    async def add_trade(self, trade: Trade) -> Trade: ...

    async def list_trades(self, account_id: int, limit: int = 100) -> list[Trade]: ...

    async def add_ledger(self, entry: LedgerEntry) -> None: ...

    async def list_ledger(self, account_id: int, limit: int = 100) -> list[LedgerEntry]: ...

    # 并发控制：账户级事务咨询锁（拿不到就跳过，不阻塞撮合循环）
    async def try_lock_account(self, account_id: int) -> bool: ...

    # T+1 解锁
    async def get_roll(self, account_id: int, trade_date: date) -> T1Roll | None: ...

    async def add_roll(self, roll: T1Roll) -> T1Roll: ...

    async def count_trades(
        self, account_id: int, trade_date: date, *, side: Side | None = None
    ) -> int: ...

    async def count_orders_since(
        self, account_id: int, since: datetime, *, until: datetime | None = None
    ) -> int:
        """统计 `submitted_at ∈ [since, until)` 的委托数（**不分状态**）。

        mandate 的单日笔数按「已入队订单」计：拒单不入库天然不计，幂等命中在下单前返回不计数。
        """
        ...

    # 审计（append-only）
    async def add_audit(self, record: AuditRecord) -> None: ...

    # 事务
    async def emit(self, event: NewEvent) -> bool:
        """同一事务里投一条事件（成交/撤单回灌），返回是否新建（dedupe 命中返回 False）。"""
        ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...
