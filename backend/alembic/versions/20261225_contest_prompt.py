"""contest.prompt_version / prompt_text：把本场提示词版本绑定在比赛行上

item 160（owner 2026-11-24）：开赛时要给每个参赛 agent 下发一条结构化通知
（比赛名 / 起止 / 比赛账户 / 报名费 / 规则摘要）+ 一版提示词。提示词模板放代码
（`app/competition/domain/contest_prompt.py`，git 就是版本历史），**快照落在比赛行**：
`prompt_version` 记版本号，`prompt_text` 记渲染后的全文。

为什么存全文而不是只存版本号：agent 必须读到「本场创建时那一版」，模板升级不能
悄悄改掉已开赛比赛的规则；只存版本号还得保证旧版本模板永久可寻址，反而更重。
两列都可空：存量赛事创建时还没有这个字段，首次开赛下发时补绑；空值就是「未绑定」，
不冒充最新版。

Revision ID: 20261225_contest_prompt
Revises: 20261224_sector_flow_recon
Create Date: 2026-11-24 17:10:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20261225_contest_prompt"
down_revision: str | None = "20261224_sector_flow_recon"
branch_labels = None
depends_on = None

_TABLE = "contest"
_COLUMNS = ("prompt_version", "prompt_text")


def _offline() -> bool:
    """`alembic upgrade --sql` 没有可反省的连接，只能按规范前态直出语句。"""
    return bool(op.get_context().as_sql)


def _columns() -> set[str]:
    return {col["name"] for col in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    if _offline():
        op.add_column(_TABLE, sa.Column("prompt_version", sa.Integer(), nullable=True))
        op.add_column(_TABLE, sa.Column("prompt_text", sa.Text(), nullable=True))
        return
    existing = _columns()
    for name in _COLUMNS:
        if name in existing:
            continue
        if name == "prompt_version":
            op.add_column(_TABLE, sa.Column(name, sa.Integer(), nullable=True))
        else:
            op.add_column(_TABLE, sa.Column(name, sa.Text(), nullable=True))


def downgrade() -> None:
    if _offline():
        for name in _COLUMNS:
            op.drop_column(_TABLE, name)
        return
    existing = _columns()
    for name in _COLUMNS:
        if name in existing:
            op.drop_column(_TABLE, name)
