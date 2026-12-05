"""news 表补 url（原文链接）与 severity（平台分级）

为什么加这两列：
- `url`：三源 parse 时把原文链接丢了，agent 收到 `market.news_flash` 只能看摘要，
  想核对原文得自己去搜。源站给不出稳定地址时留 NULL，不拼假链接。
- `severity`：资讯分级（0=P0 实时推送 / 1=P1 / 2=P2 进资讯批）。与 `topics.level`
  的源站重要度无关，是平台自己的规则，落库才可回溯「为什么这条被实时推了」。
  存量行按 P2 回填（server_default 覆盖，语义是「历史资讯没有升级依据」）。

Revision ID: 20261272_news_url_severity
Revises: 20261271_oms_trigger_quote_id
Create Date: 2026-12-05
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261272_news_url_severity"
down_revision = "20261271_oms_trigger_quote_id"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("news", sa.Column("url", sa.Text(), nullable=True))
    op.add_column(
        "news",
        sa.Column("severity", sa.SmallInteger(), nullable=False, server_default=sa.text("2")),
    )


def downgrade() -> None:
    op.drop_column("news", "severity")
    op.drop_column("news", "url")
