"""audit client (audit_log.client_ip / user_agent) + `audit:log:export` 权限种子

审计三件套（`docs/admin-console.md` §四）的后端底座：

1. `audit_log` 加 `client_ip` / `user_agent` 两列——出事时要能回答「这条操作从哪来的」。
   **可空**：历史行没有这两个值，且 `system` 来源的审计（定时任务、事件重放）本来就
   没有请求。不建索引：没有按 IP 检索的需求，真要查走时间窗 + `detail`。
2. `event(trace_id)` 索引——trace 视图按 `trace_id` 聚合事件，原来这个查询走全表扫描。
3. 给 `operator` / `super_admin` 补 `audit:log:export`：导出是把审计数据搬出系统，
   与 `audit:log:read` 分权（权限点清单见 `docs/admin-console.md` §1.3，但
   `20261120_b7c1d2e3f4a5_admin_auth` 的种子漏了它）。

Revision ID: 20261203_audit_client
Revises: 20261202_drop_capital
Create Date: 2026-11-22 21:30:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261203_audit_client"
down_revision: str | None = "20261202_drop_capital"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EXPORT_PERMISSION = "audit:log:export"
# SQL 片段而不是 Python 元组：`IN ('a','b')` 的字面量写法在只有一条角色时也不会出 `('a',)` 这种错
EXPORT_ROLE_SQL = "'operator', 'super_admin'"


def upgrade() -> None:
    op.add_column("audit_log", sa.Column("client_ip", sa.Text(), nullable=True))
    op.add_column("audit_log", sa.Column("user_agent", sa.Text(), nullable=True))
    op.create_index("ix_event_trace_id", "event", ["trace_id"])
    # 幂等：`@>` 为真说明数组里已有该权限点，不重复追加
    op.execute(
        f"""
        UPDATE admin_role
           SET permissions = permissions || '["{EXPORT_PERMISSION}"]'::jsonb
         WHERE name IN ({EXPORT_ROLE_SQL})
           AND NOT permissions @> '["{EXPORT_PERMISSION}"]'::jsonb
        """
    )


def downgrade() -> None:
    op.execute(
        f"""
        UPDATE admin_role
           SET permissions = permissions - '{EXPORT_PERMISSION}'
         WHERE name IN ({EXPORT_ROLE_SQL})
        """
    )
    op.drop_index("ix_event_trace_id", table_name="event")
    op.drop_column("audit_log", "user_agent")
    op.drop_column("audit_log", "client_ip")
