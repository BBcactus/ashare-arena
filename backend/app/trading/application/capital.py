"""用户本金池用例。

规则（owner 口径）：
- 真钱先归用户级本金池，默认 100 万；管理员充值只增 total。
- 一个用户最多 5 个活跃个人账户；单账户现金上限 100 万。
- 分配扣池、转出回池、销户归档全额回流；收益不自动转出。
- 所有金额走 Decimal，池行与账户行同事务加锁（**池 → 账户**，固定加锁顺序防死锁；
  归档退款由 `ArchiveAccount` 先预锁池再锁账户，不在账户行之后回头取池）。
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from app.shared.events.domain.capital_changed import (
    ACCOUNT_KIND_CONTEST,
    ACCOUNT_KIND_PERSONAL,
    capital_changed_event,
)
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound
from app.shared.kernel.time import now_cn, now_utc, trade_date_of
from app.trading.application.contest_gate import ensure_contest_topup_allowed
from app.trading.domain.account_rules import AccountRules, build_account_rules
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


async def announce_capital_change(
    repo: TradingRepository,
    account: Account,
    *,
    kind: str,
    amount: Decimal,
    reason: str = "",
    by: str = "",
) -> None:
    """发 `trading.capital_changed`（P1 定向：只叫醒这个账户的 owner agent）。

    **必须定向**：A agent 的钱变了不能叫醒 B（§5.8.2）。没有 `owner_agent_id` 的账户
    （owner 手工开的、平台户）没人可叫，直接不发——绝不能退化成广播。
    与账务写在同一事务里：钱改了却没通知，agent 会按旧余额下单。
    """
    if account.owner_agent_id is None:
        return
    await repo.emit(
        capital_changed_event(
            agent_id=account.owner_agent_id,
            account_id=account.id,
            account_kind=ACCOUNT_KIND_CONTEST if account.is_contest else ACCOUNT_KIND_PERSONAL,
            contest_id=account.contest_id,
            kind=kind,
            amount=amount,
            total=account.cash,
            available=account.available_cash,
            as_of=now_utc(),
            reason=reason,
            by=by,
        )
    )


def _operator(principal_id: UUID) -> str:
    return f"user:{principal_id}"


@dataclass(slots=True)
class EnsureUserCapital:
    repo: TradingRepository

    async def execute(
        self, principal_id: UUID, *, for_update: bool = False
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
        principal_id: UUID,
        account_id: UUID,
        amount: Decimal | str | float,
        note: str = "",
        operator: str = "",
        dedupe_key: str | None = None,
        check_account_limit: bool = False,
        rules: AccountRules | None = None,
        capital_kind: str = "allocate",
        initial_funding: bool = False,
    ) -> tuple[CapitalTransferRecord, Account]:
        """池 → 账户。`principal_id` 是用户本金 principal。

        `rules` 只在显式传时写入（item 275 S3）：分配不覆盖账户已有规则——
        否则管理员 PATCH 放开板块后，下一次追加本金会把它重置回建户快照。

        `initial_funding` 只给比赛报名建户的首次注资用（`_fund_contest_account`）：
        比赛账户在赛期内禁止追加本金（item 374），其余调用方不得传 True——API 层
        不暴露这个参数，传错的入口等于自己绕开同一起跑线规则。
        """
        value = _amount(amount)

        # 与归档同一把账户 advisory：归档按「advisory → 池 → 账户」预锁，分配/提取
        # 若先建池再锁账户，就会在「池不存在」的窗口里与归档交错（评审 P2-3）。
        # 拿不到按账户忙碌处理，与下单/撤单/撮合同口径。
        if not await self.repo.try_lock_account(account_id):
            raise Conflict(
                "账户正在记账（撮合结算中），请稍后重试", code="account.busy"
            )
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
        # 锁内列读（roadmap #20③）：路由在调用前做过 `_owned_account` 预读，命中身份
        # 映射时 `get_account(for_update=True)` 仍是旧快照；余额与上限必须按库里的现金算。
        account = await self.repo.get_account_for_update(account_id)
        if account is None:
            raise NotFound("账户不存在", code="account.not_found")
        if not await _account_owned_by(self.repo, principal_id, account):
            # 不暴露别人的账户是否存在
            raise NotFound("账户不存在", code="account.not_found")
        if account.archived:
            raise Conflict("账户已归档，不能分配本金", code="account.archived")
        if not initial_funding:
            # 比赛账户的钱只有报名那一次（owner 口径：赛中不能加钱翻本）
            await ensure_contest_topup_allowed(
                self.repo, account, today=trade_date_of(now_cn())
            )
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
            rules=rules,
        )
        await announce_capital_change(
            self.repo,
            account,
            kind=capital_kind,
            amount=value,
            reason=note,
            by=operator,
        )
        await self.repo.commit()
        return transfer, account


@dataclass(slots=True)
class WithdrawCapital:
    repo: TradingRepository

    async def execute(
        self,
        *,
        principal_id: UUID,
        account_id: UUID,
        amount: Decimal | str | float,
        note: str = "",
        operator: str = "",
        dedupe_key: str | None = None,
    ) -> tuple[CapitalTransferRecord, Account]:
        """账户 → 池。只能动可用现金（不含挂单冻结）。"""
        value = _amount(amount)

        # 与 Allocate 同序：advisory → 池 → 账户。归档持有 advisory 时这里直接
        # 按账户忙碌返回，不会在「账户 → 池」方向上与其交错。
        if not await self.repo.try_lock_account(account_id):
            raise Conflict(
                "账户正在记账（撮合结算中），请稍后重试", code="account.busy"
            )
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
        # 锁内列读（roadmap #20③）：与 Allocate 同理——路由预读过账户，余额必须按
        # 库里的现金/冻结算，不能用身份映射里的旧快照。
        account = await self.repo.get_account_for_update(account_id)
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
                account_id=account.id,
                trade_date=trade_date_of(now_cn()),
                type=LedgerType.CAPITAL_OUT,
                delta_cash=money(-value),
                delta_qty=0,
                balance_after=account.cash,
                note=note or "本金转出",
                dedupe_key=f"capital:{transfer.id}",
            )
        )
        await announce_capital_change(
            self.repo,
            account,
            kind="withdraw",
            amount=value,
            reason=note,
            by=operator,
        )
        await self.repo.commit()
        return transfer, account


@dataclass(slots=True)
class OpenPersonalAccount:
    repo: TradingRepository

    async def execute(
        self,
        *,
        principal_id: UUID,
        name: str,
        amount: Decimal | str | float,
        dedupe_key: str | None = None,
        rules_spec: Mapping[str, Any] | None = None,
        role_template: Mapping[str, Any] | None = None,
    ) -> tuple[Account, CapitalTransferRecord]:
        """新建个人账户并一次性分配本金。账户归属用户本人 principal。

        `rules_spec` 是请求显式规则，`role_template` 是用户选择的角色模板
        （`role.mandate` + 打法/禁买）；优先级与缺省见 `build_account_rules`。
        """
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
            rules=build_account_rules(explicit=rules_spec, template=role_template),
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
        principal_id: UUID,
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
@dataclass(frozen=True, slots=True)
class DepositResult:
    """一次自助模拟入账的结果。

    `daily_used` 含本笔（重复提交时 = 库里已落那笔之后当天的累计），供接口回显额度。
    池对象是加钱之后的快照；重复提交时是当前池（不等于那笔当时的水位）。
    """

    pool: UserCapitalPool
    transfer: CapitalTransferRecord
    duplicate: bool
    daily_used: Decimal


@dataclass(slots=True)
class DepositCapital:
    """owner 自助模拟入账（item 153）。

    与 `AdminGrantCapital` 的区别是**语义**而不是金额：这条是用户给自己加模拟盘额度，
    审计 actor 是 owner 本人、运算符 `user:<principal_id>`；管理员那条是代操作，
    actor 是 admin、必须填备注。两条都只动池（total 与 available 同步加），
    账户侧必须再走 `AllocateCapital` 才能拿到钱。
    """

    repo: TradingRepository

    async def execute(
        self,
        *,
        principal_id: UUID,
        amount: Decimal | str | float,
        max_per_request: Decimal | str | float,
        daily_limit: Decimal | str | float,
        note: str = "",
        idempotency_key: str | None = None,
    ) -> DepositResult:
        value = _amount(amount)
        per_request = _amount(max_per_request)
        per_day = _amount(daily_limit)
        clean_note = (note or "").strip()
        if len(clean_note) > 64:
            raise InvalidArgument("备注最多 64 个字符", code="capital.note_too_long")
        dedupe_key = _deposit_dedupe_key(principal_id, idempotency_key)

        pool = await EnsureUserCapital(self.repo).execute(
            principal_id, for_update=True
        )
        # 先锁池再查 dedupe（与 Allocate/Withdraw 同序）：并发同键请求串行，
        # 后来者看到已落库的流水直接返回；上限检查排在后面，重放不会被额度变化打成 422。
        if dedupe_key:
            existing = await self.repo.get_capital_transfer_by_dedupe(dedupe_key)
            if existing is not None:
                return DepositResult(
                    pool=pool,
                    transfer=existing,
                    duplicate=True,
                    daily_used=await self._used_today(principal_id),
                )
        if value > per_request:
            raise InvalidArgument(
                f"单次模拟入账上限 {per_request}，本次 {value}",
                code="capital.deposit_over_request_limit",
                detail={
                    "max_per_request": str(per_request),
                    "amount": str(value),
                },
            )
        used = await self._used_today(principal_id)
        if used + value > per_day:
            raise InvalidArgument(
                f"今日模拟入账额度 {per_day}，已用 {used}，本次 {value}",
                code="capital.deposit_over_daily_limit",
                detail={
                    "daily_limit": str(per_day),
                    "daily_used": str(used),
                    "amount": str(value),
                },
            )

        pool.total_capital = money(pool.total_capital + value)
        pool.available_capital = money(pool.available_capital + value)
        await self.repo.save_user_capital(pool)
        transfer = await self.repo.add_capital_transfer(
            CapitalTransferRecord(
                principal_id=principal_id,
                account_id=None,
                kind=CapitalTransferKind.DEPOSIT,
                amount=value,
                pool_balance_after=pool.available_capital,
                account_balance_after=None,
                note=clean_note or "模拟入账",
                operator=_operator(principal_id),
                dedupe_key=dedupe_key or None,
            )
        )
        await self.repo.commit()
        return DepositResult(
            pool=pool,
            transfer=transfer,
            duplicate=False,
            daily_used=money(used + value),
        )

    async def _used_today(self, principal_id: UUID) -> Decimal:
        return await deposit_used_today(self.repo, principal_id)


async def deposit_used_today(repo: TradingRepository, principal_id: UUID) -> Decimal:
    """今天（北京时间自然日）已模拟入账的总额；池接口与额度校验共用同一口径。"""
    return await repo.sum_capital_transfers(
        principal_id,
        kind=CapitalTransferKind.DEPOSIT,
        since=_day_start_cn(),
    )


def _day_start_cn() -> datetime:
    """每日额度窗口按**自然日**（北京时间 00:00 重置），与交易日/开盘无关。"""
    return now_cn().replace(hour=0, minute=0, second=0, microsecond=0)


def _deposit_dedupe_key(principal_id: UUID, idempotency_key: str | None) -> str:
    """幂等键加主体命名空间：同一个客户端 key 不会串到别人或别的业务上。"""
    raw = (idempotency_key or "").strip()
    if not raw:
        return ""
    if len(raw) > 64:
        raise InvalidArgument(
            "幂等键最多 64 个字符", code="capital.idempotency_key_too_long"
        )
    return f"capital:deposit:{principal_id}:{raw}"


async def refund_archived_account(
    repo: TradingRepository,
    account: Account,
    *,
    owner_principal: UUID | None = None,
    pool: UserCapitalPool | None = None,
) -> CapitalTransferRecord | None:
    """归档回流：把账户可用现金全额退回归属用户的本金池。

    找不到归属用户（平台 agent / owner）就跳过；没有可用现金也跳过。

    **锁序**：本函数单独调用时按「池 → 账户」加锁（与 Allocate/Withdraw 一致）。
    `ArchiveAccount` 已按「advisory → 池 → 账户」预锁池时传入 `owner_principal`/
    `pool`——本函数不再在账户行之后回头取池行，否则就是「账户 → 池」反向边，
    与资金流交叉等待会死锁（PR #323 对抗评审实测 40P01）。

    **盈亏要记进池子的 `total_capital`**：`initial_capital` 记的是「这个账户还占着
    池子多少钱」，可用现金与它对不上就是这段交易赚了或亏了。只加 available 不加
    total 会让 `total - available == Σ 未归档账户 initial_capital` 这条自检不变式
    破功（退赛按市值回流，盈利是常态，见 item 373）。退回后账户不再占池子的钱，
    `initial_capital` 清零（不回填负数）。
    """
    if account.available_cash <= 0:
        return None
    if owner_principal is None:
        owner_principal = await repo.resolve_user_principal(account.principal_id)
    if owner_principal is None:
        return None

    # 固定加锁顺序：先池后账户（与 Allocate/Withdraw 一致）；已预锁则直接复用。
    if pool is None:
        # 不创建池（评审 P2-3）：单独调用时只锁「已存在」的池，没有池就跳过。
        # 默认建池会按 1,000,000 的初始本金写一行假池；归档调用方已预锁，
        # 只有测试/脚本会走到这里。
        if await repo.get_user_capital(owner_principal) is None:
            return None
        pool = await repo.get_user_capital(owner_principal, for_update=True)
        if pool is None:  # 并发删除/极端竞态：仍按无池处理
            return None
    # 锁内按列重读（绕过身份映射）：调用方（ArchiveAccount）在锁前可能读过同一账户，
    # 拿身份映射里的旧对象算退款额会把并发成交/出入金抹掉（PR #292 对抗评审 P2-2）。
    locked = await repo.get_account_for_update(account.id)
    if locked is None:
        return None
    amount = locked.available_cash
    if amount <= 0:
        return None

    locked.cash = money(locked.cash - amount)
    # 盈亏 = 退回的钱 - 这个账户还占着的本金；账户归档后不再占池子任何钱
    pnl = amount - locked.initial_capital
    locked.initial_capital = ZERO
    locked.sync_withdrawable()
    pool.available_capital = money(pool.available_capital + amount)
    pool.total_capital = money(pool.total_capital + pnl)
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
            account_id=locked.id,
            trade_date=trade_date_of(now_cn()),
            type=LedgerType.CAPITAL_OUT,
            delta_cash=money(-amount),
            delta_qty=0,
            balance_after=locked.cash,
            note="归档退回本金池",
            dedupe_key=f"capital:{transfer.id}",
        )
    )
    # 回填锁内读到的余额，供调用方（归档回执）返回归档后的账户状态
    account.cash = locked.cash
    account.initial_capital = locked.initial_capital
    account.withdrawable_cash = locked.withdrawable_cash
    return transfer


async def _account_owned_by(
    repo: TradingRepository, principal_id: UUID, account: Account
) -> bool:
    if account.principal_id == principal_id:
        return True
    return await repo.resolve_user_principal(account.principal_id) == principal_id


async def _assert_account_quota(repo: TradingRepository, principal_id: UUID) -> None:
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
    rules: AccountRules | None = None,
) -> CapitalTransferRecord:
    if rules is not None:
        account.rules = rules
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
            account_id=account.id,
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
