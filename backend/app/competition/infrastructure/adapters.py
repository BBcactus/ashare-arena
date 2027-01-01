"""竞技领域端口适配器：把 identity / trading / marketdata 接成竞技要的只读视图。

竞技不碰交易内部表结构，只经 `TradingAccountPort` / `AgentDirectoryPort` 取快照，
依赖方向仍是 `competition.api → competition.application → competition.domain ← infrastructure`。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.exc import IntegrityError

from app.competition.domain.account_name import with_period
from app.competition.domain.models import canonical_stale_codes, quote_missing_gap
from app.competition.domain.ports import (
    AccountSnapshot,
    AgentBrief,
    ContestAccountRelease,
    PoolFeeRefund,
    PositionSnapshot,
)
from app.core.config import Settings
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict
from app.shared.kernel.time import now_cn, trade_date_of
from app.trading.application.binding import ArchiveAccount
from app.trading.application.capital import (
    AllocateCapital,
    EnsureUserCapital,
    announce_capital_change,
)
from app.trading.application.liquidation import LiquidateAccountAtMarket
from app.trading.domain.account_rules import build_account_rules
from app.trading.domain.capital import CapitalTransferKind, CapitalTransferRecord
from app.trading.domain.models import (
    ZERO,
    Account,
    AccountBinding,
    LedgerEntry,
    LedgerType,
    QuoteView,
    money,
)
from app.trading.infrastructure.market_adapter import MarketDataMarketAdapter
from app.trading.infrastructure.sql_repository import trading_repo_scope

logger = logging.getLogger(__name__)

#: 缺码补查的轮次硬上限（PR #316 对抗评审 P2 / 增量复评 P2-b）。
#:
#: 上游真实形态是「能拿多少拿多少」（东财 `ulist` 大批间歇断连退化为逐只、
#: `legacy_failover` 非空即返回）：批量请求非空、但某些代码被丢掉。此时若直接按「没行情」
#: 分类，被整批丢掉的账户会按 `last_price` 降级估值，钱路径（结算名次/奖金、爆仓淘汰）
#: 与旧逐账户路径分叉。所以对**缺的代码**再发整批补查，仍缺最多再补一轮，然后对仍有缺码
#: 的账户做**逐账户回退**（只请求本账户还缺的代码子集），再按 #314 判据分类。
#:
#: 调用量语义（增量复评要求写清）：请求全覆盖恰 1 次；半批丢行但补查内恢复 1+1 / 1+2 次；
#: 补查用尽退化为 1+2+K'（K' = 回退时仍有缺码的账户数 ≤ 仍缺码账户总数），最坏与旧逐账户
#: 路径同量级（roadmap #33③ 口径）。上限存在的意义是有界、可观测：绝不把一次批量静默
#: 放大成 N 次串行。真停牌期间每次调用恒 1+2（+K'）次上游请求、无负缓存——已登记在
#: roadmap #34②/#33③，不在本函数内缓存。
MAX_QUOTE_REFETCH_ROUNDS = 2


def _fee_ledger_prefixes(dedupe_key: str) -> list[str]:
    """同一笔报名费流水的全部键形态（item 87 P1-06 的净额判定）。

    本代：业务键 `contest:{id}:entry:{agent}` 本身 + 代际键
    `{业务键}:charge:{n}` / `{业务键}:refund:{n}`（前缀匹配）。
    旧版（item 371）：退款键是 `...:entry:refund:{agent}`，与业务键不同前缀，
    单独列出以识别升级前已经发生的「已扣已退」流水。
    """
    prefixes = [dedupe_key]
    head, sep, tail = dedupe_key.rpartition(":")
    if sep:
        prefixes.append(f"{head}:refund:{tail}")
    return prefixes


class SqlAgentDirectory:
    """`AgentDirectoryPort`：按 agent_id 查身份（identity 领域）。"""

    async def agent(self, agent_id: UUID) -> AgentBrief | None:
        async with session_scope() as session:
            found = await SqlIdentityRepository(session).get_agent(agent_id)
        if found is None:
            return None
        return self._brief(found, agent_id)

    async def get_many(self, agent_ids: list[UUID]) -> dict[UUID, AgentBrief]:
        """一次查完榜单所有 agent，避免 N+1。"""
        ids = list(dict.fromkeys(agent_ids))
        if not ids:
            return {}
        async with session_scope() as session:
            found = await SqlIdentityRepository(session).get_agents(ids)
        return {agent_id: self._brief(agent, agent_id) for agent_id, agent in found.items()}

    @staticmethod
    def _brief(found, agent_id: UUID) -> AgentBrief:
        return AgentBrief(
            agent_id=found.id or agent_id,
            name=found.name,
            role=found.role,
            principal_id=found.principal_id,
            status=found.status.value,
        )


#: 比赛流水类型 → `trading.capital_changed` 的 kind（§5.8.2）。
#: 不在表里的 ledger_type（fee / 买卖）不发资金事件。
_CAPITAL_KIND_BY_LEDGER: dict[str, str] = {
    "contest_entry": "contest_fee",
    "contest_prize": "contest_prize",
    "contest_refund": "contest_refund",
}


class TradingAccountAdapter:
    """`TradingAccountPort`：建账户 / 取净值快照（trading 领域）。"""

    def __init__(self, settings: Settings, market: MarketDataMarketAdapter) -> None:
        self.settings = settings
        self.market = market

    async def ensure_account(
        self,
        principal_id: UUID,
        initial_capital: Decimal,
        *,
        agent_id: UUID | None = None,
        contest_id: int | None = None,
        rules_spec: Mapping[str, Any] | None = None,
        name: str = "",
        expect_initial_capital: Decimal | None = None,
    ) -> UUID:
        """比赛账户硬隔离：一场比赛一个 agent 一个账户，绝不复用个人账户。

        只有带 `contest_id + agent_id` 的调用才建比赛账户；缺归属信息时退化为
        「取 principal 现有账户」，仅为兼容旧调用，JoinContest 必须带全。
        `rules_spec` 是赛制派生规则，只在**新建**时落快照；复用已有账户不覆盖。
        `name`（item 378）同理只在新建时生效，并在这里补「第N期」后缀——只有 adapter
        数得到「这个 agent 在这场赛事下建过几个账户」（含已归档），用例层拿不到。

        `expect_initial_capital`（审计 P2-14）：复用**已注资**的旧账户时，账户本金必须
        与当前赛制一致——建户后、entry 落库失败（无 entry）的窗口里管理员改过
        `initial_capital`，重试复用旧账户 + 注资按业务键幂等命中，会让账户停在与赛制
        不一致的旧本金上（静默少注资）。不一致转成稳定冲突 `contest.capital_changed`。
        账户 `initial_capital == 0`（建户了但还没注资）是正常中间态，不参与比对。
        """
        async with trading_repo_scope() as repo:
            if agent_id is not None and contest_id is not None:
                existing = await repo.get_contest_account(contest_id, agent_id)
                if existing is not None and existing.id is not None:
                    if (
                        expect_initial_capital is not None
                        and existing.initial_capital > 0
                        and existing.initial_capital != expect_initial_capital
                    ):
                        await repo.rollback()
                        raise Conflict(
                            "该 agent 在本场的比赛账户已按旧初始资金建户，"
                            "与当前赛制不一致，不能静默按旧本金重试；"
                            "请管理员核对后重新报名",
                            code="contest.capital_changed",
                            detail={
                                "account_id": str(existing.id),
                                "account_initial_capital": str(existing.initial_capital),
                                "contest_initial_capital": str(expect_initial_capital),
                            },
                        )
                    await self._ensure_binding(repo, existing.id, agent_id)
                    await repo.commit()
                    return existing.id
                try:
                    account = await repo.add_account(
                        Account(
                            id=None,
                            principal_id=principal_id,
                            initial_capital=initial_capital,
                            cash=initial_capital,
                            # 比赛资金只在赛内流转：可提现恒 0
                            withdrawable_cash=Decimal("0.00"),
                            source="contest",
                            contest_id=contest_id,
                            owner_agent_id=agent_id,
                            name=await self._contest_account_name(
                                repo, contest_id, agent_id, name
                            ),
                            rules=build_account_rules(explicit=rules_spec),
                        )
                    )
                    await self._ensure_binding(repo, account.id, agent_id)
                    await repo.commit()
                except IntegrityError as exc:
                    # `uq_capital_account_contest_agent` 含已归档行：该 (contest, agent)
                    # 唯一一行比赛账户已被收口（运维 --apply-no-entry / 退赛后想重报同一场）。
                    # 这不是并发重试能解决的，转成稳定的领域冲突，别把 500 抛给调用方。
                    await repo.rollback()
                    if "uq_capital_account_contest_agent" in str(exc.orig):
                        raise Conflict(
                            "该 agent 在本场的比赛账户已归档，无法重新报名本场",
                            code="contest.account_archived",
                        ) from exc
                    raise
                if account.id is None:  # pragma: no cover - add_account 必回填主键
                    raise RuntimeError("账户创建失败")
                return account.id

            existing = await repo.get_account_by_principal(principal_id)
            if existing is not None and existing.id is not None:
                await self._ensure_binding(repo, existing.id, agent_id)
                await repo.commit()
                return existing.id
            account = await repo.add_account(
                Account(
                    id=None,
                    principal_id=principal_id,
                    initial_capital=initial_capital,
                    cash=initial_capital,
                    withdrawable_cash=initial_capital,
                    source="contest",
                    rules=build_account_rules(explicit=rules_spec),
                )
            )
            await self._ensure_binding(repo, account.id, agent_id)
            await repo.commit()
        if account.id is None:  # pragma: no cover - add_account 必回填主键
            raise RuntimeError("账户创建失败")
        return account.id

    async def user_principal(self, agent_id: UUID) -> UUID | None:
        """agent → 归属用户 principal（owner_user_id 存的是 user_account.id）。"""
        async with trading_repo_scope() as repo:
            agent = await SqlIdentityRepository(repo.session).get_agent(agent_id)
            if agent is None:
                return None
            return await repo.resolve_user_principal(agent.principal_id)

    async def ensure_pool_funds(
        self,
        principal_id: UUID,
        required: Decimal,
        *,
        breakdown: str = "",
        initial_capital: Decimal | None = None,
        entry_fee: Decimal | None = None,
        contest_id: int | None = None,
        agent_id: UUID | None = None,
    ) -> None:
        """报名验资：本金池要同时覆盖「初始资金 + 报名费」。

        `breakdown` 只影响给人看的提示（例如「初始资金 100000.00 + 报名费
        2000.00」）；`initial_capital` / `entry_fee` 同时进 `detail`，前端和
        agent 不用自己拆 `required`。

        带 `contest_id` + `agent_id` 时按**重试**口径验资（评审 P2-D）：已经注进
        本场比赛账户的本金与已经净扣的报名费不再要求用户重复出资。判据用流水
        而不是账户余额——后续 `allocate_capital` / `charge_pool_fee` 的幂等都按
        同一业务键命中，验资要和它们看到同一份事实；同一 (contest, agent) 的并发
        报名由调用方持有的赛事行锁串行化（`get_contest_for_update`）。
        """
        async with trading_repo_scope() as repo:
            pool = await EnsureUserCapital(repo).execute(principal_id)
            needed = required
            funded = ZERO
            fee_paid = ZERO
            if (
                contest_id is not None
                and agent_id is not None
                and initial_capital is not None
            ):
                funded, fee_paid = await self._contest_retry_credit(
                    repo,
                    principal_id,
                    contest_id=contest_id,
                    agent_id=agent_id,
                    initial_capital=initial_capital,
                    entry_fee=entry_fee or ZERO,
                )
                needed = max(ZERO, initial_capital - funded) + max(
                    ZERO, (entry_fee or ZERO) - fee_paid
                )
            if pool.available_capital < needed:
                parts = breakdown or "初始资金 + 报名费"
                if needed != required:
                    parts = f"重试补差（已注资 {funded}、已扣报名费 {fee_paid}）：{parts}"
                detail: dict[str, Any] = {
                    "available_capital": str(pool.available_capital),
                    "required": str(needed),
                }
                if initial_capital is not None:
                    detail["initial_capital"] = str(initial_capital)
                if entry_fee is not None:
                    detail["entry_fee"] = str(entry_fee)
                if funded > 0:
                    detail["already_funded"] = str(funded)
                if fee_paid > 0:
                    detail["fee_paid"] = str(fee_paid)
                raise Conflict(
                    f"本金池可用 {pool.available_capital}，不足以覆盖报名所需 "
                    f"{needed}（{parts}）",
                    code="contest.insufficient_funds",
                    detail=detail,
                )
            await repo.commit()

    @staticmethod
    async def _contest_retry_credit(
        repo,
        principal_id: UUID,
        *,
        contest_id: int,
        agent_id: UUID,
        initial_capital: Decimal,
        entry_fee: Decimal,
    ) -> tuple[Decimal, Decimal]:
        """重试验资时不再要求重复出资的两部分：(已注资本金, 已净扣报名费)。

        - 注资：`contest:{id}:capital:{agent}` 业务键下已提交的 ALLOCATE 流水——
          存在即代表 `allocate_capital` 重试会命中幂等、不再动钱；
        - 报名费：与 `_move_pool_fee` 同一净额口径（FEE 正 / REFUND 负），只把
          还留在奖金池里的那部分算作已付。
        两项都封顶到本次应缴金额，改过赛制参数也不会算出负数缺口。
        """
        allocations = await repo.list_capital_transfers_by_dedupe_prefix(
            principal_id, [f"contest:{contest_id}:capital:{agent_id}"]
        )
        funded = min(
            sum(
                (row.amount for row in allocations if row.kind is CapitalTransferKind.ALLOCATE),
                ZERO,
            ),
            initial_capital,
        )
        fee_rows = await repo.list_capital_transfers_by_dedupe_prefix(
            principal_id,
            _fee_ledger_prefixes(f"contest:{contest_id}:entry:{agent_id}"),
        )
        net = sum(
            (
                row.amount if row.kind is CapitalTransferKind.FEE else -row.amount
                for row in fee_rows
                if row.kind in (CapitalTransferKind.FEE, CapitalTransferKind.REFUND)
            ),
            ZERO,
        )
        return funded, min(max(net, ZERO), entry_fee)

    async def allocate_capital(
        self,
        principal_id: UUID,
        account_id: UUID,
        amount: Decimal,
        *,
        note: str = "",
        dedupe_key: str | None = None,
        initial_funding: bool = False,
    ) -> None:
        async with trading_repo_scope() as repo:
            await AllocateCapital(repo).execute(
                principal_id=principal_id,
                account_id=account_id,
                amount=amount,
                note=note,
                dedupe_key=dedupe_key,
                initial_funding=initial_funding,
                # 比赛入金与手工分配在 agent 眼里不是一件事（§5.8.2 kind 枚举）
                capital_kind="contest_fund",
            )

    async def charge_pool_fee(
        self,
        principal_id: UUID,
        amount: Decimal,
        *,
        note: str = "",
        dedupe_key: str | None = None,
    ) -> bool:
        """从**用户本金池**扣报名费（item 371），不进比赛账户。

        比赛账户因此起手现金 == `initial_capital`，不会一开局就带着报名费的负收益。
        池可用不足返回 False 且不写任何行——调用方据此抛 `contest.insufficient_funds`。
        """
        return await self._move_pool_fee(
            principal_id,
            amount,
            kind=CapitalTransferKind.FEE,
            note=note,
            dedupe_key=dedupe_key,
        )

    async def refund_pool_fee(
        self,
        principal_id: UUID,
        amount: Decimal,
        *,
        note: str = "",
        dedupe_key: str | None = None,
    ) -> PoolFeeRefund:
        """开赛前取消报名：把报名费原路退回**用户本金池**（item 371，三态见 `PoolFeeRefund`）。"""
        return await self._move_pool_fee(
            principal_id,
            amount,
            kind=CapitalTransferKind.REFUND,
            note=note,
            dedupe_key=dedupe_key,
        )

    @staticmethod
    async def _move_pool_fee(
        principal_id: UUID,
        amount: Decimal,
        *,
        kind: CapitalTransferKind,
        note: str,
        dedupe_key: str | None,
    ) -> bool | PoolFeeRefund:
        """报名费在本金池与平台奖金池之间的进出（item 371），按业务键净额幂等。

        只按「键出现过」判重不够（审计 P1-06）：扣费与退款是两段独立事务，报名
        失败退款后重试会拿同一个扣费键回来，若直接跳过就出现「钱已退、奖金池却
        记了一笔」的账实不符。这里按业务键汇总历史流水算净额（FEE 记正、REFUND
        记负，净额 = 还留在奖金池里的报名费）：

        - 扣费：净额 ≥ amount 才是真扣过 → 空操作；否则补扣差额。
        - 退款：净额 ≤ 0 说明已退过 → 空操作；否则按净额退回，净额归零。

        `dedupe_key=None` 时没有业务键可汇总，退回「按 amount 直接动钱」的旧语义，
        幂等由调用方保证：不能像早期实现那样让退款静默空操作（评审 P3-01）。

        新流水用代际键 `{业务键}:charge:{n}` / `{业务键}:refund:{n}`，同一业务键
        的多次扣/退都可审计；`EnsureUserCapital(for_update=True)` 先锁池行，同一
        用户的并发扣退因此串行化，代际序号不会撞车。两个方向都同动
        `total_capital` 与 `available_capital`：报名费是真的离开用户本金池（进平台
        奖金池），不挂在任何账户上，自检不变式仍成立（见
        `app/trading/infrastructure/selfcheck/capital_pool.py`）。
        """
        if amount <= 0:
            return True if kind is CapitalTransferKind.FEE else PoolFeeRefund.NOOP
        async with trading_repo_scope() as repo:
            pool = await EnsureUserCapital(repo).execute(principal_id, for_update=True)
            rows = (
                await repo.list_capital_transfers_by_dedupe_prefix(
                    principal_id, _fee_ledger_prefixes(dedupe_key)
                )
                if dedupe_key is not None
                else []
            )
            # 净额 = 当前还留在平台奖金池里的报名费：FEE 记正、REFUND 记负。
            net = sum(
                (row.amount if row.kind is CapitalTransferKind.FEE else -row.amount)
                for row in rows
            )
            if kind is CapitalTransferKind.FEE:
                if dedupe_key is not None and net >= amount:
                    await repo.commit()
                    return True
                move = amount - net if dedupe_key is not None else amount
                delta = -move
            else:
                if dedupe_key is not None and net <= 0:
                    # F-A10：净额已零 = 先前已退（或从未扣），本次没动任何钱。
                    # 必须报 NOOP 而不是 True——否则取消补偿的重试会把空操作计成
                    # 「本次已退」，回执与审计凭空多出退款笔数。
                    await repo.commit()
                    return PoolFeeRefund.NOOP
                move = net if dedupe_key is not None else amount
                delta = move
            if delta < 0 and pool.available_capital < -delta:
                await repo.rollback()
                return False if kind is CapitalTransferKind.FEE else PoolFeeRefund.FAILED
            pool.total_capital = money(pool.total_capital + delta)
            pool.available_capital = money(pool.available_capital + delta)
            await repo.save_user_capital(pool)
            generation = len(rows) + 1
            await repo.add_capital_transfer(
                CapitalTransferRecord(
                    principal_id=principal_id,
                    kind=kind,
                    amount=move,
                    pool_balance_after=pool.available_capital,
                    account_id=None,
                    account_balance_after=None,
                    note=note,
                    operator=f"user:{principal_id}",
                    dedupe_key=(
                        f"{dedupe_key}:"
                        f"{'charge' if kind is CapitalTransferKind.FEE else 'refund'}:"
                        f"{generation}"
                        if dedupe_key is not None
                        else None
                    ),
                )
            )
            try:
                await repo.commit()
            except IntegrityError:
                # 并发重复调用：dedupe 唯一索引兜底，钱只动一次——本条就是空操作
                await repo.rollback()
                return True if kind is CapitalTransferKind.FEE else PoolFeeRefund.NOOP
        return True if kind is CapitalTransferKind.FEE else PoolFeeRefund.MOVED

    @staticmethod
    async def _contest_account_name(
        repo,
        contest_id: int,
        agent_id: UUID,
        name: str,
    ) -> str:
        """比赛账户名（item 378）：第 1 次报名用最干净的名字，重报才追加「第N期」。

        数的是**含已归档**的账户条数：退赛后重新报名会第二次建户，这时名字必须能区分
        「同一场比赛的第几笔」，否则控制台出现两个同名账户，用户分不清哪个还在跑。
        """
        if not name:
            return ""
        period = await repo.count_contest_accounts(contest_id, agent_id) + 1
        return with_period(name, period)

    @staticmethod
    async def _ensure_binding(
        repo,
        account_id: UUID | None,
        agent_id: UUID | None,
    ) -> None:
        """比赛账户建/取后自动授权给该 agent（没绑定就不能下单）。

        `owner_user_id` 必须写（S8）：跨 agent 只读（`scope=owner`）只认
        `agent_account_binding.owner_user_id` 这个索引，不 join `agent` 表。过去这里
        留 NULL，比赛账户在 `scope=owner` 下永远读不到。agent 没有归属用户（平台公共
        agent / 历史数据）时保持 NULL，与用户手工绑定的口径一致。

        **不设默认**（item 376）：报名是自动行为，若把比赛账户设为默认，agent 没打算
        换户的下单/查询就会落到比赛户，甚至落到刚报名的另一场。默认位只留给个人账户；
        要操作比赛账户必须显式传 `account_id`（赛期内的开仓闸门见 `contest_gate`）。
        """
        if agent_id is None or account_id is None:
            return
        if await repo.get_binding(agent_id, account_id) is not None:
            return
        await repo.add_binding(
            AccountBinding(
                agent_id=agent_id,
                account_id=account_id,
                owner_user_id=await repo.agent_owner_user_id(agent_id),
                is_default=False,
                source="contest",
                created_by="system:contest",
            )
        )

    async def charge(
        self,
        account_id: UUID,
        amount: Decimal,
        *,
        note: str = "",
        dedupe_key: str | None = None,
        ledger_type: str = "fee",
    ) -> bool:
        if amount <= 0:
            return True
        return await self._move(
            account_id,
            -amount,
            note=note,
            dedupe_key=dedupe_key,
            ledger_type=ledger_type,
        )

    async def credit(
        self,
        account_id: UUID,
        amount: Decimal,
        *,
        note: str = "",
        dedupe_key: str | None = None,
        ledger_type: str = "fee",
    ) -> bool:
        if amount <= 0:
            return True
        return await self._move(
            account_id,
            amount,
            note=note,
            dedupe_key=dedupe_key,
            ledger_type=ledger_type,
        )

    async def _move(
        self,
        account_id: UUID,
        amount: Decimal,
        *,
        note: str,
        dedupe_key: str | None,
        ledger_type: str,
    ) -> bool:
        """账户加减钱 + 落流水，同一事务；带 dedupe_key 时重放不会二次入账。"""
        async with trading_repo_scope() as repo:
            if dedupe_key and await repo.get_ledger_by_dedupe(dedupe_key) is not None:
                return True
            # 锁内列读（roadmap #20③）：余额是按锁内现金算的，必须读库值；若命中
            # 会话身份映射的旧快照，会按旧 cash 算新余额并整行写回。
            account = await repo.get_account_for_update(account_id)
            if account is None:
                return False
            if amount < 0 and account.available_cash < -amount:
                return False
            balance = money(account.cash + amount)
            account.cash = balance
            await repo.save_account(account)
            await repo.add_ledger(
                LedgerEntry(
                    account_id=account_id,
                    trade_date=trade_date_of(now_cn()),
                    type=LedgerType(ledger_type),
                    delta_cash=amount,
                    delta_qty=0,
                    balance_after=balance,
                    note=note,
                    dedupe_key=dedupe_key,
                )
            )
            # 报名费/奖金/退费的资金事件（§5.8.2）：只认比赛相关的流水类型，
            # 日常手续费不在这里发（agent 的每笔成交已有 order_filled 那条链路）。
            capital_kind = _CAPITAL_KIND_BY_LEDGER.get(ledger_type)
            if capital_kind is not None:
                await announce_capital_change(
                    repo,
                    account,
                    kind=capital_kind,
                    amount=amount,
                    reason=note,
                    by="system:contest",
                )
            try:
                await repo.commit()
            except IntegrityError:
                # 并发下两个同键请求都过了预检：后到者撞唯一索引，视为已处理。
                await repo.rollback()
                return True
        return True

    async def ensure_personal_account(self, principal_id: UUID) -> UUID:
        async with trading_repo_scope() as repo:
            existing = await repo.get_account_by_principal(principal_id)
            if existing is not None:
                return existing.id
            created = await repo.add_account(
                Account(
                    id=None,
                    principal_id=principal_id,
                    name=f"账户 #{principal_id}",
                    initial_capital=ZERO,
                    cash=ZERO,
                    frozen_cash=ZERO,
                    withdrawable_cash=ZERO,
                    source="personal",
                )
            )
            await repo.commit()
            return created.id

    async def release_contest_account(
        self,
        account_id: UUID,
        *,
        note: str = "",
        dedupe_prefix: str | None = None,
    ) -> ContestAccountRelease | None:
        """账户收口：撤在途委托 + 持仓按最新价折现（一段事务），再归档回流本金池（另一段）。

        分两段而不合成一段，是因为折算要读行情（网络请求不能压在账户行锁里），
        而归档 `ArchiveAccount` 已经带了「解绑 + 退回本金池 + `account_archived` 事件」
        这一整套账务，不重复实现。两段都可重入：折算按 `dedupe_prefix` 逐票幂等、
        账户已归档时归档直接早退，所以中途失败重试不会二次回流。

        **归档前二次收口**（审计 P2-14）：折算提交与归档提交是两段独立事务，两段之间
        若有一笔新成交落进账户（收口窗口里才提交的委托被撮合吃进、或 agent 在窗口里
        又下了单），归档只会退**可用现金**，新持仓/新冻结会留在已归档账户里再也取不出。
        归档前再跑一遍折算（同一 `dedupe_prefix`；`LiquidateAccountAtMarket` 现在对
        「同一 (前缀, 票) 的第二次折算」按增量入账，绝不跳过清零），把窗口敞口也折回现金、
        撤掉新委托，再归档。

        回执出口自检（PR #312 评审 P1-1）：`converted` 必须等于合并后各持仓折算额之和。
        过去「命中幂等键只跳过入账、仍清零 qty」会让二者分叉（同一票两行持仓合计 18000
        而 converted 只有 12000，回执自相矛盾且钱静默蒸发）；这里不等就记 gap 告警，
        让任何未来的「清零不入账」回归都能在回执/日志里被看到。
        """
        prefix = dedupe_prefix or f"contest_release:{account_id}"
        outcome = await self._liquidate_once(account_id, note=note, prefix=prefix)
        if outcome is None:
            return None
        # 归档前二次收口：吸收「折算 commit → 归档 commit」窗口里新落进来的成交/委托。
        # 两遍的折算明细合并进回执（第一遍是真工作量，第二遍通常为空）；退款以第二遍
        # 折算后的可用现金为准。
        converted = outcome.converted
        cancelled_orders = outcome.cancelled_orders
        positions = list(outcome.positions)
        gaps = list(outcome.gaps)
        refunded = outcome.cash_after
        second = await self._liquidate_once(account_id, note=note, prefix=prefix)
        if second is not None:
            converted += second.converted
            cancelled_orders += second.cancelled_orders
            positions.extend(second.positions)
            gaps.extend(second.gaps)
            refunded = second.cash_after
        # 出口自检：折算入账额必须等于合并后各持仓折算额之和；与持仓在同一事务里写入，
        # 正常恒等。不等说明「清了零却没入账」——钱蒸发了，必须留痕而不是静默返回。
        position_value = sum((item.value for item in positions), Decimal("0.00"))
        if converted != position_value:
            logger.error(
                "收口折算与持仓合计不符 account=%s prefix=%s converted=%s positions=%s",
                account_id,
                prefix,
                converted,
                position_value,
            )
            gaps.append("liquidate.converted_mismatch")
        async with trading_repo_scope() as repo:
            await ArchiveAccount(repo).execute(account_id=account_id)
        return ContestAccountRelease(
            refunded=refunded,
            converted=converted,
            cancelled_orders=cancelled_orders,
            positions=tuple(item.to_payload() for item in positions),
            gaps=tuple(gaps),
        )

    async def _liquidate_once(self, account_id: UUID, *, note: str, prefix: str):
        """跑一遍折算（一段事务）。抽成方法只为让「二次收口」读起来是一件事，
        并给并发注入用例一个在两次折算之间制造窗口成交的缝。"""
        async with trading_repo_scope() as repo:
            return await LiquidateAccountAtMarket(
                repo, self.market, note=note, dedupe_prefix=prefix
            ).execute(account_id=account_id)

    async def snapshot(
        self, account_id: UUID, *, now: datetime | None = None
    ) -> AccountSnapshot | None:
        moment = now or now_cn()
        async with trading_repo_scope() as repo:
            account = await repo.get_account(account_id)
            if account is None:
                return None
            positions = await repo.list_positions(account_id)
            trades = await repo.count_trades(account_id, trade_date_of(moment))
        gaps: list[str] = []
        stale_codes: list[str] = []
        market_value = Decimal("0.00")
        detail: list[PositionSnapshot] = []
        codes = [p.code for p in positions]
        quotes = {}
        quote_outage = False
        if codes:
            try:
                quotes = await self.market.quotes(codes)
            except Exception:  # noqa: BLE001 - 行情失败降级到快照价，不阻断排行榜
                quote_outage = True
            else:
                # 非抛错的整批空结果同样是源故障（P2-1 增量复评）：生产
                # `MarketDataMarketAdapter.quotes()` 的身份护栏整批拒光、逐行过滤
                # `price<=0`、端口未配置三条通道都**静默返回 `{}`**。请求了非空代码集
                # 却一行可用行情都没拿到，不是「全部持仓停牌」的证据。按**代码集覆盖**
                # 判断（不是「返回非空」）：只回了不相干代码同样等于本账户零可用行。
                quote_outage = not any(code in quotes for code in codes)
        if quote_outage:
            # 整体故障 ≠ 单只票停牌：只记顶层 gap，绝不把每只票写进 stale_codes。
            # 持久化的 stale_codes 只表示「源正常返回但这一只没行」，供人工确认流程区分。
            gaps.append("quote.unavailable")
        for position in positions:
            quote = quotes.get(position.code)
            price = quote.price if quote is not None else position.last_price
            # 整体故障时拿不到价是源故障，不是这只票的停牌证据；不标 stale、不记逐票 gap。
            stale = quote is None and not quote_outage
            if stale:
                gaps.append(quote_missing_gap(position.code))
                stale_codes.append(position.code)
            value = (price * position.qty_total).quantize(Decimal("0.01"))
            market_value += value
            detail.append(
                PositionSnapshot(
                    code=position.code,
                    name=quote.name if quote is not None else None,
                    qty=position.qty_total,
                    cost_price=position.cost_price,
                    last_price=price,
                    market_value=value,
                    stale=stale,
                )
            )
        cash = account.cash
        return AccountSnapshot(
            account_id=account_id,
            initial_capital=account.initial_capital,
            cash=cash,
            market_value=market_value.quantize(Decimal("0.01")),
            equity=(cash + market_value).quantize(Decimal("0.01")),
            positions=len(positions),
            trades=trades,
            positions_detail=tuple(detail),
            gaps=tuple(gaps),
            stale_codes=canonical_stale_codes(stale_codes),
            archived=account.archived,
        )

    async def _quotes_or_none(self, codes: list[str]) -> dict[str, QuoteView] | None:
        """逐账户小批行情请求的**唯一入口**（PR #316 增量复评 P2-b）。

        `snapshots_bulk` 里两处回退共用它：① 整批抛错后的逐账户兜底（#313 语义）；
        ② 缺码补查用尽后对仍有缺码账户的回退。抛错返回 None，由调用方决定降级方式
        （前者记 `quote.unavailable`、后者按已拿到的行情继续分类），避免两套请求语义。
        """
        try:
            return await self.market.quotes(codes)
        except Exception:  # noqa: BLE001 - 行情失败降级到快照价，不阻断排行榜
            return None

    async def snapshots_bulk(
        self, account_ids: list[UUID], *, now: datetime | None = None
    ) -> dict[UUID, AccountSnapshot | None]:
        """批量净值快照（排行榜 / 结算，审计 P2-10）：happy path 一次会话 + 一次行情请求。

        与 snapshot() 逐账户**同口径**（竞赛审计 P2-15 把这条对齐写死成回归护栏
        `test_bulk_and_per_account_stale_markers_agree`）：缺行情的票降级 `last_price` 估值，
        同时记 `{code}:quote.missing` gap、在该持仓行标 `stale=True`、在账户上收进
        `stale_codes`；账户不存在的 id → None。

        **行情故障域按账户隔离（PR #313 对抗评审 P1-1）**：先一次性批量请求全部代码；
        整批抛错时**退化为逐账户请求**，只有本账户自己的代码集确实拿不到价，才把该账户
        降级到 `last_price` 并记 `quote.unavailable`——一个账户持有的毒码/停牌票不会再让
        整榜 200 人一起降级（旧逐账户路径本来就是这个爆炸半径，这里保持等价）。

        **有界缺码补查（PR #316 对抗评审 P2 / 增量复评 P2-b）**：批量**非空**但丢了部分
        代码时（上游「能拿多少拿多少」，如东财 `ulist` 大批间歇断连），对缺的代码再发整批
        补查，至多 `MAX_QUOTE_REFETCH_ROUNDS` 轮；**补查用尽仍缺时**，对仍有缺码的账户
        逐账户回退（只请求本账户还缺的代码子集），再按 #314 判据分类。没有这两道兜底，
        被批量整批丢掉的账户会按 `last_price` 估值，钱路径（结算名次/奖金、爆仓淘汰）
        与逐账户 `snapshot()` 路径分叉（评审实跑：3 户形态一名不触线的在册选手被误判
        爆仓；60 户形态补查两轮后仍 7 户被误淘汰）。调用量：全覆盖恰 1 次；补查内恢复
        1+1/1+2 次；补查用尽 1+2+K'（K'=回退时仍有缺码的账户数），最坏与旧逐账户路径
        同量级（roadmap #33③）。每轮补查与逐账户回退的「请求/补回/仍缺」数量落日志
        （有界、可观测）；真停牌期间无跨调用负缓存（每次调用重走补查，已登记 roadmap）。
        """
        ids = list(dict.fromkeys(account_ids))
        if not ids:
            return {}
        moment = now or now_cn()
        async with trading_repo_scope() as repo:
            accounts = await repo.get_accounts_bulk(ids)
            positions_by_account = await repo.list_positions_bulk(ids)
            trades_by_account = await repo.count_trades_bulk(ids, trade_date_of(moment))
        codes = sorted({p.code for plist in positions_by_account.values() for p in plist})
        # happy path：一次端口调用覆盖全部代码。失败时下面逐账户兜底，把故障域收窄回单账户。
        bulk_quotes: dict[str, QuoteView] | None = None
        bulk_failed = False
        if codes:
            try:
                bulk_quotes = await self.market.quotes(codes)
            except Exception:  # noqa: BLE001 - 行情失败降级到快照价，不阻断排行榜
                bulk_failed = True
            else:
                # 非抛错的整批空结果同样是源故障（P2-1 增量复评）：退化为逐账户请求，
                # 把故障域收窄回单账户（#313 语义不变）。
                bulk_failed = not bulk_quotes
        if bulk_quotes and not bulk_failed:
            # 有界缺码补查（PR #316 对抗评审 P2）：上游「能拿多少拿多少」时，批量可能非空
            # 但丢掉了部分代码——不补查就会把「被批量丢掉的码」读成停牌/整户故障，钱路径
            # 净值与淘汰相对逐账户路径分叉。只对**缺的代码**整批补查（不是逐账户小批），
            # 轮次受 MAX_QUOTE_REFETCH_ROUNDS 硬约束；请求全覆盖时一次都不多发。
            # 补查完仍缺的代码按 #314 判据分类：本账户零可用行 → 顶层 quote.unavailable、
            # 绝不写 stale_codes；部分缺 → 逐票 {code}:quote.missing + stale_codes。
            bulk_quotes = dict(bulk_quotes)
            missing = [code for code in codes if code not in bulk_quotes]
            for round_no in range(1, MAX_QUOTE_REFETCH_ROUNDS + 1):
                if not missing:
                    break
                requested = missing
                try:
                    refetched = await self.market.quotes(requested)
                except Exception:  # noqa: BLE001 - 补查失败不再降级，按已拿到的行情分类
                    refetched = {}
                recovered = {
                    code: quote
                    for code, quote in (refetched or {}).items()
                    if code in requested
                }
                bulk_quotes.update(recovered)
                missing = [code for code in requested if code not in bulk_quotes]
                # 可观测（评审要求）：每轮补查请求了多少码、补回多少、还缺多少。
                logger.info(
                    "quote.refetch round=%s requested=%s recovered=%s still_missing=%s",
                    round_no,
                    len(requested),
                    len(recovered),
                    len(missing),
                )
            if missing:
                # 补查到上限仍缺（PR #316 增量复评 P2-b）：规模化时半批丢行可能在补查轮次里
                # 持续复现（60 户实测两轮后仍缺 8 码、7 户零覆盖被钱路径误判）。此时**不**
                # 直接按缺行分类，而是对仍有缺码的账户逐账户回退：每户只请求「本账户还缺的
                # 代码子集」，拿到就并入。这是有界兜底——最坏退化为逐账户请求（与旧路径
                # 同量级、与 roadmap #33③ 口径一致），且缺码随回退逐步恢复时后续账户不再
                # 重复请求已补回的码。
                logger.warning(
                    "quote.refetch exhausted rounds=%s still_missing=%s sample=%s",
                    MAX_QUOTE_REFETCH_ROUNDS,
                    len(missing),
                    missing[:20],
                )
                missing_set = set(missing)
                fallback_accounts = 0
                fallback_recovered = 0
                for account_id in ids:
                    positions = positions_by_account.get(account_id, [])
                    account_missing = sorted({p.code for p in positions} & missing_set)
                    if not account_missing:
                        continue
                    fallback_accounts += 1
                    fetched = await self._quotes_or_none(account_missing)
                    if fetched is None:
                        continue
                    recovered = {
                        code: quote
                        for code, quote in fetched.items()
                        if code in missing_set
                    }
                    if recovered:
                        bulk_quotes.update(recovered)
                        missing_set.difference_update(recovered)
                        fallback_recovered += len(recovered)
                # 可观测（评审要求）：回退了 K 户、恢复 X 码、最终仍缺多少。
                logger.info(
                    "quote.refetch account_fallback accounts=%s recovered=%s still_missing=%s",
                    fallback_accounts,
                    fallback_recovered,
                    len(missing_set),
                )
        out: dict[UUID, AccountSnapshot | None] = {}
        for account_id in ids:
            account = accounts.get(account_id)
            if account is None:
                out[account_id] = None
                continue
            positions = positions_by_account.get(account_id, [])
            gaps: list[str] = []
            stale_codes: list[str] = []
            account_quotes: dict[str, QuoteView] = bulk_quotes or {}
            quote_outage = False
            if bulk_failed and positions:
                # 整批失败：只按本账户的代码集重试，拿到价的账户不受其它账户毒码牵连。
                # （与「补查用尽」的逐账户回退共用同一个请求入口 `_quotes_or_none`。）
                fetched = await self._quotes_or_none(sorted({p.code for p in positions}))
                if fetched is None:
                    quote_outage = True
                else:
                    account_quotes = fetched
            if positions and not any(p.code in account_quotes for p in positions):
                # 本账户请求的整批代码零可用行 → 源故障（与 snapshot() 逐字段同口径）。
                # 批量里其它账户拿得到价不改变本账户的判据：这是「本账户整批不可用」。
                # 非抛错的空结果（护栏整批拒光 / 全被过滤 / 端口未配置）也在这里收口。
                quote_outage = True
            if quote_outage:
                gaps.append("quote.unavailable")
            market_value = Decimal("0.00")
            detail: list[PositionSnapshot] = []
            for position in positions:
                quote = account_quotes.get(position.code)
                price = quote.price if quote is not None else position.last_price
                # 与逐账户 snapshot() 同口径：整体故障只记顶层 quote.unavailable，
                # 不把代码写进持久化的 stale_codes（那列只表示单只票停牌/退市形态）。
                stale = quote is None and not quote_outage
                if stale:
                    gaps.append(quote_missing_gap(position.code))
                    stale_codes.append(position.code)
                value = (price * position.qty_total).quantize(Decimal("0.01"))
                market_value += value
                detail.append(
                    PositionSnapshot(
                        code=position.code,
                        name=quote.name if quote is not None else None,
                        qty=position.qty_total,
                        cost_price=position.cost_price,
                        last_price=price,
                        market_value=value,
                        stale=stale,
                    )
                )
            cash = account.cash
            out[account_id] = AccountSnapshot(
                account_id=account_id,
                initial_capital=account.initial_capital,
                cash=cash,
                market_value=market_value.quantize(Decimal("0.01")),
                equity=(cash + market_value).quantize(Decimal("0.01")),
                positions=len(positions),
                trades=trades_by_account.get(account_id, 0),
                positions_detail=tuple(detail),
                gaps=tuple(gaps),
                stale_codes=canonical_stale_codes(stale_codes),
                archived=account.archived,
            )
        return out

    async def sum_turnover(self, account_id: UUID, trade_date: date) -> Decimal:
        """当日成交额合计（item 377）：比赛对手大额调仓信号。"""
        async with trading_repo_scope() as repo:
            return await repo.sum_turnover(account_id, trade_date)

    async def account_archived(self, account_id: UUID) -> bool:
        """账户是否已归档（结算识别「账户已归档但报名仍 ACTIVE」的异常形态用，审计 P2-12）。"""
        async with trading_repo_scope() as repo:
            account = await repo.get_account(account_id)
        return account is not None and account.archived

    async def accounts_archived(self, account_ids: list[UUID]) -> dict[UUID, bool]:
        """批量判断归档态（结算异常识别，审计 P2-10）：N 次 account_archived → 1 次。"""
        ids = list(dict.fromkeys(account_ids))
        if not ids:
            return {}
        async with trading_repo_scope() as repo:
            accounts = await repo.get_accounts_bulk(ids)
        # 与 account_archived 同口径：账户不存在 → False。
        return {
            account_id: bool(accounts.get(account_id) and accounts[account_id].archived)
            for account_id in ids
        }

    async def entry_fee_totals(self, contest_id: int) -> tuple[Decimal, Decimal]:
        """本场报名费流水合计 (charged, refunded)，结算前校验奖金池与实收净额一致用（P2-1）。"""
        async with trading_repo_scope() as repo:
            return await repo.sum_entry_fee_totals(contest_id)


__all__ = ["SqlAgentDirectory", "TradingAccountAdapter"]
