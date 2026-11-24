"""run_token_usage: 运行账记真 token 用量 + 房间维度（item 111 / S1 成本计量）

为什么加这几列：`run_record.token_used` 一直是 0——装着的 listener 是 0.4.0，收尾时不带
`token_used`，服务端只能落默认值 0；于是「按 agent 日限额」永远看不到消耗，闸门形同虚设。
这一列组把「这一轮到底烧了多少」变成可核对的事实：

- `token_measured`：这一轮有没有真拿到 CLI 自报的 usage。**0 不等于没有消耗**——超时收尸、
  listener 没上报、老 CLI 不报 usage 的轮次都是「未计量」，区分开才不会把「不知道」当成
  「没花钱」（`docs/agent-bridge.md` §成本）。
- `token_input/output/cache_read/cache_write`：拆开存。两家 CLI 的 cache 语义相反（Anthropic
  的 input 不含缓存命中、OpenAI 的 cached 是 input 的子集），合成一个数就再也拆不回来了。
- `token_billed`：真正计入预算的分子 = 计量值，或未计量时按配置的每次估算值
  （`budget.unmeasured_run_tokens`）。预算只用这一列求和，历史行回填成 `token_used`。
- `room_id`：群聊轮从 `human.directive` 载荷的 `room_id` 带下来，单 room 日限额靠它汇总。

Revision ID: 20261226_run_token_usage
Revises: 20261225_security_float_shares
Create Date: 2026-11-24 18:20:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "20261226_run_token_usage"
down_revision: str | None = "20261225_security_float_shares"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "run_record",
        sa.Column(
            "token_measured",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    for name in ("token_input", "token_output", "token_cache_read", "token_cache_write"):
        op.add_column(
            "run_record",
            sa.Column(name, sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        )
    op.add_column(
        "run_record",
        sa.Column("token_billed", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "run_record",
        sa.Column("usage_source", sa.Text(), nullable=False, server_default=sa.text("''")),
    )
    op.add_column("run_record", sa.Column("room_id", sa.BigInteger(), nullable=True))

    # 历史行里 token_used 是唯一有过的计量值（实测全是 0，但别人部署过的库可能不是）
    op.execute(
        "UPDATE run_record SET token_billed = token_used, token_input = token_used "
        "WHERE token_used > 0"
    )
    # 房间维度按天汇总：单 room 日限额要扫「某房间今天的所有 run」
    op.create_index(
        "ix_run_record_room_started", "run_record", ["room_id", "started_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_run_record_room_started", table_name="run_record")
    for name in (
        "room_id",
        "usage_source",
        "token_billed",
        "token_cache_write",
        "token_cache_read",
        "token_output",
        "token_input",
        "token_measured",
    ):
        op.drop_column("run_record", name)
