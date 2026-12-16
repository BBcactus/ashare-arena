"""quiet_backlog: 静默期普通事件的补看账（owner 2026-12-16）

为什么加这一列：静默时段里被暂缓的普通事件（涨停 / 规则 / 风控通知）只落
`subscription_skip.reason='quiet_hours'`，静默结束后没有任何入口让 agent 看见它们。
补看本身不需要新表——`subscription_skip` 现成的行 + `digest_delivered_at` 就是账；
缺的是「认领到收尾之间」这一步：认领时如果直接标已读，listener 崩了或本轮被回收重投，
这批未读就永久消失了。

所以本轮给模型看过哪些未读条目，记在**运行账**上（`run_record.quiet_backlog`）：

- 认领时写 `{"event_ids": [...], "claimed_at": "..."}`；
- `CompleteWake` 成功关 run 时按它标记 `digest_delivered_at`，并补 `settled_at`
  保留为运行记录（这一轮到底给了模型哪些未读）；
- 认领后崩溃 / 超时收尸 / 失败 / 重投——旧 run 的列被清空，新一轮重新扫，未读不会丢。

可空、无回填、无默认值：历史行都是「没补看过」，语义就是 NULL。

Revision ID: 20261299_quiet_backlog
Revises: 20261298_session_policy
Create Date: 2026-12-16 15:10:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261299_quiet_backlog"
down_revision: str | None = "20261298_session_policy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "run_record",
        sa.Column("quiet_backlog", postgresql.JSONB(none_as_null=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("run_record", "quiet_backlog")
