"""声明式盘中策略 S2 六表（item 640：门槛记录 / 影子观测 / 信号 / 代码状态 / 当日状态 / skip 聚合）。

- `strategy_replay_gate`：回放门槛 append-only 记录（版本行 `replay_gate_id` 指向最新一条）。
- `strategy_shadow_observation`：单版本一行累计的影子资格观测（覆盖秒 / 评估数 / 不变量）。
- `strategy_signal`：触发/下单/拒单记录（影子 `mode='shadow'` 先行；唯一 `idempotency_key`）。
- `strategy_code_state`：逐代码 `fire_seq` / 冷却 / 当日代码级计数。
- `strategy_daily_state`：逐版本逐交易日限额计数与覆盖统计。
- `strategy_skip_stat`：未触发原因聚合（`(version_id, trade_date, reason)` 唯一）。

设计口径见 `docs/design/intraday-strategy-execution.md` §8.3。

Revision ID: 20261315_strategy_gate_shadow
Revises: 20261314_strategy_rules
Create Date: 2026-12-25
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261315_strategy_gate_shadow"
down_revision = "20261314_strategy_rules"
branch_labels = None
depends_on = None

_SIGNAL_LEGS = "('b', 's', 'x')"
_SIGNAL_MODES = "('live', 'shadow')"
_SIGNAL_STATUSES = "('claimed', 'shadow', 'placed', 'rejected', 'error')"


def upgrade() -> None:
    op.create_table(
        "strategy_replay_gate",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("rule_id", sa.BigInteger(), nullable=False),
        sa.Column("version_id", sa.BigInteger(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("spec_hash", sa.Text(), nullable=False),
        sa.Column("engine_version", sa.Text(), nullable=False),
        sa.Column("conclusion_allowed", sa.Boolean(), nullable=False),
        sa.Column(
            "exit_count", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "trading_days", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("missing_data_ratio", sa.Numeric(6, 4), nullable=True),
        sa.Column("reason_code", sa.Text(), nullable=True),
        sa.Column("data_fingerprint", sa.Text(), nullable=True),
        sa.Column("request", JSONB(), nullable=False),
        sa.Column("summary", JSONB(), nullable=False),
        sa.Column(
            "warnings", JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False
        ),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by_actor", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["version_id"], ["strategy_rule_version.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_strategy_replay_gate_version",
        "strategy_replay_gate",
        ["version_id", sa.text("id DESC")],
    )

    op.create_table(
        "strategy_shadow_observation",
        sa.Column("version_id", sa.BigInteger(), nullable=False),
        sa.Column("rule_id", sa.BigInteger(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_eval_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_code_tick_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "covered_seconds", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "evaluations", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "triggers", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "triggers_today",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("trade_date", sa.Date(), nullable=True),
        sa.Column(
            "gaps_count", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "invariant_errors",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("qualified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["version_id"], ["strategy_rule_version.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("version_id"),
    )

    op.create_table(
        "strategy_signal",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("version_id", sa.BigInteger(), nullable=False),
        sa.Column("rule_id", sa.BigInteger(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("fire_seq", sa.Integer(), nullable=False),
        sa.Column("leg", sa.Text(), nullable=False),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("order_id", sa.BigInteger(), nullable=True),
        sa.Column("reject_code", sa.Text(), nullable=True),
        sa.Column("ref_price", sa.Numeric(12, 2), nullable=True),
        sa.Column("intent_price", sa.Numeric(12, 2), nullable=True),
        sa.Column("intent_qty", sa.Integer(), nullable=True),
        sa.Column("sizing_pct", sa.Numeric(6, 2), nullable=True),
        sa.Column(
            "features",
            JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "snapshot",
            JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("placed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["version_id"], ["strategy_rule_version.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "idempotency_key", name="uq_strategy_signal_idempotency_key"
        ),
        sa.CheckConstraint(f"leg IN {_SIGNAL_LEGS}", name="ck_strategy_signal_leg"),
        sa.CheckConstraint(f"mode IN {_SIGNAL_MODES}", name="ck_strategy_signal_mode"),
        sa.CheckConstraint(
            f"status IN {_SIGNAL_STATUSES}", name="ck_strategy_signal_status"
        ),
    )
    op.create_index(
        "ix_strategy_signal_version_day",
        "strategy_signal",
        ["version_id", "trade_date", sa.text("id DESC")],
    )
    op.create_index(
        "ix_strategy_signal_account_created",
        "strategy_signal",
        ["account_id", sa.text("created_at DESC")],
    )
    op.create_index(
        "ix_strategy_signal_claimed",
        "strategy_signal",
        ["version_id", "created_at"],
        postgresql_where=sa.text("status = 'claimed'"),
    )

    op.create_table(
        "strategy_code_state",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("version_id", sa.BigInteger(), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=True),
        sa.Column(
            "fire_seq", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "entries_today", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("last_entry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_exit_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_shadow_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["version_id"], ["strategy_rule_version.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("version_id", "code", name="uq_strategy_code_state"),
    )
    op.create_index(
        "ix_strategy_code_state_last_entry",
        "strategy_code_state",
        ["last_entry_at"],
    )

    op.create_table(
        "strategy_daily_state",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("version_id", sa.BigInteger(), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("entries", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("orders", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "rejects_autostop",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "rejects_other", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "evaluations", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "evaluated_codes",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "gap_ticks", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "shadow_evals", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "shadow_triggers",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "duration_ms_total",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "duration_ms_max",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["version_id"], ["strategy_rule_version.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "version_id", "trade_date", name="uq_strategy_daily_state"
        ),
    )

    op.create_table(
        "strategy_skip_stat",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("version_id", sa.BigInteger(), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("first_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sample", JSONB(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["version_id"], ["strategy_rule_version.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "version_id", "trade_date", "reason", name="uq_strategy_skip_stat"
        ),
    )


def downgrade() -> None:
    op.drop_table("strategy_skip_stat")
    op.drop_table("strategy_daily_state")
    op.drop_index(
        "ix_strategy_code_state_last_entry", table_name="strategy_code_state"
    )
    op.drop_table("strategy_code_state")
    op.drop_index("ix_strategy_signal_claimed", table_name="strategy_signal")
    op.drop_index(
        "ix_strategy_signal_account_created", table_name="strategy_signal"
    )
    op.drop_index("ix_strategy_signal_version_day", table_name="strategy_signal")
    op.drop_table("strategy_signal")
    op.drop_table("strategy_shadow_observation")
    op.drop_index(
        "ix_strategy_replay_gate_version", table_name="strategy_replay_gate"
    )
    op.drop_table("strategy_replay_gate")
