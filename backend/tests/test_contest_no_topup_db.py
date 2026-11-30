"""真库：比赛账户禁止追加本金（item 374）。

为什么必须真库：判据本身在 `ensure_contest_topup_allowed`（假仓储用例在
`tests/test_capital_pool.py`），但这条闸门读的是跨域投影
`SqlTradingRepository.contest_trade_gate`（`table("contest")`，不 import 比赛域 ORM）。
投影列名/状态值一旦漂移，假仓储永远发现不了：账户会被当成「比赛行不存在」fail-closed，
或者更糟——状态读错把赛期判成未开赛。这里用真 `contest` 行 + 真 `capital_account` 行跑
`AllocateCapital`，再回读账户与本金池，确认钱一分没动。

临时行全部用 uuid/固定 id 标记，用完按外键顺序删干净；不碰种子数据。
"""
from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import delete, text

from app.competition.domain.models import Contest, ContestStatus, Duration
from app.competition.infrastructure.models import Contest as ContestRow
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict
from app.trading.application.capital import AllocateCapital
from app.trading.infrastructure.sql_repository import SqlTradingRepository

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def _require_db() -> None:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1 from capital_account limit 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库只表示本机没有真库
        pytest.skip(f"比赛本金闸门真库用例需要真库：{exc}")


async def _seed_contest(*, status: ContestStatus, start: date, end: date) -> int:
    async with session_scope() as session:
        created = await SqlContestRepository(session).create_contest(
            Contest(
                id=None,
                name=f"本金闸门-{uuid.uuid4().hex[:8]}",
                start_date=start,
                end_date=end,
                duration=Duration.SPRINT_30,
                status=status,
            )
        )
    assert created.id is not None
    return created.id


async def _seed_contest_account(
    *, principal_id: uuid.UUID, contest_id: int, cash: str
) -> uuid.UUID:
    async with session_scope() as session:
        return (
            await session.execute(
                text(
                    "insert into capital_account "
                    "(principal_id, name, initial_capital, cash, withdrawable_cash, "
                    " source, contest_id) "
                    "values (:pid, :name, :cash, :cash, 0.00, 'contest', :cid) "
                    "returning id"
                ),
                {
                    "pid": principal_id,
                    "name": f"本金闸门-{uuid.uuid4().hex[:8]}",
                    "cash": cash,
                    "cid": contest_id,
                },
            )
        ).scalar_one()


async def _cleanup(
    *, account_id: uuid.UUID, contest_id: int, principal_id: uuid.UUID
) -> None:
    async with session_scope() as session:
        # oms_ledger.account_id 有外键，必须先删流水再删账户
        await session.execute(
            text("delete from oms_ledger where account_id = :aid"), {"aid": account_id}
        )
        await session.execute(
            text("delete from capital_transfer where account_id = :aid"),
            {"aid": account_id},
        )
        await session.execute(
            text("delete from user_capital where principal_id = :pid"),
            {"pid": principal_id},
        )
        await session.execute(
            text("delete from capital_account where id = :aid"), {"aid": account_id}
        )
        await session.execute(delete(ContestRow).where(ContestRow.id == contest_id))


async def _account_cash(account_id: uuid.UUID) -> str:
    async with session_scope() as session:
        return str(
            (
                await session.execute(
                    text("select cash from capital_account where id = :aid"),
                    {"aid": account_id},
                )
            ).scalar_one()
        )


async def test_contest_account_topup_rejected_without_moving_money() -> None:
    """赛中追加：409 `contest.topup_forbidden`，detail 带 contest_id/phase，账户与池都不动。"""
    await _require_db()
    principal_id = uuid.uuid4()
    today = date.today()
    contest_id = await _seed_contest(
        status=ContestStatus.RUNNING,
        start=today - timedelta(days=5),
        end=today + timedelta(days=5),
    )
    account_id = await _seed_contest_account(
        principal_id=principal_id, contest_id=contest_id, cash="100000.00"
    )
    try:
        async with session_scope() as session:
            with pytest.raises(Conflict) as exc:
                await AllocateCapital(SqlTradingRepository(session)).execute(
                    principal_id=principal_id,
                    account_id=account_id,
                    amount="50000.00",
                )
            # 拒绝发生在 commit 之前；显式回滚，别把 EnsureUserCapital 建的池行带出去
            await session.rollback()

        assert exc.value.code == "contest.topup_forbidden"
        assert exc.value.message == "比赛账户在赛期内不可追加本金"
        assert exc.value.detail["contest_id"] == contest_id
        assert exc.value.detail["phase"] == "running"

        assert await _account_cash(account_id) == "100000.00"
        async with session_scope() as session:
            pool_rows = (
                await session.execute(
                    text("select count(*) from user_capital where principal_id = :pid"),
                    {"pid": principal_id},
                )
            ).scalar_one()
            ledger_rows = (
                await session.execute(
                    text("select count(*) from oms_ledger where account_id = :aid"),
                    {"aid": account_id},
                )
            ).scalar_one()
        assert pool_rows == 0
        assert ledger_rows == 0
    finally:
        await _cleanup(
            account_id=account_id, contest_id=contest_id, principal_id=principal_id
        )


async def test_contest_initial_funding_still_allowed() -> None:
    """报名首次注资走 `initial_funding=True`，真库链路照常扣池、落流水。"""
    await _require_db()
    principal_id = uuid.uuid4()
    today = date.today()
    contest_id = await _seed_contest(
        status=ContestStatus.APPLYING,
        start=today + timedelta(days=3),
        end=today + timedelta(days=33),
    )
    account_id = await _seed_contest_account(
        principal_id=principal_id, contest_id=contest_id, cash="0.00"
    )
    try:
        async with session_scope() as session:
            _, updated = await AllocateCapital(SqlTradingRepository(session)).execute(
                principal_id=principal_id,
                account_id=account_id,
                amount="100000.00",
                note=f"contest:{contest_id}:capital",
                dedupe_key=f"contest:{contest_id}:capital:{uuid.uuid4()}",
                initial_funding=True,
            )
        assert updated.cash == 100000

        assert await _account_cash(account_id) == "100000.00"
        async with session_scope() as session:
            available = (
                await session.execute(
                    text(
                        "select available_capital from user_capital "
                        "where principal_id = :pid"
                    ),
                    {"pid": principal_id},
                )
            ).scalar_one()
        assert str(available) == "900000.00"
    finally:
        await _cleanup(
            account_id=account_id, contest_id=contest_id, principal_id=principal_id
        )
