"""竞技领域端口（domain 定义，infrastructure 实现）。"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from app.competition.domain.models import Contest, ContestEntry, ContestStatus
from app.shared.events.domain.models import NewEvent


@dataclass(frozen=True, slots=True)
class AgentBrief:
    """排行榜要展示的 agent 身份（只读快照）。"""

    agent_id: int
    name: str
    role: str
    principal_id: int
    status: str


@dataclass(frozen=True, slots=True)
class AccountSnapshot:
    """一个账户的净值快照（跨领域只读，交易领域算好再给）。"""

    account_id: int
    initial_capital: Decimal
    cash: Decimal
    market_value: Decimal
    equity: Decimal
    positions: int
    trades: int
    gaps: tuple[str, ...] = ()


class ContestRepositoryPort(Protocol):
    async def create_contest(self, contest: Contest) -> Contest: ...
    async def get_contest(self, contest_id: int) -> Contest | None: ...
    async def list_contests(
        self, status: ContestStatus | str | None = None, limit: int = 50
    ) -> list[Contest]: ...
    async def save_contest(self, contest: Contest) -> None: ...

    async def create_entry(self, entry: ContestEntry) -> ContestEntry: ...
    async def get_entry(self, contest_id: int, agent_id: int) -> ContestEntry | None: ...
    async def list_entries(self, contest_id: int) -> list[ContestEntry]: ...
    async def count_entries(self, contest_id: int) -> int: ...
    async def save_entry(self, entry: ContestEntry) -> None: ...

    async def emit(self, event: NewEvent) -> bool: ...
    async def commit(self) -> None: ...


class AgentDirectoryPort(Protocol):
    """按 agent_id 取身份信息（identity 领域提供）。"""

    async def agent(self, agent_id: int) -> AgentBrief | None: ...


class TradingAccountPort(Protocol):
    """账户与净值读写（trading 领域提供，竞技只读 + 报名时建账户）。"""

    async def ensure_account(
        self, principal_id: int, initial_capital: Decimal, *, agent_id: int | None = None
    ) -> int:
        """确保该 principal 有模拟盘账户，返回 account_id（无则按初始资金开一个）。"""
        ...

    async def snapshot(self, account_id: int) -> AccountSnapshot | None: ...

    async def charge(self, account_id: int, amount: Decimal, *, note: str = "") -> bool:
        """从账户可用现金扣钱（报名费）。钱不够返回 False，不做任何写入。"""
        ...

    async def credit(self, account_id: int, amount: Decimal, *, note: str = "") -> bool:
        """给账户入账（奖金）。账户取不到返回 False。"""
        ...
