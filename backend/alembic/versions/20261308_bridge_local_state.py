"""listener 本机只读状态（记忆冲突 / 自建工具清单）随心跳落库（item 621）。

`bridge_channel.local_state`（JSONB，可空）：listener 心跳带上的**本机观测摘要**，
只含路径/文件名/大小/修改时间这类元信息，不含文件正文、不执行本机工具；
服务端只读展示给用户端与 Admin（`docs/agent-memory.md` §7、`docs/agent-listener.md`）。
老 listener 不带这个字段 → 列保持 NULL，行为不变；可空列、无数据回填。

Revision ID: 20261308_bridge_local_state
Revises: 20261307_agent_autonomy
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261308_bridge_local_state"
down_revision = "20261307_agent_autonomy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "bridge_channel",
        sa.Column("local_state", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("bridge_channel", "local_state")
