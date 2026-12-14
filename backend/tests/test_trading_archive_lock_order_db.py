"""真库锁序回归（roadmap #20④ 同题）：归档退款不得「账户行 → 本金池行」。

基线缺陷：`ArchiveAccount.archive` 先锁账户行，退款时 `refund_archived_account`
才去锁本金池行（账户 → 池）；而 `AllocateCapital` / `WithdrawCapital` 固定
「池 → 账户」。两个事务交叉等待，Postgres 报 `40P01`（deadlock detected，
PR #323 对抗评审实测；基线同样复现）。

修复：归档在 advisory 之后、账户行之前先解析 principal 并预锁本金池，
锁序变成 **advisory → 池 → 账户**，与资金流一致；退款复用预锁的池对象，
不再回头取池行。

必须真库：行锁等待与死锁检测（40P01 / 55P03）只有真 Postgres 能给。
"""
from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict
from app.trading.application.binding import ArchiveAccount
from app.trading.application.capital import AllocateCapital, EnsureUserCapital
from app.trading.infrastructure.sql_repository import SqlTradingRepository
from tests.test_trading_order_atomicity_db import _cleanup, _seed_account, _snapshot
from tests.test_trading_place_order_lock_order_db import _wait_for_progress

pytestmark = pytest.mark.asyncio(loop_scope="session")

_AMOUNT = Decimal("100000.00")
_POOL_FOR_UPDATE = (
    "select 1 from user_capital where principal_id = :pid for update"
)
_ACCOUNT_FOR_UPDATE = "select 1 from capital_account where id = :aid for update"


async def _seed_user_principal() -> uuid.UUID:
    async with session_scope() as session:
        return (
            await session.execute(
                text(
                    "insert into principal (kind, display_name)"
                    " values ('user', :tag) returning id"
                ),
                {"tag": f"r120-{uuid.uuid4().hex[:10]}"},
            )
        ).scalar_one()


async def _fund_account(principal_id: uuid.UUID) -> uuid.UUID:
    """建户 + 从本金池分配 10 万：账户与池子处于会计一致状态。"""
    account_id = await _seed_account(principal_id, cash="0")
    async with session_scope() as session:
        repo = SqlTradingRepository(session)
        await EnsureUserCapital(repo).execute(principal_id)
        await AllocateCapital(repo).execute(
            principal_id=principal_id,
            account_id=account_id,
            amount=_AMOUNT,
        )
    return account_id


class _PoolAttemptRepo(SqlTradingRepository):
    """归档第一次尝试锁本金池时发信号（预锁或退款兜底都会经过这里）。"""

    def __init__(self, session: AsyncSession, attempt: asyncio.Event) -> None:
        super().__init__(session)
        self._attempt = attempt

    async def ensure_user_capital(self, *args, **kwargs):
        self._attempt.set()
        return await super().ensure_user_capital(*args, **kwargs)

    async def get_user_capital(self, principal_id, *, for_update: bool = False):
        if for_update:
            self._attempt.set()
        return await super().get_user_capital(principal_id, for_update=for_update)


async def _hold_pool_then_account(
    principal_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    pool_locked: asyncio.Event,
    pool_attempt: asyncio.Event,
    touched_account: asyncio.Event,
    release: asyncio.Event,
    errors: list[BaseException],
) -> None:
    """资金流一侧：先池行、再账户行（与 Allocate/Withdraw 同序）。"""
    async with session_scope() as session:
        await session.execute(text("set local deadlock_timeout = '100ms'"))
        await session.execute(text(_POOL_FOR_UPDATE), {"pid": principal_id})
        pool_locked.set()
        await pool_attempt.wait()
        try:
            await session.execute(text(_ACCOUNT_FOR_UPDATE), {"aid": account_id})
            touched_account.set()
            await release.wait()
        except DBAPIError as exc:  # 死锁受害者可能是资金流这一侧
            errors.append(exc)
        await session.rollback()


