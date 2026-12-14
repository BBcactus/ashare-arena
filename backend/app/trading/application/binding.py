"""账户绑定用例：把某个证券账户授权给某个 agent（用户视角）。

账户归属（`capital_account.principal_id`）不变，绑定只加一层「谁在用」。
所有权校验在 api 层做（trading 不认识 identity），这里只管绑定自身的规则：
第一个绑定自动成为默认；切默认同事务清掉旧默认；撤销默认后把最新的一个顶上。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.shared.kernel.errors import Conflict, Forbidden, NotFound
from app.shared.kernel.time import now_cn, now_utc, trade_date_of
from app.trading.application.capital import (
    announce_capital_change,
    refund_archived_account,
)
from app.trading.application.contest_gate import ensure_contest_binding_unlockable
from app.trading.domain.account_rules import build_account_rules
from app.trading.domain.models import ZERO, Account, AccountBinding, OrderStatus, money
from app.trading.domain.ports import TradingRepository


@dataclass(slots=True)
class ListAgentAccounts:
    repo: TradingRepository

    async def execute(self, agent_id: UUID) -> list[tuple[AccountBinding, Account]]:
        out: list[tuple[AccountBinding, Account]] = []
        for binding in await self.repo.list_bindings_by_agent(agent_id):
            account = await self.repo.get_account(binding.account_id)
            if account is not None:
                out.append((binding, account))
        return out


@dataclass(slots=True)
class BindAccountPlaybook:
    """给账户设/清主打法（D2）。

    `playbook_id=None` = 清除，回到「跟随 agent 主打法」。校验都在这里，
    api 层只做身份（owner / agent 绑定）判定与审计：

    - 账户必须存在且未归档；
    - 带 `agent_id` 时必须是该 agent 的活跃绑定（别人的账户按「不存在」处理，
      不泄露账户存在性）；
    - 打法必须存在；账户配了 `allowed_playbooks` 白名单时必须在白名单内
      （领域 `Account.set_playbook` 兜底，空数组 = 不限）。
    """

    repo: TradingRepository

    async def execute(
        self,
        *,
        account_id: UUID,
        playbook_id: int | None,
        agent_id: UUID | None = None,
    ) -> Account:
        # 锁内重读（roadmap #20①）：本用例只改 `playbook_id`，但 `save_account`
        # 会按调用方对象回写多列。调用方（owner/agent 路由）在同一个会话里可能已
        # 读过账户，`get_account(for_update=True)` 命中身份映射返回旧快照；锁内
        # 用列读拿最新现金，避免把并发入金/结算写回旧值。
        account = await self.repo.get_account_for_update(account_id)
        if account is None:
            raise NotFound("账户不存在", code="account.not_found")
        if (
            agent_id is not None
            and await self.repo.get_binding(agent_id, account_id) is None
        ):
            raise NotFound("账户不存在", code="account.not_found")
        if account.archived:
            raise Conflict("账户已归档，不能绑定打法", code="account.archived")
        key = (
            await self.repo.playbook_key_by_id(playbook_id)
            if playbook_id is not None
            else None
        )
        account.set_playbook(playbook_id, key=key)
        await self.repo.save_account(account)
        return account


@dataclass(slots=True)
class BindAccount:
    """把账户授权给 agent（首个**个人**账户自动成默认，重复绑定幂等）。

    比赛账户（`source='contest'`）永不设为默认：报名会自动绑比赛户，若它占默认位，
    不传 `account_id` 的下单/查询就会落到比赛户（item 376）。


    D3 起绑户前先校验**目标账户**的存量主打法（`_check_stored_playbook`）：
    账户打法优先、越白名单时不会静默回退，绑完就废户，所以在绑定这一刻拒绝。
    """

    repo: TradingRepository

    async def execute(
        self,
        *,
        agent_id: UUID,
        account_id: UUID,
        is_default: bool = False,
        owner_user_id: UUID | None = None,
        source: str = "user",
        created_by: str = "",
    ) -> tuple[AccountBinding, bool]:
        """返回 `(binding, created)`；重复绑定幂等（created=False）。"""
        account = await self.repo.get_account(account_id)
        if account is None:
            raise NotFound("账户不存在", code="account.not_found")
        if account.archived:
            raise Conflict("账户已归档，不能绑定", code="account.archived")
        if account.is_contest and is_default:
            raise Conflict(
                "比赛账户不能设为默认账户；下单/查询时显式传 account_id",
                code="account.contest_not_default",
                detail={"account_id": str(account.id), "contest_id": account.contest_id},
            )
        await self._check_stored_playbook(account)

        # 一个账户同时只能绑一个 agent：被别人占着就明确报出来（并发下还有唯一索引兜底）
        holders = await self.repo.list_bindings_by_account(account_id)
        taken_by = [b.agent_id for b in holders if b.agent_id != agent_id]
        if taken_by:
            raise Conflict(
                "该账户已绑定其他 agent，请先解绑",
                code="binding.account_taken",
                detail={"account_id": account_id, "agent_id": taken_by[0]},
            )

        active = await self.repo.get_binding(agent_id, account_id)
        if active is not None:
            if is_default and not active.is_default:
                await self._switch_default(agent_id, active)
                await self.repo.commit()
                return active, False
            return active, False

        existing = await self.repo.get_binding(agent_id, account_id, active_only=False)
        # item 376：首个绑定自动成默认只对个人账户生效；比赛账户永远不做隐式默认户。
        first = not await self.repo.list_bindings_by_agent(agent_id)
        if first and not account.is_contest:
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

    async def _check_stored_playbook(self, account: Account) -> None:
        """绑户时校验**目标账户**的存量主打法（D3）。

        账户主打法优先于 agent 主打法（D2）：存量打法越白名单时不会静默回退成
        agent 的打法，只会在下单时被 `risk.mandate.playbook` 拒掉——等于绑完就废户。
        所以绑定这一刻就报错，并说清是哪一户、哪套打法、怎么修（先清空账户打法，
        或把打法加进账户白名单）。空白名单 = 不限，直接放行。
        """
        playbook_id = account.playbook_id
        if playbook_id is None:
            return
        allowed = list(account.rules.allowed_playbooks)
        key = await self.repo.playbook_key_by_id(playbook_id)
        if key is not None and (not allowed or key in allowed):
            return
        remedy = (
            f"请先清空账户打法（PUT /api/v1/my/accounts/{account.id}/playbook "
            '{"clear": true}）'
        )
        detail = {
            "account_id": str(account.id),
            "playbook_id": playbook_id,
            "playbook": key,
            "allowed_playbooks": allowed,
        }
        if key is None:
            raise Conflict(
                f"账户 {account.id} 的存量主打法 {playbook_id} 已不存在，{remedy}后再绑定",
                code="playbook.not_found",
                detail=detail,
            )
        raise Forbidden(
            f"账户 {account.id} 的存量主打法 {key} 不在白名单内"
            f"（允许：{'、'.join(allowed)}）；{remedy}或把 {key} 加入白名单后再绑定",
            code="risk.mandate.playbook",
            detail=detail,
        )

    async def _switch_default(self, agent_id: UUID, binding: AccountBinding) -> None:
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

    async def execute(
        self,
        *,
        agent_id: UUID,
        account_id: UUID,
        by_system: bool = False,
        today: date | None = None,
    ) -> tuple[AccountBinding, int | None]:
        """撤销绑定；若撤的是默认，把剩下最新的**个人**账户提升为默认（返回它的 account_id）。

        item 378：比赛账户在赛期内与参赛 agent **强绑定**，用户/agent 通道不许解，
        `by_system=True` 才是系统动作（赛后归档、管理员处置、agent 删除），后者不做相位判断。
        `today` 由调用方传交易日，便于测试；缺省取北京时间的交易日。
        """
        binding = await self.repo.get_binding(agent_id, account_id)
        if binding is None:
            raise NotFound("绑定不存在", code="binding.not_found")
        if not by_system:
            account = await self.repo.get_account(binding.account_id)
            if account is not None:
                await ensure_contest_binding_unlockable(
                    self.repo, account, today=today or trade_date_of(now_cn())
                )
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
            heir = await self._personal_heir(rest)
            if heir is not None:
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

    async def _personal_heir(
        self, bindings: list[AccountBinding]
    ) -> AccountBinding | None:
        """撤默认后的继任者只从**个人账户**里选（item 376：比赛账户不当默认户）。"""
        for binding in bindings:
            account = await self.repo.get_account(binding.account_id)
            if account is not None and not account.is_contest:
                return binding
        return None


@dataclass(slots=True)
class SetDefaultAccount:
    repo: TradingRepository

    async def execute(self, *, agent_id: UUID, account_id: UUID) -> AccountBinding:
        binding = await self.repo.get_binding(agent_id, account_id)
        if binding is None:
            raise NotFound("绑定不存在", code="binding.not_found")
        account = await self.repo.get_account(account_id)
        if account is not None and account.is_contest:
            raise Conflict(
                "比赛账户不能设为默认账户；下单/查询时显式传 account_id",
                code="account.contest_not_default",
                detail={"account_id": str(account.id), "contest_id": account.contest_id},
            )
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

    MAX_NAME = 32

    async def execute(
        self,
        *,
        principal_id: UUID,
        initial_capital: Decimal,
        source: str = "personal",
        name: str = "",
        rules_spec: Mapping[str, Any] | None = None,
        role_template: Mapping[str, Any] | None = None,
    ) -> Account:
        """管理员手工建户。规则同样走「显式 > 角色模板 > 缺省」（item 275 S3）。"""
        if initial_capital <= 0:
            raise Conflict("初始资金必须大于 0", code="account.bad_capital")
        clean_name = (name or "").strip()
        if len(clean_name) > self.MAX_NAME:
            raise Conflict(
                f"账户名不能超过 {self.MAX_NAME} 个字", code="account.bad_name"
            )
        account = Account(
            id=None,
            principal_id=principal_id,
            initial_capital=initial_capital,
            cash=initial_capital,
            withdrawable_cash=initial_capital,
            source=source,
            name=clean_name,
            rules=build_account_rules(explicit=rules_spec, template=role_template),
        )
        account = await self.repo.add_account(account)
        await self.repo.commit()
        return account


@dataclass(slots=True)
class RenameAccount:
    repo: TradingRepository

    MAX_NAME = 32

    async def execute(self, *, account_id: UUID, name: str) -> Account:
        # 改名只该改名字（roadmap #20①）：锁内重读列值，`save_account` 才不会把
        # 锁前快照里的现金/冻结/归档状态写回，覆盖并发入金或撮合结算。
        account = await self.repo.get_account_for_update(account_id)
        if account is None:
            raise NotFound("账户不存在", code="account.not_found")
        clean_name = (name or "").strip()
        if not clean_name:
            raise Conflict("账户名不能为空", code="account.bad_name")
        if len(clean_name) > self.MAX_NAME:
            raise Conflict(
                f"账户名不能超过 {self.MAX_NAME} 个字", code="account.bad_name"
            )
        account.name = clean_name
        # save_account 只在 name 非空时写，这里已保证非空
        await self.repo.save_account(account)
        await self.repo.commit()
        return account


@dataclass(slots=True)
class ArchiveOutcome:
    """归档结果：账户本体 + 退回本金池的金额（0 = 没有可退的钱）。"""

    account: Account
    refunded: Decimal


@dataclass(slots=True)
class ArchiveAccount:
    """归档账户：撤掉所有在用绑定，账户退出下单解析与汇总，历史记录全保留。"""

    repo: TradingRepository

    async def execute(self, *, account_id: UUID) -> Account:
        return (await self.archive(account_id=account_id)).account

    async def archive(self, *, account_id: UUID) -> ArchiveOutcome:
        account = await self.repo.get_account(account_id)
        if account is None:
            raise NotFound("账户不存在", code="account.not_found")
        if account.archived:
            return ArchiveOutcome(account=account, refunded=Decimal(0))
        # 与 place_order / matcher 同序（PR #292 对抗评审 P2-2）：先拿账户咨询锁，
        # 再把「闸门检查 + 退款读额 + 归档写」全部放在同一把锁内。不锁的话，闸门
        # 查询（list_positions/list_orders）通过后并发下单/成交仍能提交，归档随后
        # 按锁前读到的陈旧整行回写，会把成交扣款抹掉、把刚冻结的保证金一起退走
        # （净造钱）。try 失败按账户忙碌处理，与下单/撮合同一口径。
        if not await self.repo.try_lock_account(account_id):
            raise Conflict(
                "账户正在记账（撮合结算中），请稍后重试", code="account.busy"
            )
        # 固定加锁顺序：advisory → 本金池 → 账户行（与 Allocate/Withdraw 的
        # 「池 → 账户」一致）。归档退款要在锁住账户行之后动池；若此时才去取池行，
        # 就与资金流的「池 → 账户」构成 ABBA（PR #323 对抗评真实测 40P01）。
        # principal 解析是只读；归档是冷路径，多锁一次池行换取单一偏序。
        owner_principal = await self.repo.resolve_user_principal(account.principal_id)
        pool = None
        if owner_principal is not None:
            # 池已存在才锁；不存在**不创建也不锁**（评审 P2-3）：归档是冷路径，
            # 凭空建池会按默认本金落一行 1,000,000 的假池（零现金账户归档实测），
            # 还把「账户 → 池」反向边加回来。正常资金流开出的账户一定有池。
            pool = await self.repo.get_user_capital(owner_principal, for_update=True)
        # 锁内重读账户列值（绕过身份映射）：闸门与退款都必须基于库里的现金/冻结，
        # 不能用锁前读到的对象——它可能早于锁等待期间提交的成交/出入金。
        account = await self.repo.get_account_for_update(account_id)
        if account is None:
            raise NotFound("账户不存在", code="account.not_found")
        if account.archived:
            # 等锁期间另一个归档先提交了：幂等返回，不重复退款（此时可用现金已为 0）
            return ArchiveOutcome(account=account, refunded=Decimal(0))
        # 前置闸门（item 88 P1-5）：`refund_archived_account` 只退可用现金，持仓市值
        # 和在途冻结会留在归档账户里再也出不来；残留委托还会被 matcher 继续撮合。
        # 管理员归档与 owner 自助归档共用这一道闸，不允许绕过。检查在咨询锁内，
        # 并发下单/成交拿不到锁，闸门看到的就是归档这一刻的确定状态。
        positions = await self.repo.list_positions(account_id)
        open_orders = await self.repo.list_orders(
            account_id,
            statuses=[OrderStatus.SUBMITTED, OrderStatus.PARTIAL],
            limit=1,
        )
        if positions or open_orders:
            raise Conflict(
                "账户还有持仓或未成交委托，请先平仓、撤单后再归档",
                code="account.has_open_exposure",
                detail={
                    "positions": len(positions),
                    "open_orders": len(open_orders),
                },
            )
        for binding in await self.repo.list_bindings_by_account(account_id):
            await self.repo.save_binding(
                AccountBinding(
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
            )
        # 无池但仍有可用现金（历史/手工账户）时，退款前补一行「零新增本金」的池。
        # 播种额是**该用户 principal 名下全部未归档账户的 Σ initial_capital**（含
        # 当前账户、含其 agent 名下的账户），不是只按当前账户——同一 principal 还有
        # 其它无池账户时，只播当前账户的 ic 会让后续归档按盈亏扣减后
        # `total - available` 与 Σ ic 越差越远（实测 total=-3900 / available=1100）。
        # 口径与 `selfcheck.capital_pool` 一致：归属按 owner_user_id → user_account
        # 映射；比赛账户也计入（自检的 expected_used 不区分 source），平台账户无
        # 归属用户、不走这条分支。available 固定 0，退款再按当前账户盈亏并回，
        # 绝不走 `EnsureUserCapital` 的默认 1,000,000。
        # 必须在写 `archived_at` **之前**求和，否则当前账户会被排除在 Σ 之外。
        # 锁序例外：此处已持 advisory + 账户行，插入池行是「账户 → 池」；但只有池
        # 不存在才会走到，且 archived 账户的全部写路径已被同一把 advisory 串行化，
        # 不会与资金流的「池 → 账户」交叉等待。
        if pool is None and owner_principal is not None and account.available_cash > 0:
            seeded = await self.repo.sum_unarchived_initial_capital(owner_principal)
            await self.repo.ensure_user_capital(
                owner_principal,
                total=money(seeded),
                available=ZERO,
            )
            pool = await self.repo.get_user_capital(owner_principal, for_update=True)
        # 归档写只动 archived_at 一列：整行 `save_account` 会把并发改过的
        # cash/frozen_cash 按旧值写回（同一把锁内虽已串行，但定向写让「归档只改
        # 归档状态」这件事在代码上显式，不会顺手覆盖资金列）。
        account.archived_at = now_utc()
        await self.repo.update_account_archived_at(account_id, account.archived_at)
        # 销户即退钱：可用现金全额退回用户本金池（找不到归属用户则跳过）。
        # 池行已在上方按「池 → 账户」预锁（无池时刚补了一行零新增本金的池）。
        transfer = None
        if pool is not None:
            transfer = await refund_archived_account(
                self.repo, account, owner_principal=owner_principal, pool=pool
            )
        # 归档是 agent 必须知道的事（§5.8.4：不要再用它下单）；无归属用户
        # （平台 agent / owner）时不退款，现金留在归档账户里。
        await announce_capital_change(
            self.repo, account, kind="account_archived", amount=None, reason="账户已归档"
        )
        await self.repo.commit()
        return ArchiveOutcome(
            account=account,
            refunded=transfer.amount if transfer is not None else Decimal(0),
        )


@dataclass(slots=True)
class RestoreAccount:
    """取消归档（误操作的救回路径）：不自动恢复旧绑定，agent 要重新绑。"""

    repo: TradingRepository

    async def execute(self, *, account_id: UUID) -> Account:
        # 恢复同样只该清 `archived_at`（roadmap #20①）：锁内列读保证 `save_account`
        # 不会用锁前的现金/冻结覆盖并发入金或结算。
        account = await self.repo.get_account_for_update(account_id)
        if account is None:
            raise NotFound("账户不存在", code="account.not_found")
        if not account.archived:
            return account
        account.archived_at = None
        await self.repo.save_account(account)
        await self.repo.commit()
        return account


@dataclass(slots=True)
class DeleteAccount:
    """物理删除账户。有交易/委托/流水/持仓记录的一律拒删，只能用归档（用户定）。"""

    repo: TradingRepository

    async def execute(self, *, account_id: UUID) -> dict[str, int]:
        account = await self.repo.get_account(account_id)
        if account is None:
            raise NotFound("账户不存在", code="account.not_found")
        counts = await self.repo.count_account_activity(account_id)
        if counts.get("total", 0) > 0:
            raise Conflict(
                "账户有交易记录，只能归档不能删除",
                code="account.has_records",
                detail=counts,
            )
        await self.repo.delete_bindings_by_account(account_id)
        await self.repo.delete_account(account_id)
        await self.repo.commit()
        return counts


@dataclass(slots=True)
class ArchivePersonalAccount:
    """owner 自助归档：比赛账户先拒，其余交给 `ArchiveAccount`（含敞口闸门）。

    与管理员 `ArchiveAccount` 的差别只有比赛闸门，不动资金口径：

    - **比赛账户一律拒绝**（`account.contest_locked`）：比赛还没结束就把本金抽走会
      让榜单与结算对不上，赛后由 `release_contest_account` 统一归档；
    - **有持仓 / 在途委托一律拒绝**（`account.has_open_exposure`）：这道闸门已收进
      `ArchiveAccount.archive`，管理员归档走同一条路径（item 88 P1-5）；
    - 已归档直接返回（幂等），不重复退款（第二次可用现金已为 0）。
    """

    repo: TradingRepository

    async def execute(self, *, account_id: UUID) -> ArchiveOutcome:
        account = await self.repo.get_account(account_id)
        if account is None:
            raise NotFound("账户不存在", code="account.not_found")
        if account.is_contest:
            raise Conflict(
                "比赛账户不能在赛期内归档，赛后由系统统一处理",
                code="account.contest_locked",
                detail={"contest_id": str(account.contest_id)},
            )
        return await ArchiveAccount(self.repo).archive(account_id=account_id)


@dataclass(slots=True)
class DeletePersonalAccount:
    """owner 自助物理删除：只删「已归档 + 无流水 + 无持仓 + 无在途委托」的空账户。

    有交易/资金流水的账户删掉就丢了审计与对账依据，只能归档（用户 2026-12-01 口径）。
    """

    repo: TradingRepository

    async def execute(self, *, account_id: UUID) -> dict[str, int]:
        account = await self.repo.get_account(account_id)
        if account is None:
            raise NotFound("账户不存在", code="account.not_found")
        if account.is_contest:
            raise Conflict(
                "比赛账户不能在赛期内删除，赛后由系统统一处理",
                code="account.contest_locked",
                detail={"contest_id": str(account.contest_id)},
            )
        if not account.archived:
            raise Conflict(
                "账户要先归档（归档会把可用现金退回本金池）才能删除",
                code="account.not_archived",
            )
        if account.available_cash > 0:
            # 归档本该把钱退干净；还有余额说明找不到归属用户，删了钱就丢了
            raise Conflict(
                "账户还有未退回本金池的资金，不能删除",
                code="account.has_balance",
                detail={"available_cash": str(account.available_cash)},
            )
        counts = await self.repo.count_account_activity(account_id)
        if counts.get("total", 0) > 0:
            raise Conflict(
                "账户有交易或资金流水，只能归档不能删除",
                code="account.has_records",
                detail=counts,
            )
        # 绑定行外键 RESTRICT：归档已撤销绑定，但历史行还在，删账户要一起清掉
        await self.repo.delete_bindings_by_account(account_id)
        await self.repo.delete_account(account_id)
        await self.repo.commit()
        return counts
