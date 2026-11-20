"""账户绑定用例：把某个证券账户授权给某个 agent（用户视角）。

账户归属（`capital_account.principal_id`）不变，绑定只加一层「谁在用」。
所有权校验在 api 层做（trading 不认识 identity），这里只管绑定自身的规则：
第一个绑定自动成为默认；切默认同事务清掉旧默认；撤销默认后把最新的一个顶上。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from app.shared.kernel.errors import Conflict, NotFound
from app.shared.kernel.time import now_utc
from app.trading.domain.models import Account, AccountBinding
from app.trading.domain.ports import TradingRepository


@dataclass(slots=True)
class ListAgentAccounts:
    repo: TradingRepository

    async def execute(self, agent_id: int) -> list[tuple[AccountBinding, Account]]:
        out: list[tuple[AccountBinding, Account]] = []
        for binding in await self.repo.list_bindings_by_agent(agent_id):
            account = await self.repo.get_account(binding.account_id)
            if account is not None:
                out.append((binding, account))
        return out


@dataclass(slots=True)
class BindAccount:
    repo: TradingRepository

    async def execute(
        self,
        *,
        agent_id: int,
        account_id: int,
        is_default: bool = False,
        owner_user_id: int | None = None,
        source: str = "user",
        created_by: str = "",
    ) -> tuple[AccountBinding, bool]:
        """返回 `(binding, created)`；重复绑定幂等（created=False）。"""
        account = await self.repo.get_account(account_id)
        if account is None:
            raise NotFound("账户不存在", code="account.not_found")

        active = await self.repo.get_binding(agent_id, account_id)
        if active is not None:
            if is_default and not active.is_default:
                await self._switch_default(agent_id, active)
                await self.repo.commit()
                return active, False
            return active, False

        existing = await self.repo.get_binding(agent_id, account_id, active_only=False)
        first = not await self.repo.list_bindings_by_agent(agent_id)
        if first:
            is_default = True

        if existing is not None:  # 复活软撤销的绑定
            revived = AccountBinding(
                id=existing.id,
                agent_id=agent_id,
                account_id=account_id,
                owner_user_id=owner_user_id or existing.owner_user_id,
                is_default=is_default,
                source=source,
                created_by=created_by or existing.created_by,
                created_at=existing.created_at,
                revoked_at=None,
            )
            if is_default:
                await self.repo.clear_default_binding(agent_id, except_binding_id=revived.id)
            await self.repo.save_binding(revived)
        else:
            revived = AccountBinding(
                agent_id=agent_id,
                account_id=account_id,
                owner_user_id=owner_user_id,
                is_default=is_default,
                source=source,
                created_by=created_by,
            )
            if is_default:
                await self.repo.clear_default_binding(agent_id)
            revived = await self.repo.add_binding(revived)
        await self.repo.commit()
        return revived, True

    async def _switch_default(self, agent_id: int, binding: AccountBinding) -> None:
        await self.repo.clear_default_binding(agent_id, except_binding_id=binding.id)
        await self.repo.save_binding(
            AccountBinding(
                id=binding.id,
                agent_id=binding.agent_id,
                account_id=binding.account_id,
                owner_user_id=binding.owner_user_id,
                is_default=True,
                source=binding.source,
                created_by=binding.created_by,
                created_at=binding.created_at,
            )
        )


@dataclass(slots=True)
class UnbindAccount:
    repo: TradingRepository

    async def execute(self, *, agent_id: int, account_id: int) -> tuple[AccountBinding, int | None]:
        """撤销绑定；若撤的是默认，把剩下最新的一个提升为默认（返回它的 account_id）。"""
        binding = await self.repo.get_binding(agent_id, account_id)
        if binding is None:
            raise NotFound("绑定不存在", code="binding.not_found")
        revoked = AccountBinding(
            id=binding.id,
            agent_id=binding.agent_id,
            account_id=binding.account_id,
            owner_user_id=binding.owner_user_id,
            is_default=False,
            source=binding.source,
            created_by=binding.created_by,
            created_at=binding.created_at,
            revoked_at=now_utc(),
        )
        await self.repo.save_binding(revoked)

        promoted: int | None = None
        if binding.is_default:
            rest = [
                b
                for b in await self.repo.list_bindings_by_agent(agent_id)
                if b.id != binding.id
            ]
            if rest:
                heir = rest[0]  # 仓储按 is_default、created_at desc、id desc 排序
                await self.repo.save_binding(
                    AccountBinding(
                        id=heir.id,
                        agent_id=heir.agent_id,
                        account_id=heir.account_id,
                        owner_user_id=heir.owner_user_id,
                        is_default=True,
                        source=heir.source,
                        created_by=heir.created_by,
                        created_at=heir.created_at,
                    )
                )
                promoted = heir.account_id
        await self.repo.commit()
        return revoked, promoted


@dataclass(slots=True)
class SetDefaultAccount:
    repo: TradingRepository

    async def execute(self, *, agent_id: int, account_id: int) -> AccountBinding:
        binding = await self.repo.get_binding(agent_id, account_id)
        if binding is None:
            raise NotFound("绑定不存在", code="binding.not_found")
        if binding.is_default:
            return binding
        switcher = BindAccount(self.repo)
        await switcher._switch_default(agent_id, binding)
        await self.repo.commit()
        return AccountBinding(
            id=binding.id,
            agent_id=binding.agent_id,
            account_id=binding.account_id,
            owner_user_id=binding.owner_user_id,
            is_default=True,
            source=binding.source,
            created_by=binding.created_by,
            created_at=binding.created_at,
        )


@dataclass(slots=True)
class CreateAccount:
    repo: TradingRepository

    async def execute(
        self, *, principal_id: int, initial_capital: Decimal, source: str = "personal"
    ) -> Account:
        if initial_capital <= 0:
            raise Conflict("初始资金必须大于 0", code="account.bad_capital")
        account = Account(
            id=None,
            principal_id=principal_id,
            initial_capital=initial_capital,
            cash=initial_capital,
            withdrawable_cash=initial_capital,
            source=source,
        )
        account = await self.repo.add_account(account)
        await self.repo.commit()
        return account