async def _archive_with_signal(
    account_id: uuid.UUID,
    pool_attempt: asyncio.Event,
    results: list,
    errors: list[BaseException],
) -> None:
    async with session_scope() as session:
        await session.execute(text("set local deadlock_timeout = '100ms'"))
        repo = _PoolAttemptRepo(session, pool_attempt)
        try:
            results.append(await ArchiveAccount(repo).archive(account_id=account_id))
        except DBAPIError as exc:
            errors.append(exc)
            await session.rollback()


async def test_archive_refund_does_not_deadlock_with_allocate() -> None:
    """归档（账户 → 池）与资金分配（池 → 账户）不得互等成死锁。

    基线：资金流先持池行；归档先锁账户行，退款时再等池行；资金流随后等
    账户行 → 40P01。修复后归档按「池 → 账户」预锁：资金流持池时归档只等池、
    不持账户；资金流拿账户后释放，归档再继续，全程无环。
    """
    principal_id = await _seed_user_principal()
    account_id = await _fund_account(principal_id)
    initial_pool = await _pool_state(principal_id)

    pool_locked = asyncio.Event()
    pool_attempt = asyncio.Event()
    touched_account = asyncio.Event()
    release = asyncio.Event()
    errors: list[BaseException] = []
    results: list = []
    allocator = asyncio.create_task(
        _hold_pool_then_account(
            principal_id,
            account_id,
            pool_locked=pool_locked,
            pool_attempt=pool_attempt,
            touched_account=touched_account,
            release=release,
            errors=errors,
        )
    )
    archive = None
    try:
        await asyncio.wait_for(pool_locked.wait(), timeout=10)
        archive = asyncio.create_task(
            _archive_with_signal(account_id, pool_attempt, results, errors)
        )
        # 归档走到「要池行」这一步（两种锁序都会）；随后资金流去碰账户行
        await _wait_for_progress(tasks=(archive, allocator), events=(pool_attempt,))
        # 基线在此成环；修复后资金流立即拿到账户行（归档还没锁账户）
        await _wait_for_progress(tasks=(archive, allocator), events=(touched_account,))
        release.set()
        await asyncio.wait_for(asyncio.gather(archive, allocator), timeout=10)

        sqlstates = [getattr(exc.orig, "sqlstate", None) for exc in errors]
        assert "40P01" not in sqlstates, (
            f"归档退款与资金分配互等成死锁（sqlstates={sqlstates}）"
        )
        assert errors == [], errors
        assert results and results[0].refunded == _AMOUNT, results

        snap = await _snapshot(account_id)
        assert [order.status for order in snap["orders"]] == []
        assert snap["cash"] == Decimal("0.00")
        assert snap["withdrawable_cash"] == Decimal("0.00")
        pool = await _pool_state(principal_id)
        assert pool == (initial_pool[0], initial_pool[1] + _AMOUNT), pool
        async with session_scope() as session:
            archived_at = (
                await session.execute(
                    text("select archived_at from capital_account where id = :aid"),
                    {"aid": account_id},
                )
            ).scalar_one()
        assert archived_at is not None
    finally:
        release.set()
        for task in (archive, allocator):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *[task for task in (archive, allocator) if task is not None],
            return_exceptions=True,
        )
        await _cleanup(account_id, principal_id, security_inserted=False)
        async with session_scope() as session:
            await session.execute(
                text("delete from principal where id = :pid"), {"pid": principal_id}
            )


async def _pool_state(principal_id: uuid.UUID) -> tuple[Decimal, Decimal]:
    async with session_scope() as session:
        row = (
            await session.execute(
                text(
                    "select total_capital, available_capital"
                    " from user_capital where principal_id = :pid"
                ),
                {"pid": principal_id},
            )
        ).one()
    return row[0], row[1]


