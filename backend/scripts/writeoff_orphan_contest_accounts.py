"""孤儿比赛账户余额清零（item 379 续二，owner 2026-12-01 已授权）。

**背景**：item 379 的收口脚本（`scripts/diagnose_contest_accounts.py --apply`）把赛事
不存在/已结束的比赛账户归档了，但其中 7 个账户的 `principal_id` 在 `principal` 表里
已不存在，或 principal 是 agent 且 `owner_user_id` 为空——`refund_archived_account`
解不出归属用户本金池，现金与 `initial_capital` 就一直挂在已归档账户上
（合计 700,596.99）。这些钱无处可退，也不该继续算作余额。owner 判定为开发库测试
残留，授权「清零并记审计」。

**候选口径**（只读清单即清零的唯一依据，可复核）：

- 已归档（`archived_at IS NOT NULL`）且比赛来源（`contest_id IS NOT NULL` 或 `source='contest'`）；
- `cash` / `initial_capital` / `withdrawable_cash` 任一非零；
- 归属用户本金池不可达：principal 行不存在、principal 是 agent 但解不出
  `owner_user_id → user_account.principal_id`、或解出的 principal 没有 `user_capital` 行。

**写什么**：

- `cash`、`initial_capital`、`withdrawable_cash` 置 0。比赛账户的可提取现金恒 0
  （`app/trading/domain/models.py` 的 `Account` 口径），`cash` 清零却留下非零
  `withdrawable_cash` 会让资金三态自相矛盾，所以一并清零；`frozen_cash` 必须已是 0，
  否则整次中止（有冻结说明还有在途委托，不该清零）。
- 账户保持 `archived_at`，不删除任何行；`user_capital` 不动（这些钱本来就没有归属池）。
- 现金非零时**同一事务补一条 `oms_ledger` 流水**（`type='writeoff'`，`delta_cash=-cash`，
  `balance_after=0`，dedupe `writeoff:{account_id}`）：清零不是交易亏损，账本必须记这笔
  流出，否则日终 `net_flow` 为 0，日历会把 -99,930.99 当成当日交易亏损（item 385）。
  这条规则只对**以后**的清零生效，历史数据不回填（由 owner 另行批准）。
- 每个账户写一条审计 `trading.account.balance_writeoff`（`shared.audit.record`，
  与余额更新同一事务），`detail` 记原值、原因、备份文件路径。

用法（在 backend/ 下）：

    .venv/Scripts/python.exe -m scripts.writeoff_orphan_contest_accounts            # 只读
    .venv/Scripts/python.exe -m scripts.writeoff_orphan_contest_accounts \
        --apply --backup-file <pg_dump 出来的备份文件>

幂等：清零后再跑，候选为空。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record
from app.shared.infra.db import dispose_engine, session_scope
from app.shared.kernel.time import now_cn, trade_date_of

ZERO = Decimal("0.00")

WRITEOFF_ACTION = "trading.account.balance_writeoff"
WRITEOFF_REASON = "dev orphan contest account writeoff, owner approved 2026-12-01"
WRITEOFF_ACTOR_TYPE = "system"
WRITEOFF_ACTOR_ID = "script:writeoff-orphan-contest-accounts"

# 归属用户本金池的解析与 `TradingRepository.resolve_user_principal` 同口径：
# kind=user 原样；kind=agent 走 agent.owner_user_id → user_account.principal_id。
# 解不出或没有 user_capital 行 = 这笔钱退不回任何池子。
_CANDIDATE_SQL = """
SELECT ca.id,
       ca.name,
       ca.contest_id,
       ca.source,
       ca.principal_id,
       ca.owner_agent_id,
       ca.initial_capital,
       ca.cash,
       ca.frozen_cash,
       ca.withdrawable_cash,
       ca.archived_at,
       pr.kind AS principal_kind,
       pr.display_name AS principal_name,
       ag.name AS agent_name,
       ag.owner_user_id,
       CASE WHEN pr.kind = 'user' THEN pr.id
            WHEN pr.kind = 'agent' THEN ua.principal_id
       END AS owner_principal_id,
       uc.principal_id AS pool_principal_id
  FROM capital_account ca
  LEFT JOIN principal pr ON pr.id = ca.principal_id
  LEFT JOIN agent ag ON ag.principal_id = pr.id
  LEFT JOIN user_account ua ON ua.id = ag.owner_user_id
  LEFT JOIN user_capital uc
         ON uc.principal_id = CASE WHEN pr.kind = 'user' THEN pr.id
                                   WHEN pr.kind = 'agent' THEN ua.principal_id
                              END
 WHERE ca.archived_at IS NOT NULL
   AND (ca.contest_id IS NOT NULL OR ca.source = 'contest')
   AND (ca.cash <> 0 OR ca.initial_capital <> 0 OR ca.withdrawable_cash <> 0)
   AND (pr.id IS NULL
        OR (pr.kind = 'user' AND uc.principal_id IS NULL)
        OR (pr.kind = 'agent' AND ua.principal_id IS NULL))
 ORDER BY ca.id
