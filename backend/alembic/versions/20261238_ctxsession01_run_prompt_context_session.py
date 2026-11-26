"""run_prompt：记下这一轮实际用的 CLI 会话 id（item 243 S1b）

运维要回答的第一个问题是「这个 agent 一个会话里发了几轮、其中几次放弃了会话重发全量」。
现有 `session_info`（JSONB 列名 `session`）只有 8 位 prefix（`acp_reuse_id[:8]`），新建
会话那轮还是空的——prefix 只够人在日志里对上号，**不够分组**（8 位前缀的碰撞概率在
「一天几百轮」的量级上不可忽略，而且它无法区分「同一会话的第 3 轮」和「新会话的第 1 轮」）。

所以按 CLI 会话 id 存一列真值（ACP = `session/new` 返回 / `session/load` 成功的 id，
CLI = 本轮 `--resume` 的会话号），并配两个索引：

- `ix_run_prompt_context_session (agent_id, context_session_id, ingested_at DESC)`：
  按会话聚合（轮数 / 全量次数 / 起止时间），也顺手覆盖「某 agent 最近 N 个会话」；
- `ix_run_prompt_batch (batch_id)`：把 prompt 快照 join 回会话事件与聊天消息
  （`agent_conversation_events.batch_id` / `chat_message.batch_id` 同源）。

**只加 nullable 列、不回填**：历史行的真值我们并不知道（当时没记），按 prefix 猜一个
进去等于给审计编数据；NULL 在读侧显示成「未分组（老 listener）」。回滚是纯加法。

Revision ID: 20261238_ctxsession01
Revises: 20261237_watchprice01
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "20261238_ctxsession01"
down_revision: str | None = "20261237_watchprice01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "run_prompt",
        sa.Column("context_session_id", sa.Text(), nullable=True),
    )
    op.create_index(
        "ix_run_prompt_context_session",
        "run_prompt",
        ["agent_id", "context_session_id", sa.text("ingested_at DESC")],
    )
    op.create_index(
        "ix_run_prompt_batch",
        "run_prompt",
        ["batch_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_run_prompt_batch", table_name="run_prompt")
    op.drop_index("ix_run_prompt_context_session", table_name="run_prompt")
    op.drop_column("run_prompt", "context_session_id")
