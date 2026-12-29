"""回填 `agent_account_binding.owner_user_id`（S8）。

为什么：比赛报名自动建账户/绑定的 `_ensure_binding` 过去不写 `owner_user_id`，而
S6 的跨 agent 只读（`scope=owner`）只认这一列（`ix_agent_account_binding_owner`），
不 join `agent` 表——存量比赛账户因此在 `scope=owner` 下永远读不到。

口径：按 `binding.agent_id = agent.id` 回填归属用户；agent 已删或无
`owner_user_id`（平台公共 agent / 历史数据）的行保持 NULL，不放大可见性。
只回填数据，不改 schema。

Revision ID: 20261276_binding_owner_backfill
Revises: 20261275_channel_config_surface
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261276_binding_owner_backfill"
down_revision = "20261275_channel_config_surface"
branch_labels = None
depends_on = None

#: 只动 NULL 行；已是非空的行（用户手工绑定）不覆盖。
_BACKFILL = """
UPDATE agent_account_binding AS b
   SET owner_user_id = a.owner_user_id
  FROM agent AS a
 WHERE b.agent_id = a.id
   AND b.owner_user_id IS NULL
   AND a.owner_user_id IS NOT NULL
"""


def backfill_binding_owner(conn: sa.Connection) -> int:
    """回填 NULL 的绑定归属用户，返回本次更新行数（重复执行为 0）。"""
    return conn.execute(sa.text(_BACKFILL)).rowcount


def upgrade() -> None:
    backfill_binding_owner(op.get_bind())


def downgrade() -> None:
    # 纯数据修正（列可空性未变），无法区分「迁移写进去的」与「本来就有的」，
    # 不做反向清空——清空会误伤用户手工绑定的归属。
    pass
