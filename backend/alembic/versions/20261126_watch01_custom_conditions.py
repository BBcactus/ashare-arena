"""watch_item: 自定义条件 / 命中频率 / 到期时间

补齐「watch 永不触发」的收尾：观察池之前只能判客观涨跌停，没有地方存阈值。

- `conditions`：自定义条件列表（`{"metric","op","value"}`，AND 语义），
  `[]` = 不启用自定义条件，退回客观涨跌停判定（与旧行为一致）。
- `on_trigger`：`every` 每交易日条件仍成立就再发（沿用 per-day dedupe）/
  `once` 只发一次（命中后评估器把 `expires_at` 置为当前时间，命中即自过期）。
- `expires_at`：`<= now` 不再评估。

三列都有默认值，历史行自动落到「客观涨跌停 + every + 不过期」，不需要回填。

Revision ID: 20261126_watch01
Revises: 20261125_userperm01
Create Date: 2026-11-22 09:40:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261126_watch01"
down_revision: str | None = "20261125_userperm01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "watch_item",
        sa.Column(
            "conditions",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.add_column(
        "watch_item",
        sa.Column(
            "on_trigger",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'every'"),
        ),
    )
    op.add_column(
        "watch_item",
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    # 名字只给 "on_trigger"：命名约定 `ck_%(table_name)s_%(constraint_name)s`
    # 会补成 ck_watch_item_on_trigger（传全名会变成 ck_watch_item_ck_watch_item_on_trigger）
    op.create_check_constraint(
        "on_trigger",
        "watch_item",
        "on_trigger in ('every','once')",
    )


def downgrade() -> None:
    op.drop_constraint("on_trigger", "watch_item", type_="check")
    op.drop_column("watch_item", "expires_at")
    op.drop_column("watch_item", "on_trigger")
    op.drop_column("watch_item", "conditions")
