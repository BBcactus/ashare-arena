"""role_kind: 角色类型 + 非交易硬闸的字段（item 111 / S2）

为什么加这几列：`role` 过去只是**交易授权模板**（mandate + 打法白名单），20 个预设全是
交易风格。要接研究 / 风控 / 复盘这类「不交易的角色」，只加标签等于只改了提示词——agent
照样能下单。这一列组把「角色能不能交易」变成数据库里可判定的事实：

- `kind`：trading / research / risk / review。存量 20 个预设一律回填 trading，
  **行为不变**；新增角色默认也是 trading（老 API 调用方不传即老语义）。
- `capabilities`：能力清单（`market.read` / `account.read` / `trading.write` /
  `strategy.read` / `strategy.write`，`*`=全量）。MCP `tools/list` 按它过滤，
  非交易角色看不到 `order_*`。
- `trading_enabled`：是否允许开仓。与 `capabilities` 是**与**关系，两个都满足才放行
  （`app/shared/kernel/capabilities.py:can_trade`）。
- `budget` / `run_profile` / `output_contract`：S2 先落字段与默认档案（跑一轮的预算、
  怎么跑、交付什么），S3 才按 kind 真正执行这些档案。

服务端默认值刻意取「历史行为」：`trading_enabled=true`、`capabilities=["*"]`。升级瞬间
没有任何存量 agent 因为新闸门被挡；禁交易必须由角色显式配置。

Revision ID: 20261227_role_kind
Revises: 20261226_run_token_usage
Create Date: 2026-11-24 18:50:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261227_role_kind"
down_revision: str | None = "20261226_run_token_usage"
branch_labels = None
depends_on = None

#: 交易角色的默认 run_profile / output_contract，与
#: `app/strategy/domain/role_profile.py:default_profile("trading")` 逐字一致。
_TRADING_RUN_PROFILE = (
    """'{"run_timeout_seconds": 900, "max_wakes_per_day": 96, "max_run_tokens": null, """
    """"checkpoint_required": false, "resume_limit": 0, "model": null}'::jsonb"""
)
_TRADING_OUTPUT_CONTRACT = (
    """'{"deliverable": "trade_decision", "format": "json", """
    """"sections": ["方向", "仓位", "理由", "止损"], "requires_evidence": true}'::jsonb"""
)


def upgrade() -> None:
    op.add_column(
        "role",
        sa.Column("kind", sa.Text(), nullable=False, server_default=sa.text("'trading'")),
    )
    op.add_column(
        "role",
        sa.Column(
            "capabilities",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("""'["*"]'::jsonb"""),
        ),
    )
    op.add_column(
        "role",
        sa.Column(
            "trading_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
    )
    for name in ("budget", "run_profile", "output_contract"):
        op.add_column(
            "role",
            sa.Column(
                name,
                postgresql.JSONB(),
                nullable=False,
                server_default=sa.text("'{}'::jsonb"),
            ),
        )

    # 存量行（20 个预设 + 用户自建角色）一律按交易角色回填档案：只加字段不改行为。
    op.execute(
        "UPDATE role SET run_profile = "
        + _TRADING_RUN_PROFILE
        + ", output_contract = "
        + _TRADING_OUTPUT_CONTRACT
        + " WHERE kind = 'trading'"
    )


def downgrade() -> None:
    for name in (
        "output_contract",
        "run_profile",
        "budget",
        "trading_enabled",
        "capabilities",
        "kind",
    ):
        op.drop_column("role", name)
