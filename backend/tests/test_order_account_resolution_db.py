"""真库：下单账户解析不再把比赛账户当隐式兜底（item 376）。

FakeRepo 能测逻辑，但测不到「报名自动绑定的 is_default 真落成 false」和部分唯一索引
下「个人默认 + 比赛非默认」能共存。这里用真库跑两条链路：

1. `TradingAccountAdapter.ensure_account`（报名路径）建的比赛绑定 `is_default=false`，
   即便它是该 agent 的第一个绑定；
2. `orders.resolve_account` 不传 `account_id` 时只认个人默认户，只绑了比赛户就报
   `account.required`，显式传则正常返回比赛户。

清理按 account_id 删绑定再删账户（capital_account → agent_account_binding 的 FK 是
RESTRICT，顺序不能反）。
"""
from __future__ import annotations

from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete

from app.competition.infrastructure.adapters import TradingAccountAdapter
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import InvalidArgument
from app.trading.application.orders import resolve_account
from app.trading.domain.models import Account, AccountBinding
from app.trading.infrastructure.models import AgentAccountBinding, CapitalAccount
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_trading_order_flow import _settings

pytestmark = pytest.mark.asyncio(loop_scope="session")

#: capital_account.contest_id 没有 FK，取一个不会撞真实赛事的号即可。
CONTEST_ID = 2_147_000_376


async def _cleanup(account_ids: list[UUID]) -> None:
    if not account_ids:
        return
    async with session_scope() as session:
        await session.execute(
            delete(AgentAccountBinding).where(
                AgentAccountBinding.account_id.in_(account_ids)
            )
        )
        await session.execute(
            delete(CapitalAccount).where(CapitalAccount.id.in_(account_ids))
        )


async def _seed_account(
    *,
    principal_id: UUID,
    source: str = "personal",
    contest_id: int | None = None,
    owner_agent_id: UUID | None = None,
) -> UUID:
    async with session_scope() as session:
        account = await SqlTradingRepository(session).add_account(
            Account(
                id=None,
                principal_id=principal_id,
                initial_capital=Decimal("100000.00"),
                cash=Decimal("100000.00"),
                withdrawable_cash=Decimal("0.00")
                if contest_id is not None
                else Decimal("100000.00"),
                source=source,
                contest_id=contest_id,
                owner_agent_id=owner_agent_id,
            )
        )
        assert account.id is not None
        return account.id


async def _bind(agent_id: UUID, account_id: UUID, *, is_default: bool) -> None:
    async with session_scope() as session:
        await SqlTradingRepository(session).add_binding(
            AccountBinding(
                agent_id=agent_id,
                account_id=account_id,
                is_default=is_default,
                source="user",
            )
        )


async def test_default_resolution_skips_contest_account() -> None:
    """个人户与比赛户都绑着时，不传 account_id 落在个人户（比赛户 is_default=false）。"""
    agent_id, principal_id = uuid4(), uuid4()
    personal = await _seed_account(principal_id=principal_id)
    contest = await _seed_account(
        principal_id=principal_id,
        source="contest",
        contest_id=CONTEST_ID,
        owner_agent_id=agent_id,
    )
    try:
        await _bind(agent_id, personal, is_default=True)
        await _bind(agent_id, contest, is_default=False)

        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            resolved = await resolve_account(repo, _settings(), agent_id=agent_id)
            contest_binding = await repo.get_binding(agent_id, contest)

        assert resolved.id == personal
        assert contest_binding is not None and contest_binding.is_default is False
    finally:
        await _cleanup([personal, contest])


async def test_contest_only_bindings_require_explicit_account_id() -> None:
    """只有比赛户 → 不传 account_id 报 account.required；显式传就返回比赛户。"""
    agent_id, principal_id = uuid4(), uuid4()
    contest = await _seed_account(
        principal_id=principal_id,
        source="contest",
        contest_id=CONTEST_ID + 1,
        owner_agent_id=agent_id,
    )
    try:
        await _bind(agent_id, contest, is_default=False)

        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            with pytest.raises(InvalidArgument) as exc:
                await resolve_account(repo, _settings(), agent_id=agent_id)
            explicit = await resolve_account(
                repo, _settings(), agent_id=agent_id, account_id=contest
            )

        assert exc.value.code == "account.required"
        assert explicit.id == contest
        assert explicit.contest_id == CONTEST_ID + 1
    finally:
        await _cleanup([contest])


async def test_contest_signup_binding_is_not_default_in_db() -> None:
    """报名路径首绑定也不占默认位：真库落库后 is_default=false（item 376 的回归点）。"""
    agent_id, principal_id = uuid4(), uuid4()
    adapter = TradingAccountAdapter(settings=None, market=None)  # type: ignore[arg-type]
    account_id = await adapter.ensure_account(
        principal_id,
        Decimal("100000.00"),
        agent_id=agent_id,
        contest_id=CONTEST_ID + 2,
    )
    try:
        async with session_scope() as session:
            repo = SqlTradingRepository(session)
            binding = await repo.get_binding(agent_id, account_id)
            account = await repo.get_account(account_id)
            with pytest.raises(InvalidArgument) as exc:
                await resolve_account(repo, _settings(), agent_id=agent_id)

        assert binding is not None
        assert binding.is_default is False
        assert binding.source == "contest"
        assert account is not None and account.contest_id == CONTEST_ID + 2
        # 报名后不传 account_id 不会落到比赛账户，而是明确要求显式指定
        assert exc.value.code == "account.required"
    finally:
        await _cleanup([account_id])
