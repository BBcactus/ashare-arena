"""agenda_item.body: owner 在日历上留一件事的正文

item 127（owner 2026-11-24）：用户可以在日历上给自己名下的 agent 留一条事项，到点
真实唤醒它。title（≤40 字）进既有的 `question` 列，正文（≤2000 字）另开一列——不塞
`question`（日历与唤醒提示词都直接展示它，塞进去正文会冒充标题），不塞 `created_by`
（那是机器可读的来源编码，见 `app/agent/domain/agenda_origin.py`）。

`body` 可空：agent 自己排的议程没有正文，存量行也不需要回填。到点派发时随
`agent.agenda_due` 的 payload 带给 agent（`app/agent/application/wake.py`）。

Revision ID: 20261216_owner_agenda_body
Revises: 20261215_agent_playbook_link
Create Date: 2026-11-24 03:20:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20261216_owner_agenda_body"
down_revision: str | None = "20261215_agent_playbook_link"
branch_labels = None
depends_on = None


def _columns() -> set[str]:
    return {col["name"] for col in sa.inspect(op.get_bind()).get_columns("agenda_item")}


def upgrade() -> None:
    if "body" in _columns():
        return
    op.add_column("agenda_item", sa.Column("body", sa.Text(), nullable=True))


def downgrade() -> None:
    if "body" not in _columns():
        return
    op.drop_column("agenda_item", "body")
