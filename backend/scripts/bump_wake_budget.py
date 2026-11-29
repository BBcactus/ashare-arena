"""把存量 `wake_policy.budget` 的 token 上限从旧默认 800k 抬到新默认 100M。

背景（item 110）：`DEFAULT_BUDGET.max_tokens_per_day` 已从 800_000 改成
100_000_000，但 `CreateAgent` 只在**新建** agent 时写默认值，存量行还停在旧值。
这里做一次性数据修正，**不新建 alembic 迁移**（develop 上还有别的分支迁移排队，
新增迁移会撞双头）。

用法（在 `backend/` 下）：
    .venv/Scripts/python.exe -m scripts.bump_wake_budget              # 只读盘点（默认 dry-run）
    .venv/Scripts/python.exe -m scripts.bump_wake_budget --apply      # 真写库

口径：
- 只改 `max_tokens_per_day` **正好等于** `--from-value`（默认 800000）的行；
  缺这个键 = 不设上限，给它补一个数字反而是收紧，不碰；被 owner 单独调过的
  其它值也不碰，避免覆盖人工决策。
- 用 `jsonb_set` 只替换一个键，`max_wakes_per_day` / `coalesce_ms` / `quiet_hours`
  原样保留。
- 幂等：改完再跑一次匹配 0 行；`--apply` 前先打印将改的条数与明细。
- 只读模式在 `READ ONLY` 事务里跑，物理上保证不写库。
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.identity.application.agents import DEFAULT_BUDGET
from app.shared.infra.db import dispose_engine, session_scope

OLD_DEFAULT_TOKENS = 800_000
NEW_DEFAULT_TOKENS = int(DEFAULT_BUDGET["max_tokens_per_day"])

_SELECT_SQL = text(
    """
    SELECT p.agent_id, a.name, p.budget
    FROM wake_policy p
    LEFT JOIN agent a ON a.id = p.agent_id
    WHERE p.budget ->> 'max_tokens_per_day' = :from_value
    ORDER BY p.agent_id
    """
)

_UPDATE_SQL = text(
    """
    UPDATE wake_policy
    SET budget = jsonb_set(budget, '{max_tokens_per_day}', to_jsonb(CAST(:to_value AS bigint)))
    WHERE budget ->> 'max_tokens_per_day' = :from_value
    """
)


@dataclass(frozen=True, slots=True)
class BumpRow:
    agent_id: UUID
    name: str | None
    budget: dict[str, Any]

    @property
    def current(self) -> Any:
        return self.budget.get("max_tokens_per_day")


@dataclass(frozen=True, slots=True)
class BumpReport:
    scanned: int
    rows: list[BumpRow]
    updated: int
    applied: bool
    from_value: int
    to_value: int


def merge_budget(budget: dict[str, Any], to_value: int) -> dict[str, Any]:
    """只替换 token 上限，其它键（唤醒数/合并/静默时段）原样保留。"""
    return {**budget, "max_tokens_per_day": to_value}


async def bump_budget(
    session: AsyncSession,
    *,
    from_value: int = OLD_DEFAULT_TOKENS,
    to_value: int = NEW_DEFAULT_TOKENS,
    apply: bool = False,
) -> BumpReport:
    """盘点（可选写入）存量预算；`apply=False` 时只 select，不产生任何写操作。"""
    if to_value <= from_value:
        raise ValueError(f"--to-value ({to_value}) 必须大于 --from-value ({from_value})")

    result = await session.execute(
        _SELECT_SQL, {"from_value": str(int(from_value))}
    )
    rows = [
        BumpRow(agent_id=row.agent_id, name=row.name, budget=dict(row.budget or {}))
        for row in result
    ]
    if not apply or not rows:
        return BumpReport(
            scanned=len(rows),
            rows=rows,
            updated=0,
            applied=apply,
            from_value=from_value,
            to_value=to_value,
        )

    updated = (
        await session.execute(
            _UPDATE_SQL, {"from_value": str(int(from_value)), "to_value": int(to_value)}
        )
    ).rowcount
    await session.commit()
    return BumpReport(
        scanned=len(rows),
        rows=rows,
        updated=int(updated or 0),
        applied=True,
        from_value=from_value,
        to_value=to_value,
    )


def _print_report(report: BumpReport) -> None:
    print(
        f"wake_policy 扫描：匹配 max_tokens_per_day={report.from_value} 的 "
        f"{len(report.rows)} 行（目标 {report.to_value}）"
    )
    if report.rows:
        print()
        print(f"{'agent_id':<36}  {'name':<24}  {'当前':>12}")
        print(f"{'-' * 36}  {'-' * 24}  {'-' * 12}")
        for row in report.rows:
            name = row.name or "—"
            print(f"{row.agent_id!s:<36}  {name:<24}  {row.current!s:>12}")
        print()
    if not report.applied:
        print(f"dry run: 未写库；确认后加 --apply 改写 {len(report.rows)} 行")
        return
    print(f"已改写 {report.updated} 行")


async def _run(*, from_value: int, to_value: int, apply: bool) -> int:
    try:
        async with session_scope() as session:
            if not apply:
                # 只读事务：即使脚本被改坏也写不进去
                await session.execute(text("SET TRANSACTION READ ONLY"))
            report = await bump_budget(
                session, from_value=from_value, to_value=to_value, apply=apply
            )
            _print_report(report)
        return 0
    finally:
        await dispose_engine()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="把存量 wake_policy 的 max_tokens_per_day 从旧默认抬到新默认"
    )
    parser.add_argument(
        "--from-value",
        type=int,
        default=OLD_DEFAULT_TOKENS,
        help=f"只改正好等于该值的行（默认 {OLD_DEFAULT_TOKENS}）",
    )
    parser.add_argument(
        "--to-value",
        type=int,
        default=NEW_DEFAULT_TOKENS,
        help=f"目标值（默认 {NEW_DEFAULT_TOKENS}）",
    )
    parser.add_argument("--apply", action="store_true", help="真写库；不加则只读盘点")
    args = parser.parse_args()
    try:
        sys.exit(
            asyncio.run(
                _run(
                    from_value=args.from_value,
                    to_value=args.to_value,
                    apply=args.apply,
                )
            )
        )
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
