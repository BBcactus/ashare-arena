"""candidates 单位统一：seal_pct / turnover 百分数 → ratio（审计 B3/B4/C2）

问题：`candidates.seal_pct` / `candidates.turnover` 存百分数（5.00 = 5%），
而 `zt_pool.seal_ratio` / `zt_pool.turnover_pct` 存 ratio（0.05 = 5%）——
**同名同概念、单位差 100 倍**（`docs/standards/api-contract.md` §5.1.1 明令禁止）。

处置：两列类型 `numeric(9,2)` → `numeric(7,4)`，存量值 ÷100 就地换算；
打分卡出口改走 `_pct_to_ratio`，`ENGINE_VERSION` 升到 `v3`。
换算只做一次（`USING` 子句原子完成），因此本迁移幂等的前提是「只跑一次」——
`alembic_version` 保证这一点；`scripts/backfill_candidates_ratio.py` 提供按交易日
从上游重算的等价回填（结果一致，可对拍）。

回滚：`downgrade()` 把值 ×100 还原成百分数、类型退回 `numeric(9,2)`。
因为 `candidates` 是派生表（每日覆盖写），即使回滚丢精度也可由上游重算，风险可控。

Revision ID: 20261211_candidates_ratio
Revises: 20261210_sprint_pool
Create Date: 2026-11-23 21:45:00.000000
"""

from __future__ import annotations

from alembic import op

revision: str = "20261211_candidates_ratio"
down_revision: str | None = "20261210_sprint_pool"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE candidates "
        "ALTER COLUMN seal_pct TYPE numeric(7, 4) "
        "USING (seal_pct / 100)::numeric(7, 4)"
    )
    op.execute(
        "ALTER TABLE candidates "
        "ALTER COLUMN turnover TYPE numeric(7, 4) "
        "USING (turnover / 100)::numeric(7, 4)"
    )
    # 存量行的单位已经变了，版本号跟着变，避免「v2 的百分数」被误读成 ratio。
    op.execute("UPDATE candidates SET engine_version = 'v3' WHERE engine_version <> 'v3'")


def downgrade() -> None:
    op.execute(
        "ALTER TABLE candidates "
        "ALTER COLUMN turnover TYPE numeric(9, 2) "
        "USING (turnover * 100)::numeric(9, 2)"
    )
    op.execute(
        "ALTER TABLE candidates "
        "ALTER COLUMN seal_pct TYPE numeric(9, 2) "
        "USING (seal_pct * 100)::numeric(9, 2)"
    )
    op.execute("UPDATE candidates SET engine_version = 'v2' WHERE engine_version = 'v3'")
