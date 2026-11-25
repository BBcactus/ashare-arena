"""run_prompt：记录静态段的 system 通道（item 227）

设计见 `docs/prompt-management.md` §5.2。prompt 拆成 static（`## 一、你是谁` /
`## 三、你能用什么工具` / `## 收尾（必须）`）与 dynamic 两段后，static 能走客户端的
system 提示词通道（CLI `--append-system-prompt` / ACP `systemPrompt.mode=append`），
也可能因为客户端不支持而退回 inline。这两个字段回答「这一轮到底走了哪条路、塞了多少字」。

**只加 nullable 列**：老 listener 不传就是 NULL（等价于「没记录通道」，不是 inline），
不回填、不放宽任何唯一约束——历史行的真值我们并不知道，编一个 `inline` 进去比空着更坏。

Revision ID: 20261235_sysprompt01
Revises: 20261234_prompt01
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "20261235_sysprompt01"
down_revision: str | None = "20261234_prompt01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "run_prompt",
        sa.Column("system_channel", sa.Text(), nullable=True),
    )
    op.add_column(
        "run_prompt",
        sa.Column("system_chars", sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("run_prompt", "system_chars")
    op.drop_column("run_prompt", "system_channel")
