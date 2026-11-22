"""用户本金池用例。

规则（owner 口径）：
- 真钱先归用户级本金池，默认 100 万；管理员充值只增 total。
- 一个用户最多 5 个活跃个人账户；单账户现金上限 100 万。
- 分配扣池、转出回池、销户归档全额回流；收益不自动转出。
- 所有金额走 Decimal，池行与账户行同事务加锁（先池后账户，固定加锁顺序防死锁）。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound
from app.shared.kernel.time import now_cn, trade_date_of
from app.trading.domain.capital import (
    DEFAULT_USER_CAPITAL,
    MAX_ACCOUNT_CASH,
    MAX_ACTIVE_ACCOUNTS,
    CapitalPoolRow,
    CapitalTransferKind,
    CapitalTransferRecord,
    UserCapitalPool,
)
from app.trading.domain.models import ZERO, Account, LedgerEntry, LedgerType, money
from app.trading.domain.ports import TradingRepository


def _amount(value: Decimal | str | float) -> Decimal:
    try:
        amount = money(Decimal(str(value)))
    except (InvalidOperation, ValueError) as exc:
        raise InvalidArgument("金额格式不合法", code="capital.bad_amount") from exc
    if amount <= 0:
        raise InvalidArgument("金额必须大于 0", code="capital.bad_amount")
    return amount


def _operator(principal_id: int) -> str:
    return f"user:{principal_id}"


@dataclass(slots=True)
class EnsureUserCapital:
    repo: TradingRepository

    async def execute(
        self, principal_id: int, *, for_update: bool = False
    ) -> UserCapitalPool:
        await self.repo.ensure_user_capital(
            principal_id,
            total=DEFAULT_USER_CAPITAL,
            available=DEFAULT_USER_CAPITAL,
        )
        pool = await self.repo.get_user_capital(principal_id, for_update=for_update)
        if pool is None:
            raise Conflict("用户本金池创建失败", code="capital.pool_missing")
        return pool


@dataclass(slots=True)
class AllocateCapital:
    repo: TradingRepository

    async def execute(
        self,
        *,
        principal_id: int,
        account_id: int,
        amount: Decimal | str | float,
        note: str = "",
        operator: str = "",
        dedupe_key: str | None = None,
        check_account_limit: bool = False,
    ) -> tuple[CapitalTransferRecord, Account]:
        """池 → 账户。`principal_id` 是用户本金 principal。"""
        value = _amount(amount)

        pool = await EnsureUserCapital(self.repo).execute(
            principal_id, for_update=True
        )
        # 先锁池再查 dedupe：并发同 key 的请求会串行，后来者看到已落库的流水直接返回，
        # 不会重复扣池（唯一索引只是最后一道保险）。
        if dedupe_key:
            existing = await self.repo.get_capital_transfer_by_dedupe(dedupe_key)
            if existing is not None:
                account = await self.repo.get_account(existing.account_id or account_id)
                if account is None:
                    raise NotFound("账户不存在", code="account.not_found")
                return existing, account
        account = await self.repo.get_account(account_id, for_update=True)
        if account is None:
            raise NotFound("账户不存在", code="account.not_found")
        if not await _account_owned_by(self.repo, principal_id, account):
            # 不暴露别人的账户是否存在
            raise NotFound("账户不存在", code="account.not_found")
        if account.archived:
            raise Conflict("账户已归档，不能分配本金", code="account.archived")
        if check_account_limit:
            await _assert_account_quota(self.repo, principal_id)
        if pool.available_capital < value:
            raise Conflict(
                f"本金池可用 {pool.available_capital}，不足以分配 {value}",
                code="capital.insufficient",
                detail={
                    "available_capital": str(pool.available_capital),
                    "amount": str(value),
                },
            )
        if money(account.cash + value) > MAX_ACCOUNT_CASH:
            raise Conflict(
                f"单账户现金上限 {MAX_ACCOUNT_CASH}，当前 {account.cash}，本次 {value}",
                code="capital.account_limit",
                detail={
                    "max_account_cash": str(MAX_ACCOUNT_CASH),
                    "cash": str(account.cash),
                    "amount": str(value),
                },
            )

        transfer = await _apply_allocation(
            self.repo,
            pool=pool,
            account=account,
            amount=value,
            note=note,
            operator=operator or _operator(principal_id),
            dedupe_key=dedupe_key,
        )
        await self.repo.commit()
        return transfer, account


@dataclass(slots=True)
class WithdrawCapital:
    repo: TradingRepository

    async def execute(
        self,
        *,
        principal_id: int,
        account_id: int,
        amount: Decimal | str | float,
        note: str = "",
        operator: str = "",
        dedupe_key: str | None = None,
    ) -> tuple[CapitalTransferRecord, Account]:
        """账户 → 池。只能动可用现金（不含挂单冻结）。"""
        value = _amount(amount)

        pool = await EnsureUserCapital(self.repo).execute(
            principal_id, for_update=True
        )
        # 与 Allocate 相同：池锁后查 dedupe，重复提交串行返回既有流水
        if dedupe_key:
            existing = await self.repo.get_capital_transfer_by_dedupe(dedupe_key)
            if existing is not None:
                account = await self.repo.get_account(existing.account_id or account_id)
                if account is None:
                    raise NotFound("账户不存在", code="account.not_found")
                return existing, account
        account = await self.repo.get_account(account_id, for_update=True)
        if account is None:
            raise NotFound("账户不存在", code="account.not_found")
        if not await _account_owned_by(self.repo, principal_id, account):
            raise NotFound("账户不存在", code="account.not_found")
        if account.archived:
            raise Conflict("账户已归档，不能转出本金", code="account.archived")
        if account.is_contest:
            # 比赛账户的钱是参赛承诺，赛后结算归档时才回池，比赛中途不能抽走
            raise Conflict(
                "比赛账户资金锁定到赛后结算，不能转出", code="capital.contest_locked"
            )
        if account.available_cash < value:
            raise Conflict(
                f"账户可用现金 {account.available_cash}，不足以转出 {value}",
                code="capital.insufficient_cash",
                detail={
                    "available_cash": str(account.available_cash),
                    "amount": str(value),
                },
            )

        account.cash = money(account.cash - value)
        account.initial_capital = money(account.initial_capital - value)
        account.sync_withdrawable()
        pool.available_capital = money(pool.available_capital + value)
        await self.repo.save_account(account)
        await self.repo.save_user_capital(pool)
        transfer = await self.repo.add_capital_transfer(
            CapitalTransferRecord(
                principal_id=principal_id,
                account_id=account.id,
                kind=CapitalTransferKind.WITHDRAW,
                amount=value,
                pool_balance_after=pool.available_capital,
                account_balance_after=account.cash,
                note=note,
                operator=operator or _operator(principal_id),
                dedupe_key=dedupe_key,
            )
        )
        await self.repo.add_ledger(
            LedgerEntry(
                account_id=account.id or 0,
                trade_date=trade_date_of(now_cn()),
                type=LedgerType.CAPITAL_OUT,
                delta_cash=money(-value),
                delta_qty=0,
                balance_after=account.cash,
                note=note or "本金转出",
                dedupe_key=f"capital:{transfer.id}",
            )
        )
        await self.repo.commit()
        return transfer, account


@dataclass(slots=True)
class OpenPersonalAccount:
    repo: TradingRepository

    async def execute(
        self,
        *,
        principal_id: int,
        name: str,
        amount: Decimal | str | float,
        dedupe_key: str | None = None,
    ) -> tuple[Account, CapitalTransferRecord]:
        """新建个人账户并一次性分配本金。账户归属用户本人 principal。"""
        value = _amount(amount)
        clean_name = (name or "").strip()
        if len(clean_name) > 32:
            raise Conflict("账户名最多 32 个字符", code="account.bad_name")

        pool = await EnsureUserCapital(self.repo).execute(
            principal_id, for_update=True
        )
        await _assert_account_quota(self.repo, principal_id)
        if pool.available_capital < value:
            raise Conflict(
                f"本金池可用 {pool.available_capital}，不足以分配 {value}",
                code="capital.insufficient",
                detail={
                    "available_capital": str(pool.available_capital),
                    "amount": str(value),
                },
            )
        if value > MAX_ACCOUNT_CASH:
            raise Conflict(
                f"单账户现金上限 {MAX_ACCOUNT_CASH}",
                code="capital.account_limit",
                detail={"max_account_cash": str(MAX_ACCOUNT_CASH)},
            )

        account = Account(
            id=None,
            principal_id=principal_id,
            initial_capital=ZERO,
            cash=ZERO,
            frozen_cash=ZERO,
            withdrawable_cash=ZERO,
            source="personal",
            name=clean_name,
        )
        account = await self.repo.add_account(account)
        transfer = await _apply_allocation(
            self.repo,
            pool=pool,
            account=account,
            amount=value,
            note="新建账户分配本金",
            operator=_operator(principal_id),
            dedupe_key=dedupe_key,
        )
        await self.repo.commit()
        return account, transfer


@dataclass(slots=True)
class AdminGrantCapital:
    repo: TradingRepository

    async def execute(
        self,
        *,
        principal_id: int,
        amount: Decimal | str | float,
        admin_id: str | int,
        note: str,
    ) -> tuple[UserCapitalPool, CapitalTransferRecord]:
        """管理员充值：total 与 available 同步累加，账户侧无变化。"""
        value = _amount(amount)
        clean_note = (note or "").strip()
        if not clean_note:
            raise InvalidArgument("充值备注必填", code="capital.note_required")
        if await self.repo.resolve_user_principal(principal_id) != principal_id:
            raise NotFound("用户不存在", code="user.not_found")

        pool = await EnsureUserCapital(self.repo).execute(
            principal_id, for_update=True
        )
        pool.total_capital = money(pool.total_capital + value)
        pool.available_capital = money(pool.available_capital + value)
        await self.repo.save_user_capital(pool)
        transfer = await self.repo.add_capital_transfer(
            CapitalTransferRecord(
                principal_id=principal_id,
                account_id=None,
                kind=CapitalTransferKind.ADMIN_GRANT,
                amount=value,
                pool_balance_after=pool.available_capital,
                account_balance_after=None,
                note=clean_note,
                operator=f"admin:{admin_id}",
            )
        )
        await self.repo.commit()
        return pool, transfer


@dataclass(slots=True)
class ListUserCapitals:
    repo: TradingRepository

    async def execute(self, search: str = "") -> list[CapitalPoolRow]:
        return await self.repo.list_user_capitals(search)


async def refund_archived_account(
    repo: TradingRepository, account: Account
) -> CapitalTransferRecord | None:
    """归档回流：把账户可用现金全额退回归属用户的本金池。

    找不到归属用户（平台 agent / owner）就跳过；没有可用现金也跳过。
    """
    if account.available_cash <= 0:
        return None
    owner_principal = await repo.resolve_user_principal(account.principal_id)
    if owner_principal is None:
        return None

    # 固定加锁顺序：先池后账户（与 Allocate/Withdraw 一致）
    pool = await EnsureUserCapital(repo).execute(owner_principal, for_update=True)
    locked = await repo.get_account(account.id or 0, for_update=True)
    if locked is None:
        return None
    amount = locked.available_cash
    if amount <= 0:
        return None

    locked.cash = money(locked.cash - amount)
    locked.initial_capital = money(locked.initial_capital - amount)
    locked.sync_withdrawable()
    pool.available_capital = money(pool.available_capital + amount)
    await repo.save_account(locked)
    await repo.save_user_capital(pool)
    transfer = await repo.add_capital_transfer(
        CapitalTransferRecord(
            principal_id=owner_principal,
            account_id=locked.id,
            kind=CapitalTransferKind.REFUND,
            amount=amount,
            pool_balance_after=pool.available_capital,
            account_balance_after=locked.cash,
            note="归档退回本金池",
            operator=_operator(owner_principal),
        )
    )
    await repo.add_ledger(
        LedgerEntry(
            account_id=locked.id or 0,
            trade_date=trade_date_of(now_cn()),
            type=LedgerType.CAPITAL_OUT,
            delta_cash=money(-amount),
            delta_qty=0,
            balance_after=locked.cash,
            note="归档退回本金池",
            dedupe_key=f"capital:{transfer.id}",
        )
    )
    # 归档对象与锁定行是同一个 session identity，回填供调用方返回
    account.cash = locked.cash
    account.initial_capital = locked.initial_capital
    account.withdrawable_cash = locked.withdrawable_cash
    return transfer


async def _account_owned_by(
    repo: TradingRepository, principal_id: int, account: Account
) -> bool:
    if account.principal_id == principal_id:
        return True
    return await repo.resolve_user_principal(account.principal_id) == principal_id


async def _assert_account_quota(repo: TradingRepository, principal_id: int) -> None:
    active = await repo.count_active_personal_accounts(principal_id)
    if active >= MAX_ACTIVE_ACCOUNTS:
        raise Conflict(
            f"最多同时持有 {MAX_ACTIVE_ACCOUNTS} 个活跃个人账户",
            code="capital.too_many_accounts",
            detail={"active": active, "limit": MAX_ACTIVE_ACCOUNTS},
        )


async def _apply_allocation(
    repo: TradingRepository,
    *,
    pool: UserCapitalPool,
    account: Account,
    amount: Decimal,
    note: str,
    operator: str,
    dedupe_key: str | None,
) -> CapitalTransferRecord:
    account.cash = money(account.cash + amount)
    account.initial_capital = money(account.initial_capital + amount)
    account.sync_withdrawable()
    pool.available_capital = money(pool.available_capital - amount)
    await repo.save_account(account)
    await repo.save_user_capital(pool)
    transfer = await repo.add_capital_transfer(
        CapitalTransferRecord(
            principal_id=pool.principal_id,
            account_id=account.id,
            kind=CapitalTransferKind.ALLOCATE,
            amount=amount,
            pool_balance_after=pool.available_capital,
            account_balance_after=account.cash,
            note=note,
            operator=operator,
            dedupe_key=dedupe_key,
        )
    )
    await repo.add_ledger(
        LedgerEntry(
            account_id=account.id or 0,
            trade_date=trade_date_of(now_cn()),
            type=LedgerType.CAPITAL_IN,
            delta_cash=amount,
            delta_qty=0,
            balance_after=account.cash,
            note=note or "本金分配",
            dedupe_key=f"capital:{transfer.id}",
        )
    )
    return transfer
