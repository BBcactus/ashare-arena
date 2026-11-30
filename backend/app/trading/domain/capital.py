"""用户本金池（capital pool）的领域常量与实体。

真钱先归到**用户级本金池**，再分配到各个资金账户（个人 / 比赛）。
账户只是池子的下游：分配扣池、转出回池、销户归档全额回流。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

# 新用户默认本金 100 万
DEFAULT_USER_CAPITAL = Decimal("1000000.00")
# 单账户现金上限 100 万（分配后 account.cash 不得超过）
MAX_ACCOUNT_CASH = Decimal("1000000.00")
# 一个用户最多同时持有 5 个活跃个人账户
MAX_ACTIVE_ACCOUNTS = 5


class CapitalTransferKind(StrEnum):
    ALLOCATE = "allocate"  # 池 → 账户
    WITHDRAW = "withdraw"  # 账户 → 池（用户主动转出）
    REFUND = "refund"  # 销户/归档回流 / 报名费原路退回
    ADMIN_GRANT = "admin_grant"  # 管理员充值入池（无账户）
    # owner 自助模拟入账（item 153）：模拟盘额度，不涉及真实资金；只进池，不自动分配到账户
    DEPOSIT = "deposit"
    # 报名费（item 371）：从本金池直接付给平台奖金池，不经过比赛账户——
    # 否则比赛账户起手就是 initial_capital - entry_fee，开局即 -1% 计入收益榜。
    FEE = "fee"


@dataclass(slots=True)
class UserCapitalPool:
    """一个 user principal 的本金池。"""

    id: int | None
    principal_id: UUID
    total_capital: Decimal
    available_capital: Decimal
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @property
    def allocated_capital(self) -> Decimal:
        return self.total_capital - self.available_capital


@dataclass(slots=True)
class CapitalTransferRecord:
    """本金流水（append-only）。"""

    principal_id: UUID
    kind: CapitalTransferKind
    amount: Decimal
    pool_balance_after: Decimal
    account_id: UUID | None = None
    account_balance_after: Decimal | None = None
    note: str = ""
    operator: str = ""
    dedupe_key: str | None = None
    id: int | None = None
    created_at: datetime | None = None


@dataclass(slots=True)
class CapitalPoolRow:
    """管理端列表：池 + 显示名 + 活跃个人账户数。"""

    principal_id: UUID
    display_name: str
    total_capital: Decimal
    available_capital: Decimal
    active_accounts: int
