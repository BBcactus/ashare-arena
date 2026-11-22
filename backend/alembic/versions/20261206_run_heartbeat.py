"""run_record: 心跳存活判定（last_heartbeat_at）

「agent 卡死」的判据从「30 分钟盲定时器」改成「listener 心跳报活 + 90 秒宽限 +
6 小时硬上限」（`docs/agent-bridge.md` §5）：listener 每 30 秒心跳时顺带自报本机
在跑的 run_id，服务端给这些 run 打 `last_heartbeat_at`，reaper 只在心跳过期时才代关。

存量 running 行补成 `started_at`：不补的话它们 `last_heartbeat_at` 为 NULL，心跳判据
不成立，只能等 6 小时硬上限——升级瞬间这批 run 会突然「多活 6 小时」。

部分索引（`WHERE state = 'running'`）：reaper 只查 running 行，全表索引是浪费。

Revision ID: 20261206_run_heartbeat
Revises: 20261205_notification_admin
Create Date: 2026-11-22 23:40:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20261206_run_heartbeat"
# 与 `20261206_audit_actor_type` 同批开发，两条迁移都从 `20261205_notification_admin`
# 分叉的话合并后是双头。接在审计归并之后。
down_revision: str | None = "20261206_audit_actor_type"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "run_record",
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True),
    )
    # 存量 running 行补成 started_at，否则升级瞬间全部落进硬上限
    op.execute("UPDATE run_record SET last_heartbeat_at = started_at WHERE state = 'running'")
    op.execute(
        "CREATE INDEX ix_run_record_running_heartbeat "
        "ON run_record (last_heartbeat_at) WHERE state = 'running'"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_run_record_running_heartbeat")
    op.drop_column("run_record", "last_heartbeat_at")