async def test_archive_zero_cash_account_does_not_create_pool() -> None:
    """零现金/未分配账户归档：不得凭空写出默认本金的本金池行（评审 P2-3）。

    基线：归档预锁池时走 `EnsureUserCapital`，账户没有池就新建一行默认本金
    （1,000,000），再把 0 元退回去——数据污染。修复后只锁「已存在」的池；
    池不存在就跳过退款，也不建行。
    """
    principal_id = await _seed_user_principal()
    account_id = await _seed_account(principal_id, cash="0")
    try:
        async with session_scope() as session:
            outcome = await ArchiveAccount(
                SqlTradingRepository(session)
            ).archive(account_id=account_id)
        assert outcome.refunded == Decimal("0.00")

        async with session_scope() as session:
            pool_count = (
                await session.execute(
                    text(
                        "select count(*) from user_capital"
                        " where principal_id = :pid"
                    ),
                    {"pid": principal_id},
                )
            ).scalar_one()
            archived_at = (
                await session.execute(
                    text("select archived_at from capital_account where id = :aid"),
                    {"aid": account_id},
                )
            ).scalar_one()
        assert pool_count == 0, "零现金归档凭空建了 user_capital 行"
        assert archived_at is not None
    finally:
        await _cleanup(account_id, principal_id, security_inserted=False)
        async with session_scope() as session:
            await session.execute(
                text("delete from principal where id = :pid"), {"pid": principal_id}
            )


async def test_archive_no_pool_refunds_cash_without_inflating_principal() -> None:
    """有现金但无池行的历史账户：归档把钱退回，且不凭空造 1,000,000 本金。

    评审 324F-2R6X（P3-2）：修复前归档在池不存在时跳过退款，现金永久滞留在
    归档账户里。修复后按「账户仍占用的 initial_capital」补一行零新增本金的池
    （total=initial_capital、available=0），退款再按盈亏把现金并回 total/available。
    本例 initial_capital=2000、cash=3000（盈利 1000）：归档后池 total=available=3000，
    账户 cash/initial_capital 归零，`total - available == 0`。
    """
    principal_id = await _seed_user_principal()
    account_id = await _seed_account(principal_id, cash="3000.00")
    async with session_scope() as session:
        await session.execute(
            text(
                "update capital_account set initial_capital = 2000.00"
                " where id = :aid"
            ),
            {"aid": account_id},
        )
    try:
        async with session_scope() as session:
            outcome = await ArchiveAccount(
                SqlTradingRepository(session)
            ).archive(account_id=account_id)
        assert outcome.refunded == Decimal("3000.00"), outcome.refunded

        pool = await _pool_state(principal_id)
        assert pool == (Decimal("3000.00"), Decimal("3000.00")), pool
        assert pool[0] - pool[1] == Decimal("0.00"), "归档后仍有未清的本金占用"
        async with session_scope() as session:
            cash, initial_capital, archived_at = (
                await session.execute(
                    text(
                        "select cash, initial_capital, archived_at"
                        " from capital_account where id = :aid"
                    ),
                    {"aid": account_id},
                )
            ).one()
        assert (cash, initial_capital) == (Decimal("0.00"), Decimal("0.00"))
        assert archived_at is not None
    finally:
        await _cleanup(account_id, principal_id, security_inserted=False)
        async with session_scope() as session:
            await session.execute(
                text("delete from principal where id = :pid"), {"pid": principal_id}
            )


