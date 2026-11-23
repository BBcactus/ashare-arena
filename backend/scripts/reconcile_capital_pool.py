"""本金池对账：账户初始资金合计 vs `user_capital` 已扣金额。

**背景**：本金池功能 2026-11-22 才上线（`app/trading/application/capital.py`）。
在此之前建的文件账户没有走过「分配扣池」，池子显示的「已用」小于账户实际拿到的钱。
本脚本是一次性对账工具，默认只读，`--apply` 才补扣。

用法（在 backend/ 下）：

    .venv/Scripts/python.exe -m scripts.reconcile_capital_pool            # dry-run
    .venv/Scripts/python.exe -m scripts.reconcile_capital_pool --apply    # 真补扣

口径（与 `capital.py` 一致）：

- **池是用户级概念**。账户挂在 agent principal 名下时，按 `agent.owner_user_id`
  归属到用户 principal（与 `resolve_user_principal` 同口径）；无归属用户的账户
  （平台 agent）只报告，**不自动建池**。
- `expected_used = Σ 该用户名下未归档账户的 initial_capital`
- `actual_used  = user_capital.total_capital - user_capital.available_capital`
- `diff = expected_used - actual_used`：
  - `diff > 0` 且每账户缺口合计 == diff、池子够扣 → 补扣 `diff`，按账户写
    `capital_transfer(kind='allocate')`（append-only，便于追溯每笔来源）；
  - `diff < 0`（池扣多了）→ **只报告**，不自动加回；
  - 没有 `user_capital` 行 → 只报告「无池记录」，不建池。
- **不改账户 `cash`、不写 `oms_ledger`**：钱早就在账户里，缺的只是池子那本账。
- **幂等**：每条回填流水用 `dedupe_key = reconcile:capital-pool:account:<account_id>`；
  补扣后池子已扣金额与账户合计一致，再跑一次 `diff` 自然为 0。发现同 key 已存在时
  整户跳过并提示人工核对（不重复扣）。

门禁：本脚本只做一次性对账，不参与运行时逻辑；一致性检查已固化为自检探针
`app/trading/infrastructure/selfcheck/capital_pool.py`。
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Protocol

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

ZERO = Decimal("0.00")

# 历史回填流水的固定标记：dedupe_key 与备注都能认出来
RECONCILE_DEDUPE_PREFIX = "reconcile:capital-pool:account:"
RECONCILE_NOTE = "历史回填：本金池上线前建账，补记分配"
RECONCILE_OPERATOR = "reconcile:capital-pool"

# 账户状态
STATUS_OK = "ok"
STATUS_BACKFILL = "backfill"  # 需补扣
STATUS_OVER = "over"  # 池扣多了，只报告
STATUS_MISSING_POOL = "missing_pool"  # 有账户无池记录
STATUS_INSUFFICIENT = "insufficient"  # 池子不够补扣
STATUS_MISMATCH = "mismatch"  # 账户缺口合计与池差额对不上


@dataclass(frozen=True, slots=True)
class AccountSnapshot:
    id: int
    principal_id: int
    initial_capital: Decimal
    cash: Decimal
    archived: bool = False


@dataclass(slots=True)
class PoolSnapshot:
    principal_id: int
    display_name: str
    total_capital: Decimal
    available_capital: Decimal

    @property
    def used_capital(self) -> Decimal:
        return self.total_capital - self.available_capital


@dataclass(frozen=True, slots=True)
class TransferSnapshot:
    account_id: int | None
    principal_id: int
    kind: str
    amount: Decimal


@dataclass(frozen=True, slots=True)
class AccountGap:
    account_id: int
    principal_id: int
    initial_capital: Decimal
    transferred_net: Decimal
    gap: Decimal


@dataclass(frozen=True, slots=True)
class PrincipalPlan:
    principal_id: int
    display_name: str
    expected_used: Decimal
    actual_used: Decimal
    diff: Decimal
    status: str
    account_gaps: tuple[AccountGap, ...] = ()
    detail: str = ""


@dataclass(frozen=True, slots=True)
class UnattributedAccount:
    """无归属用户的账户（agent principal 没有 owner）：只报告，不建池。"""

    account: AccountSnapshot
    reason: str


@dataclass(frozen=True, slots=True)
class ReconcilePlan:
    principals: tuple[PrincipalPlan, ...] = ()
    unattributed: tuple[UnattributedAccount, ...] = ()
    archived_skipped: tuple[AccountSnapshot, ...] = ()

    def by_status(self, status: str) -> tuple[PrincipalPlan, ...]:
        return tuple(p for p in self.principals if p.status == status)


class PoolStore(Protocol):
    """对账需要的最小读写面；真实实现走 SQL，测试可注入内存 fake。"""

    async def load_accounts(self) -> list[AccountSnapshot]: ...

    async def load_pools(self) -> list[PoolSnapshot]: ...

    async def load_transfers(self) -> list[TransferSnapshot]: ...

    async def load_owner_map(self) -> dict[int, int | None]:
        """账户 principal → 用户本金 principal；无归属返回 None。"""
        ...

    async def get_pool_for_update(self, principal_id: int) -> PoolSnapshot | None: ...

    async def save_pool(self, pool: PoolSnapshot) -> None: ...

    async def get_transfer_by_dedupe(self, dedupe_key: str) -> TransferSnapshot | None: ...

    async def add_transfer(
        self,
        *,
        principal_id: int,
        account_id: int,
        amount: Decimal,
        pool_balance_after: Decimal,
        account_balance_after: Decimal,
        note: str,
        operator: str,
        dedupe_key: str,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class AppliedTransfer:
    principal_id: int
    account_id: int
    amount: Decimal
    pool_balance_after: Decimal


@dataclass(frozen=True, slots=True)
class ApplyResult:
    applied: tuple[AppliedTransfer, ...] = ()
    skipped: tuple[tuple[int, str], ...] = ()  # (principal_id, 原因)


# ---------------------------------------------------------------- 规划（纯函数）


def _net_by_account(transfers: Sequence[TransferSnapshot]) -> dict[int, Decimal]:
    """每账户净入金：allocate - withdraw - refund（与 capital.py 的回流路径对应）。"""
    net: dict[int, Decimal] = {}
    for transfer in transfers:
        if transfer.account_id is None:
            continue
        if transfer.kind == "allocate":
            delta = transfer.amount
        elif transfer.kind in ("withdraw", "refund"):
            delta = -transfer.amount
        else:
            continue
        net[transfer.account_id] = net.get(transfer.account_id, ZERO) + delta
    return net


def plan_reconciliation(
    accounts: Sequence[AccountSnapshot],
    pools: Sequence[PoolSnapshot],
    transfers: Sequence[TransferSnapshot],
    owner_map: Mapping[int, int | None],
) -> ReconcilePlan:
    """按用户 principal 汇总差异。只算不写，`run_reconciliation` 决定是否落库。"""
    net = _net_by_account(transfers)
    pools_by_id = {pool.principal_id: pool for pool in pools}

    owned: dict[int, list[AccountSnapshot]] = {}
    unattributed: list[UnattributedAccount] = []
    archived_skipped: list[AccountSnapshot] = []
    for account in accounts:
        if account.archived:
            # 归档账户已走 refund_archived_account，initial_capital 应归零；
            # 仍 > 0 的留给报告，不参与期望合计（避免把已回流资金算两遍）。
            if account.initial_capital > 0:
                archived_skipped.append(account)
            continue
        owner = owner_map.get(account.principal_id)
        if owner is None:
            unattributed.append(
                UnattributedAccount(
                    account=account,
                    reason=f"principal {account.principal_id} 无归属用户（agent 无 owner_user_id）",
                )
            )
            continue
        owned.setdefault(owner, []).append(account)

    principals: list[PrincipalPlan] = []
    # 覆盖「有账户的用户」与「有池但已无账户的用户」（后者可能 diff < 0）
    for principal_id in sorted(set(owned) | set(pools_by_id)):
        accounts_of = owned.get(principal_id, [])
        pool = pools_by_id.get(principal_id)
        expected_used = sum((a.initial_capital for a in accounts_of), ZERO)
        gaps = tuple(
            AccountGap(
                account_id=account.id,
                principal_id=account.principal_id,
                initial_capital=account.initial_capital,
                transferred_net=net.get(account.id, ZERO),
                gap=account.initial_capital - net.get(account.id, ZERO),
            )
            for account in sorted(accounts_of, key=lambda a: a.id)
        )

        if pool is None:
            principals.append(
                PrincipalPlan(
                    principal_id=principal_id,
                    display_name=f"principal {principal_id}",
                    expected_used=expected_used,
                    actual_used=ZERO,
                    diff=expected_used,
                    status=STATUS_MISSING_POOL,
                    account_gaps=gaps,
                    detail="该 principal 名下有账户但没有 user_capital 池记录，按约定不自动建池",
                )
            )
            continue

        actual_used = pool.used_capital
        diff = expected_used - actual_used
        gap_sum = sum((gap.gap for gap in gaps), ZERO)
        if diff == ZERO and gap_sum == ZERO:
            status, detail = STATUS_OK, "账户合计与池已扣一致"
        elif diff < ZERO:
            status = STATUS_OVER
            detail = "池子已扣金额大于账户合计，只报告不自动加回，需人工确认"
        elif gap_sum != diff:
            status = STATUS_MISMATCH
            detail = (
                f"账户缺口合计 {gap_sum} 与池差额 {diff} 对不上，"
                "可能流水 principal 记错或账户初始资金被手工改过，需人工核对"
            )
        elif pool.available_capital - diff < ZERO:
            status = STATUS_INSUFFICIENT
            detail = (
                f"池可用 {pool.available_capital} 不足以补扣 {diff}，跳过该 principal"
            )
        else:
            status = STATUS_BACKFILL
            detail = f"补扣 {diff} 后池可用剩 {pool.available_capital - diff}"

        principals.append(
            PrincipalPlan(
                principal_id=principal_id,
                display_name=pool.display_name,
                expected_used=expected_used,
                actual_used=actual_used,
                diff=diff,
                status=status,
                account_gaps=gaps,
                detail=detail,
            )
        )

    return ReconcilePlan(
        principals=tuple(principals),
        unattributed=tuple(unattributed),
        archived_skipped=tuple(archived_skipped),
    )


# ---------------------------------------------------------------- 落库


async def run_reconciliation(
    store: PoolStore, *, apply: bool = False
) -> tuple[ReconcilePlan, ApplyResult]:
    """读快照 → 出计划 →（可选）补扣。`apply=False` 时一行不写。"""
    plan = plan_reconciliation(
        await store.load_accounts(),
        await store.load_pools(),
        await store.load_transfers(),
        await store.load_owner_map(),
    )
    if not apply:
        return plan, ApplyResult()
    return plan, await apply_backfill(store, plan)


async def apply_backfill(store: PoolStore, plan: ReconcilePlan) -> ApplyResult:
    """对 `backfill` 状态的 principal 补扣池子并按账户写回填流水。"""
    applied: list[AppliedTransfer] = []
    skipped: list[tuple[int, str]] = []
    for principal in plan.by_status(STATUS_BACKFILL):
        pool = await store.get_pool_for_update(principal.principal_id)
        if pool is None:
            skipped.append((principal.principal_id, "池记录在计划后消失"))
            continue
        if pool.used_capital != principal.actual_used:
            skipped.append((principal.principal_id, "池余额在计划后变化，重新对账后再试"))
            continue
        if pool.available_capital - principal.diff < ZERO:
            skipped.append((principal.principal_id, "池可用不足"))
            continue

        gaps = [gap for gap in principal.account_gaps if gap.gap > 0]
        dedupe_keys = {gap.account_id: _dedupe_key(gap.account_id) for gap in gaps}
        existing = [
            account_id
            for account_id, key in dedupe_keys.items()
            if await store.get_transfer_by_dedupe(key) is not None
        ]
        if existing:
            skipped.append(
                (
                    principal.principal_id,
                    f"账户 {existing} 已有回填流水，整户跳过硬需人工核对",
                )
            )
            continue

        running = pool.available_capital
        for gap in gaps:
            running -= gap.gap
            await store.add_transfer(
                principal_id=principal.principal_id,
                account_id=gap.account_id,
                amount=gap.gap,
                pool_balance_after=running,
                account_balance_after=gap.initial_capital,
                note=RECONCILE_NOTE,
                operator=RECONCILE_OPERATOR,
                dedupe_key=dedupe_keys[gap.account_id],
            )
            applied.append(
                AppliedTransfer(
                    principal_id=principal.principal_id,
                    account_id=gap.account_id,
                    amount=gap.gap,
                    pool_balance_after=running,
                )
            )
        pool.available_capital = running
        await store.save_pool(pool)
    return ApplyResult(applied=tuple(applied), skipped=tuple(skipped))


def _dedupe_key(account_id: int) -> str:
    return f"{RECONCILE_DEDUPE_PREFIX}{account_id}"


# ---------------------------------------------------------------- SQL 实现


class SqlPoolStore:
    """基于 AsyncConnection 的最小实现；金额一律 Decimal，不加锁以外的推测。"""

    def __init__(self, conn) -> None:  # noqa: ANN001 - AsyncConnection（避免脚本 import sqlalchemy 类型）
        self._conn = conn

    async def load_accounts(self) -> list[AccountSnapshot]:
        from sqlalchemy import text

        rows = await self._conn.execute(
            text(
                "SELECT id, principal_id, initial_capital, cash, archived_at "
                "FROM capital_account ORDER BY id"
            )
        )
        return [
            AccountSnapshot(
                id=int(row.id),
                principal_id=int(row.principal_id),
                initial_capital=Decimal(row.initial_capital),
                cash=Decimal(row.cash),
                archived=row.archived_at is not None,
            )
            for row in rows
        ]

    async def load_pools(self) -> list[PoolSnapshot]:
        from sqlalchemy import text

        rows = await self._conn.execute(
            text(
                "SELECT uc.principal_id, p.display_name, "
                "uc.total_capital, uc.available_capital "
                "FROM user_capital uc "
                "JOIN principal p ON p.id = uc.principal_id "
                "ORDER BY uc.id"
            )
        )
        return [
            PoolSnapshot(
                principal_id=int(row.principal_id),
                display_name=str(row.display_name),
                total_capital=Decimal(row.total_capital),
                available_capital=Decimal(row.available_capital),
            )
            for row in rows
        ]

    async def load_transfers(self) -> list[TransferSnapshot]:
        from sqlalchemy import text

        rows = await self._conn.execute(
            text(
                "SELECT account_id, principal_id, kind, amount "
                "FROM capital_transfer WHERE account_id IS NOT NULL"
            )
        )
        return [
            TransferSnapshot(
                account_id=int(row.account_id),
                principal_id=int(row.principal_id),
                kind=str(row.kind),
                amount=Decimal(row.amount),
            )
            for row in rows
        ]

    async def load_owner_map(self) -> dict[int, int | None]:
        from sqlalchemy import text

        # 与 TradingRepository.resolve_user_principal 同口径：
        # kind=user 原样；agent 走 agent.owner_user_id → user_account.principal_id。
        rows = await self._conn.execute(
            text(
                "SELECT p.id AS principal_id, "
                "CASE WHEN p.kind = 'user' THEN p.id "
                "     ELSE ua.principal_id END AS owner_principal "
                "FROM principal p "
                "LEFT JOIN agent a ON a.principal_id = p.id "
                "LEFT JOIN user_account ua ON ua.id = a.owner_user_id"
            )
        )
        return {
            int(row.principal_id): (
                int(row.owner_principal) if row.owner_principal is not None else None
            )
            for row in rows
        }

    async def get_pool_for_update(self, principal_id: int) -> PoolSnapshot | None:
        from sqlalchemy import text

        row = (
            await self._conn.execute(
                text(
                    "SELECT uc.principal_id, p.display_name, "
                    "uc.total_capital, uc.available_capital "
                    "FROM user_capital uc "
                    "JOIN principal p ON p.id = uc.principal_id "
                    "WHERE uc.principal_id = :pid "
                    "FOR UPDATE OF uc"
                ),
                {"pid": principal_id},
            )
        ).first()
        if row is None:
            return None
        return PoolSnapshot(
            principal_id=int(row.principal_id),
            display_name=str(row.display_name),
            total_capital=Decimal(row.total_capital),
            available_capital=Decimal(row.available_capital),
        )

    async def save_pool(self, pool: PoolSnapshot) -> None:
        from sqlalchemy import text

        await self._conn.execute(
            text(
                "UPDATE user_capital SET available_capital = :available, updated_at = now() "
                "WHERE principal_id = :pid"
            ),
            {"available": pool.available_capital, "pid": pool.principal_id},
        )

    async def get_transfer_by_dedupe(self, dedupe_key: str) -> TransferSnapshot | None:
        from sqlalchemy import text

        row = (
            await self._conn.execute(
                text(
                    "SELECT account_id, principal_id, kind, amount "
                    "FROM capital_transfer WHERE dedupe_key = :key"
                ),
                {"key": dedupe_key},
            )
        ).first()
        if row is None:
            return None
        return TransferSnapshot(
            account_id=int(row.account_id) if row.account_id is not None else None,
            principal_id=int(row.principal_id),
            kind=str(row.kind),
            amount=Decimal(row.amount),
        )

    async def add_transfer(
        self,
        *,
        principal_id: int,
        account_id: int,
        amount: Decimal,
        pool_balance_after: Decimal,
        account_balance_after: Decimal,
        note: str,
        operator: str,
        dedupe_key: str,
    ) -> None:
        from sqlalchemy import text

        await self._conn.execute(
            text(
                "INSERT INTO capital_transfer "
                "(principal_id, account_id, kind, amount, pool_balance_after, "
                " account_balance_after, note, operator, dedupe_key) "
                "VALUES (:principal_id, :account_id, 'allocate', :amount, "
                " :pool_after, :account_after, :note, :operator, :dedupe_key)"
            ),
            {
                "principal_id": principal_id,
                "account_id": account_id,
                "amount": amount,
                "pool_after": pool_balance_after,
                "account_after": account_balance_after,
                "note": note,
                "operator": operator,
                "dedupe_key": dedupe_key,
            },
        )


# ---------------------------------------------------------------- 输出


def _money(value: Decimal) -> str:
    return f"{value:,.2f}"


_STATUS_LABEL = {
    STATUS_OK: "一致",
    STATUS_BACKFILL: "需补扣",
    STATUS_OVER: "池扣多了（只报告）",
    STATUS_MISSING_POOL: "无池记录（不建池）",
    STATUS_INSUFFICIENT: "池不足（跳过）",
    STATUS_MISMATCH: "口径不一致（跳过）",
}


def format_plan(plan: ReconcilePlan, *, apply: bool) -> str:
    lines: list[str] = []
    mode = "apply（会写库）" if apply else "dry-run（只读）"
    lines.append("=" * 72)
    lines.append(f"本金池对账 · {mode}")
    lines.append("=" * 72)

    for principal in plan.principals:
        lines.append("")
        lines.append(
            f"principal {principal.principal_id}（{principal.display_name}）"
            f" · {_STATUS_LABEL.get(principal.status, principal.status)}"
        )
        lines.append(f"  账户合计（未归档）: {_money(principal.expected_used)}")
        lines.append(f"  池已扣:             {_money(principal.actual_used)}")
        lines.append(f"  差额:               {_money(principal.diff):>14}   {principal.detail}")
        if principal.account_gaps:
            lines.append("  账户明细:")
            for gap in principal.account_gaps:
                lines.append(
                    f"    #{gap.account_id} (principal {gap.principal_id}) "
                    f"initial {_money(gap.initial_capital)}  "
                    f"已入金 {_money(gap.transferred_net)}  "
                    f"缺口 {_money(gap.gap)}"
                )

    if plan.unattributed:
        lines.append("")
        lines.append("无归属用户的账户（只报告，不建池、不补扣）:")
        for item in plan.unattributed:
            lines.append(
                f"  #{item.account.id} (principal {item.account.principal_id}) "
                f"initial {_money(item.account.initial_capital)} · {item.reason}"
            )

    if plan.archived_skipped:
        lines.append("")
        lines.append("归档但 initial_capital 仍 > 0 的账户（需人工确认是否漏回流）:")
        for account in plan.archived_skipped:
            lines.append(
                f"  #{account.id} (principal {account.principal_id}) "
                f"initial {_money(account.initial_capital)}"
            )

    backfill = plan.by_status(STATUS_BACKFILL)
    over = plan.by_status(STATUS_OVER)
    missing = plan.by_status(STATUS_MISSING_POOL)
    blocked = plan.by_status(STATUS_INSUFFICIENT) + plan.by_status(STATUS_MISMATCH)
    total_backfill = sum((p.diff for p in backfill), ZERO)

    lines.append("")
    lines.append("=" * 72)
    lines.append(
        f"汇总: 需补扣 {len(backfill)} 个 principal / {_money(total_backfill)}；"
        f"扣多 {len(over)}；无池 {len(missing)}；跳过 {len(blocked)}；"
        f"无归属账户 {len(plan.unattributed)}"
    )
    if apply:
        lines.append("已按上面的补扣计划写库（每个账户一条 allocate 回填流水）。")
    else:
        lines.append("[只读] 未写库。确认无误后加 --apply 执行补扣。")
    return "\n".join(lines)


def format_apply(result: ApplyResult) -> str:
    if not result.applied and not result.skipped:
        return "没有需要补扣的 principal。"
    lines = []
    for item in result.applied:
        lines.append(
            f"  ✓ principal {item.principal_id} 账户 #{item.account_id} "
            f"补记 {_money(item.amount)}，池可用剩 {_money(item.pool_balance_after)}"
        )
    for principal_id, reason in result.skipped:
        lines.append(f"  ✗ principal {principal_id} 跳过：{reason}")
    return "\n".join(lines)


# ---------------------------------------------------------------- CLI


async def _main(apply: bool) -> int:
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.core.config import settings

    engine = create_async_engine(settings.database_url, future=True)
    try:
        async with engine.connect() as conn:
            store = SqlPoolStore(conn)
            plan, result = await run_reconciliation(store, apply=apply)
            print(format_plan(plan, apply=apply))
            if apply:
                try:
                    await conn.commit()
                except Exception:
                    await conn.rollback()
                    raise
                print()
                print("执行结果:")
                print(format_apply(result))
                return 0 if not result.skipped else 1
        return 0
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description="本金池对账（默认只读）")
    parser.add_argument("--apply", action="store_true", help="真补扣（默认只打印差异）")
    args = parser.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001 - 老终端不支持就按原编码输出
        pass
    return asyncio.run(_main(args.apply))


if __name__ == "__main__":
    raise SystemExit(main())