"""

_UPDATE_SQL = text(
    """
    UPDATE capital_account
       SET cash = 0,
           initial_capital = 0,
           withdrawable_cash = 0
     WHERE id = :account_id
       AND archived_at IS NOT NULL
    """
)

# 清零 = 资金流出账户，补一条账本流水让日终 net_flow 对得上（item 385）。
# dedupe_key 固定到账户，重复执行不会二次记账（部分唯一索引 uq_oms_ledger_dedupe）。
_LEDGER_SQL = text(
    """
    INSERT INTO oms_ledger
           (account_id, trade_date, type, delta_cash, delta_qty, balance_after,
            ref_id, note, dedupe_key)
    SELECT :account_id, :trade_date, 'writeoff', :delta_cash, 0, 0,
           NULL, :note, :dedupe_key
     WHERE NOT EXISTS (
           SELECT 1 FROM oms_ledger WHERE dedupe_key = :dedupe_key
     )
    """
)


@dataclass(frozen=True, slots=True)
class Candidate:
    account_id: UUID
    name: str
    contest_id: int | None
    source: str
    principal_id: UUID
    owner_agent_id: UUID | None
    initial_capital: Decimal
    cash: Decimal
    frozen_cash: Decimal
    withdrawable_cash: Decimal
    archived_at: datetime
    principal_kind: str | None
    principal_name: str | None
    agent_name: str | None
    owner_user_id: UUID | None
    owner_principal_id: UUID | None
    pool_principal_id: UUID | None

    @property
    def owner_display(self) -> str:
        if self.principal_kind is None:
            return "principal 行不存在"
        if self.principal_kind == "user" and self.pool_principal_id is None:
            return f"用户 principal {self.principal_id} 无本金池"
        return f"agent {self.agent_name or self.principal_name or '?'} 无 owner_user"


@dataclass(frozen=True, slots=True)
class WriteoffResult:
    account_id: UUID
    audit_id: int
    trace_id: str
    cash_before: Decimal
    initial_capital_before: Decimal
    withdrawable_cash_before: Decimal
    ledger_written: bool


def _to_decimal(value: object) -> Decimal:
    return Decimal(str(value if value is not None else 0))


def _row_to_candidate(mapping) -> Candidate:
    return Candidate(
        account_id=mapping["id"],
        name=mapping["name"],
        contest_id=mapping["contest_id"],
        source=mapping["source"],
        principal_id=mapping["principal_id"],
        owner_agent_id=mapping["owner_agent_id"],
        initial_capital=_to_decimal(mapping["initial_capital"]),
        cash=_to_decimal(mapping["cash"]),
        frozen_cash=_to_decimal(mapping["frozen_cash"]),
        withdrawable_cash=_to_decimal(mapping["withdrawable_cash"]),
        archived_at=mapping["archived_at"],
        principal_kind=mapping["principal_kind"],
        principal_name=mapping["principal_name"],
        agent_name=mapping["agent_name"],
        owner_user_id=mapping["owner_user_id"],
        owner_principal_id=mapping["owner_principal_id"],
        pool_principal_id=mapping["pool_principal_id"],
    )


async def load_candidates(session: AsyncSession, *, lock: bool) -> list[Candidate]:
    sql = text(_CANDIDATE_SQL + ("\n   FOR UPDATE OF ca" if lock else ""))
    rows = (await session.execute(sql)).all()
    return [_row_to_candidate(row._mapping) for row in rows]


def _money(value: Decimal) -> str:
    return f"{value.quantize(Decimal('0.01')):,.2f}"


def render(rows: list[Candidate], *, apply: bool) -> str:
    mode = "apply（会写库）" if apply else "只读"
    lines = [f"孤儿比赛账户余额清零 · {mode}：{len(rows)} 个账户"]
    for row in rows:
        lines.append("")
        lines.append(f"[candidate] account={row.account_id} name={row.name!r}")
        lines.append(
            f"    contest={row.contest_id} source={row.source} "
            f"principal={row.principal_id} archived_at={row.archived_at.isoformat()}"
        )
        lines.append(
            f"    归属={row.owner_display} owner_agent={row.owner_agent_id} "
            f"owner_user={row.owner_user_id}"
        )
        lines.append(
            f"    cash={_money(row.cash)} frozen={_money(row.frozen_cash)} "
            f"withdrawable={_money(row.withdrawable_cash)} "
            f"initial_capital={_money(row.initial_capital)}"
        )
    if rows:
        lines.append("")
        lines.append(
            f"合计：cash {_money(sum((r.cash for r in rows), ZERO))}"
            f" / initial_capital {_money(sum((r.initial_capital for r in rows), ZERO))}"
            f" / withdrawable {_money(sum((r.withdrawable_cash for r in rows), ZERO))}"
        )
    return "\n".join(lines)


async def apply_writeoff(targets: list[Candidate], *, backup_file: Path) -> list[WriteoffResult]:
    results: list[WriteoffResult] = []
    wanted = {row.account_id for row in targets}
    writeoff_day = trade_date_of(now_cn())
    async with session_scope() as session:
        # 在事务里重新取并加行锁：值与归属以锁住后读到的为准，防止只读清单之后被改过。
        locked = {row.account_id: row for row in await load_candidates(session, lock=True)}
        missing = wanted - set(locked)
        if missing:
            raise RuntimeError(
                f"候选集在只读清单与加锁重读之间变化，缺少 {sorted(map(str, missing))}，"
                "已中止，请重新核对"
            )
        for account_id in wanted:
            row = locked[account_id]
            if row.frozen_cash != ZERO:
                raise RuntimeError(
                    f"account={row.account_id} frozen_cash={row.frozen_cash}，"
                    "有冻结资金说明还有在途委托，中止清零"
                )
            updated = await session.execute(_UPDATE_SQL, {"account_id": row.account_id})
            if updated.rowcount != 1:
                raise RuntimeError(f"account={row.account_id} 更新影响 {updated.rowcount} 行，中止")
            trace_id = f"writeoff-orphan-contest:{uuid4().hex}"
            ledger_written = False
            if row.cash != ZERO:
                dedupe_key = f"writeoff:{row.account_id}"
                ledger = await session.execute(
                    _LEDGER_SQL,
                    {
                        "account_id": row.account_id,
                        "trade_date": writeoff_day,
                        "delta_cash": -row.cash,
                        "note": f"{WRITEOFF_REASON}; balance writeoff {_money(row.cash)}",
                        "dedupe_key": dedupe_key,
                    },
                )
                ledger_written = ledger.rowcount == 1
            audit = await record(
                session,
                AuditRecord(
                    actor_type=WRITEOFF_ACTOR_TYPE,
                    actor_id=WRITEOFF_ACTOR_ID,
                    action=WRITEOFF_ACTION,
                    subject_type="account",
                    subject_id=str(row.account_id),
                    trace_id=trace_id,
                    result="success",
                    detail={
                        "reason": WRITEOFF_REASON,
                        "backup_file": str(backup_file),
                        "contest_id": row.contest_id,
                        "principal_id": str(row.principal_id),
                        "owner_agent_id": (str(row.owner_agent_id) if row.owner_agent_id else None),
                        "owner_user_id": (str(row.owner_user_id) if row.owner_user_id else None),
                        "account_name": row.name,
                        "cash_before": str(row.cash),
                        "cash_after": "0.00",
                        "initial_capital_before": str(row.initial_capital),
                        "initial_capital_after": "0.00",
                        "withdrawable_cash_before": str(row.withdrawable_cash),
                        "withdrawable_cash_after": "0.00",
                        "frozen_cash": str(row.frozen_cash),
                        "ledger_type": "writeoff" if ledger_written else None,
                    },
                ),
            )
            results.append(
                WriteoffResult(
                    account_id=row.account_id,
                    audit_id=audit.id,
                    trace_id=trace_id,
                    cash_before=row.cash,
                    initial_capital_before=row.initial_capital,
                    withdrawable_cash_before=row.withdrawable_cash,
                    ledger_written=ledger_written,
                )
            )
    return results


def render_results(results: list[WriteoffResult]) -> str:
    lines = [f"已清零 {len(results)} 个账户（每笔一条审计）："]
    for item in results:
        lines.append(
            f"  ✓ account={item.account_id} cash {_money(item.cash_before)} → 0.00"
            f" | initial {_money(item.initial_capital_before)} → 0.00"
            f" | withdrawable {_money(item.withdrawable_cash_before)} → 0.00"
            f" | ledger={'writeoff' if item.ledger_written else '未写（现金本就是 0）'}"
            f" | audit_id={item.audit_id} trace={item.trace_id}"
        )
    return "\n".join(lines)


async def _main(*, apply: bool, backup_file: Path | None, only: set[UUID]) -> int:
    if apply:
        if backup_file is None:
            print("--apply 必须同时给 --backup-file（本次清零的备份文件）")
            return 2
        if not backup_file.is_file() or backup_file.stat().st_size == 0:
            print(f"备份文件不存在或为空：{backup_file}")
            return 2

    async with session_scope() as session:
        rows = await load_candidates(session, lock=False)

    print(render(rows, apply=apply))
    if only:
        missing = only - {row.account_id for row in rows}
        if missing:
            print(f"\n--account-id 里有 {len(missing)} 个不在候选清单：{sorted(map(str, missing))}")
            print("候选集与授权清单对不上，已中止。")
            return 2
        rows = [row for row in rows if row.account_id in only]
        print(f"\n按 --account-id 限定为 {len(rows)} 个账户。")
    if not apply:
        print("\n[只读] 未写库。确认清单无误后加 --apply --backup-file <备份> 执行清零。")
        return 0
    if not rows:
        print("\n没有需要清零的账户。")
        return 0

    results = await apply_writeoff(rows, backup_file=backup_file)
    print()
    print(render_results(results))
    return 0


async def _run(*, apply: bool, backup_file: Path | None, only: set[UUID]) -> int:
    try:
        return await _main(apply=apply, backup_file=backup_file, only=only)
    finally:
        await dispose_engine()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="孤儿比赛账户余额清零（默认只读）")
    parser.add_argument("--apply", action="store_true", help="真清零并写审计")
    parser.add_argument(
        "--backup-file",
        type=Path,
        default=None,
        help="--apply 前必须提供的备份文件（pg_dump -Fc）",
    )
    parser.add_argument(
        "--account-id",
        type=UUID,
        action="append",
        default=[],
        metavar="UUID",
        help=(
            "只清零这些账户（可重复；须全部命中候选清单，否则整次中止）。"
            "不给则清零全部候选。用于把一次授权精确限制在被点名的那几个账户上。"
        ),
    )
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    return asyncio.run(
        _run(
            apply=args.apply,
            backup_file=args.backup_file,
            only=set(args.account_id),
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