async def test_archive_multiple_unpooled_accounts_keep_pool_identity() -> None:
    """同一 principal 多个无池账户：播种池必须按全部未归档账户 Σ ic。

    复评 P2：只按当前账户 ic 播种时，后续无池账户的 ic 从未进 `total`、却仍按
    盈亏扣减，`total - available` 与 Σ 未归档 `initial_capital` 越差越远
    （实测 total=-3900 / available=1100）。本例三个无池账户（ic 2000/3000/5000，
    cash 2500/2800/5000），归档前两个：种子 = 10000，盈亏 +500 / -200，
    最终池 `total=10300 / available=5300`，`total-available=5000=ic(C)`。
    变异守卫：把播种改回 `account.initial_capital` → 本例红（used 变负）。
    """
    principal_id = await _seed_user_principal()
    first_id = await _seed_account(principal_id, cash="2500.00")
    second_id = await _seed_account(principal_id, cash="2800.00")
    remaining_id = await _seed_account(principal_id, cash="5000.00")
    async with session_scope() as session:
        await session.execute(
            text("update capital_account set initial_capital = 2000.00 where id = :aid"),
            {"aid": first_id},
        )
        await session.execute(
            text("update capital_account set initial_capital = 3000.00 where id = :aid"),
            {"aid": second_id},
        )
        await session.execute(
            text("update capital_account set initial_capital = 5000.00 where id = :aid"),
            {"aid": remaining_id},
        )
    try:
        async with session_scope() as session:
            first = await ArchiveAccount(
                SqlTradingRepository(session)
            ).archive(account_id=first_id)
        assert first.refunded == Decimal("2500.00"), first.refunded
        assert await _pool_state(principal_id) == (
            Decimal("10500.00"),
            Decimal("2500.00"),
        )

        async with session_scope() as session:
            second = await ArchiveAccount(
                SqlTradingRepository(session)
            ).archive(account_id=second_id)
        assert second.refunded == Decimal("2800.00"), second.refunded
        total, available = await _pool_state(principal_id)
        assert (total, available) == (Decimal("10300.00"), Decimal("5300.00"))
        # 恒等式：全部归档余额都回流后，池仍“占用”的只有未归档账户的 ic。
        assert total - available == Decimal("5000.00"), (total, available)
        async with session_scope() as session:
            remaining_ic = (
                await session.execute(
                    text(
                        "select initial_capital from capital_account"
                        " where id = :aid and archived_at is null"
                    ),
                    {"aid": remaining_id},
                )
            ).scalar_one()
            archived_cash = (
                await session.execute(
                    text(
                        "select coalesce(sum(cash), 0) from capital_account"
                        " where id in (:first, :second)"
                    ),
                    {"first": first_id, "second": second_id},
                )
            ).scalar_one()
        assert remaining_ic == Decimal("5000.00")
        assert archived_cash == Decimal("0.00"), "归档账户仍残留现金"
        assert available == Decimal("2500.00") + Decimal("2800.00")
    finally:
        for account_id in (first_id, second_id, remaining_id):
            await _cleanup(account_id, principal_id, security_inserted=False)
        async with session_scope() as session:
            await session.execute(
                text("delete from principal where id = :pid"), {"pid": principal_id}
            )


async def test_pool_seed_excludes_archived_accounts() -> None:
    """播种 Σ ic 必须只算未归档账户（`archived_at is null`）。

    复评守卫：评审把 `sum_unarchived_initial_capital` 的归档过滤删掉后整套仍绿，
    说明口径没被钉住。这里同一 principal 两个无池账户：A 零现金先归档（不建池），
    B 有现金再归档时触发播种；A 的 ic 必须被排除，否则池 `total` 虚高、
    `total-available` 与 Σ 未归档 ic 不再相等。
    变异守卫：去掉仓储的 `archived_at is null` → Σ 变 10000、池 `total` 变 11000，红。
    """
    principal_id = await _seed_user_principal()
    archived_id = await _seed_account(principal_id, cash="0")
    trigger_id = await _seed_account(principal_id, cash="7000.00")
    async with session_scope() as session:
        await session.execute(
            text("update capital_account set initial_capital = 4000.00 where id = :aid"),
            {"aid": archived_id},
        )
        await session.execute(
            text("update capital_account set initial_capital = 6000.00 where id = :aid"),
            {"aid": trigger_id},
        )
    try:
        async with session_scope() as session:
            first = await ArchiveAccount(
                SqlTradingRepository(session)
            ).archive(account_id=archived_id)
        assert first.refunded == Decimal("0.00")
        # 零现金归档不建池：播种路径还没被触发。
        assert await _pool_count(principal_id) == 0

        async with session_scope() as session:
            unarchived_sum = await SqlTradingRepository(
                session
            ).sum_unarchived_initial_capital(principal_id)
        assert unarchived_sum == Decimal("6000.00"), (
            "Σ ic 把已归档账户也算进来了"
        )

        async with session_scope() as session:
            second = await ArchiveAccount(
                SqlTradingRepository(session)
            ).archive(account_id=trigger_id)
        assert second.refunded == Decimal("7000.00"), second.refunded
        total, available = await _pool_state(principal_id)
        assert (total, available) == (Decimal("7000.00"), Decimal("7000.00"))
        assert total - available == Decimal("0.00"), (
            "已归档账户的 ic 仍留在池子里（used 虚高）"
        )
    finally:
        for account_id in (archived_id, trigger_id):
            await _cleanup(account_id, principal_id, security_inserted=False)
        async with session_scope() as session:
            await session.execute(
                text("delete from principal where id = :pid"), {"pid": principal_id}
            )


