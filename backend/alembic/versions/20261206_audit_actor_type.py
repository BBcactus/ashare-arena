"""audit_log: actor_type 归并 human→owner + 两组 CHECK 约束

`docs/observability.md` / `backend/app/shared/infra/models.py` 的口径是
`actor_type ∈ {owner, agent, system, admin}`、`result ∈ {success, rejected, failed}`，
但历史代码写进过文档里不存在的 `human`（真库 193 行），`result` 的注释也漂成了
`ok/denied/error`。两个字段都**没有约束兜着**，所以能一直漂下去。

本迁移做两件事：

1. **归并**：`human` 与 `owner` 是同一个概念（都是「人在平台上操作」），保留文档口径的
   `owner`。归并前真库已有 55 行 `owner`，归并后 `owner` = 55 + 193 = 248 行。
2. **结构防线**：给 `actor_type` / `result` 各加一条 CHECK，以后写错值直接报错，
   而不是静默长出一批「筛不出来」的行（管理端按 `human` 筛会 422）。

**downgrade 不还原数据**：归并是单向的。如果反向 `UPDATE ... WHERE actor_type='owner'`
会把归并前就存在的 55 行真 `owner` 也污染成 `human`——那是比「不还原」更糟的账。

Revision ID: 20261206_audit_actor_type
Revises: 20261205_notification_admin
Create Date: 2026-11-22 23:45:00.000000
"""

from __future__ import annotations

from alembic import op

revision: str = "20261206_audit_actor_type"
down_revision: str | None = "20261205_notification_admin"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 归并：human 与 owner 是同一个概念，保留 owner（文档口径）
    op.execute("UPDATE audit_log SET actor_type = 'owner' WHERE actor_type = 'human'")
    # 结构防线：以后写错值直接报错，而不是静默长出一批筛不出来的行。
    # 名字传裸的——`NAMING_CONVENTION["ck"]` 是 `ck_%(table_name)s_%(constraint_name)s`，
    # 传 `ck_audit_log_actor_type` 会得到 `ck_audit_log_ck_audit_log_actor_type`（双前缀）。
    op.create_check_constraint(
        "actor_type",
        "audit_log",
        "actor_type IN ('owner', 'agent', 'system', 'admin')",
    )
    # 同一类漂移：result 的注释写的是 ok/denied/error，真库是 success/rejected/failed
    op.create_check_constraint(
        "result",
        "audit_log",
        "result IN ('success', 'rejected', 'failed')",
    )


def downgrade() -> None:
    # 与 upgrade 对称：这里同样传裸名，`ck_%(table_name)s_%(constraint_name)s` 会补成
    # `ck_audit_log_result` / `ck_audit_log_actor_type`。传全名会被再补一次前缀，得到
    # 不存在的 `ck_audit_log_ck_audit_log_result`，回滚直接报错。
    op.drop_constraint("result", "audit_log", type_="check")
    op.drop_constraint("actor_type", "audit_log", type_="check")
    # 不还原数据：归并是单向的（见模块 docstring，反向 UPDATE 会污染归并前的 55 行 owner）。