class _PauseAfterPoolProbeRepo(SqlTradingRepository):
    """归档探完「池不存在」后暂停：此时还没锁账户行，给分配留出交错窗口。"""

    def __init__(
        self,
        session: AsyncSession,
        reached: asyncio.Event,
        resume: asyncio.Event,
    ) -> None:
        super().__init__(session)
        self._reached = reached
        self._resume = resume
        self._fired = False

    async def get_user_capital(self, principal_id, *, for_update: bool = False):
        pool = await super().get_user_capital(principal_id, for_update=for_update)
        if for_update and not self._fired:
            self._fired = True
            self._reached.set()
            await self._resume.wait()
        return pool


async def _archive_paused_before_account(
    account_id: uuid.UUID,
    reached: asyncio.Event,
    resume: asyncio.Event,
) -> None:
    async with session_scope() as session:
        repo = _PauseAfterPoolProbeRepo(session, reached, resume)
        await ArchiveAccount(repo).archive(account_id=account_id)


async def _allocate_expecting_busy(
    principal_id: uuid.UUID,
    account_id: uuid.UUID,
    errors: list[BaseException],
) -> None:
    async with session_scope() as session:
        try:
            await AllocateCapital(SqlTradingRepository(session)).execute(
                principal_id=principal_id,
                account_id=account_id,
                amount=Decimal("1000.00"),
            )
        except Conflict as exc:
            errors.append(exc)


async def _pool_count(principal_id: uuid.UUID) -> int:
    async with session_scope() as session:
        return (
            await session.execute(
                text("select count(*) from user_capital where principal_id = :pid"),
                {"pid": principal_id},
            )
        ).scalar_one()


async def test_allocate_cannot_create_pool_while_archive_holds_advisory() -> None:
    """归档持有 advisory 时，分配不得建池后再与归档的「池不存在」分支交错。

    分配在 `EnsureUserCapital` 之前先取同一把 account advisory（评审 P2-3），
    因此归档持锁期间分配直接 `account.busy`，不会凭空建出池行。变异守卫：
    去掉分配的 advisory 检查后，分配会建池并成功入账（本用例红）。
    """
    principal_id = await _seed_user_principal()
    account_id = await _seed_account(principal_id, cash="0")

    reached = asyncio.Event()
    resume = asyncio.Event()
    archive = asyncio.create_task(
        _archive_paused_before_account(account_id, reached, resume)
    )
    errors: list[BaseException] = []
    allocator = None
    try:
        await asyncio.wait_for(reached.wait(), timeout=10)
        allocator = asyncio.create_task(
            _allocate_expecting_busy(principal_id, account_id, errors)
        )
        await asyncio.wait_for(allocator, timeout=10)

        assert errors and isinstance(errors[0], Conflict), errors
        assert getattr(errors[0], "code", None) == "account.busy", errors
        assert await _pool_count(principal_id) == 0

        resume.set()
        await asyncio.wait_for(archive, timeout=10)
        assert await _pool_count(principal_id) == 0
    finally:
        resume.set()
        for task in (archive, allocator):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *[task for task in (archive, allocator) if task is not None],
            return_exceptions=True,
        )
        await _cleanup(account_id, principal_id, security_inserted=False)
        async with session_scope() as session:
            await session.execute(
                text("delete from principal where id = :pid"), {"pid": principal_id}
            )