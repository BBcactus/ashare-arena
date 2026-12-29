"""交易账务 / 投递账本库内 CHECK 约束（数据一致性 P2-6）。

**为什么不走 NOT VALID + VALIDATE**：迁移在单个事务里跑（`env.py` 按事务设置
`lock_timeout`），`ADD CONSTRAINT ... NOT VALID` 与 `VALIDATE CONSTRAINT` 放在同事务
等于仍然持 `ACCESS EXCLUSIVE` 锁到提交，拿不到「先放行新写入」的好处；拆成
autocommit 两段又会在校验失败时留下「约束已 NOT VALID 建好、alembic 版本没前进」
的半成品。这里的表都是模拟盘量级（`oms_order` / `oms_trade` / `oms_position` 等），
直接 `ADD CONSTRAINT` 一次扫表校验；存量若有脏数据会让本 revision 的 **30 条 CHECK
整条原子回滚**（不会留下半套约束），升级前先跑
`python -m scripts.reconcile_trading_invariants` 预检、低峰窗口执行（见
`docs/deployment.md` §四·补 §6）。

**回滚边界与失败恢复（P2-1）**：本 revision 的 CHECK 原子回滚，但前一条
`20261296_retention_indexes` 的 3 个 `CREATE INDEX CONCURRENTLY` 在
`autocommit_block()` 里**已经提交**，且 `env.py` 未开启 `transaction_per_migration`，
所以失败后 `alembic_version` 停在 **`20261295_cred_version_split`**。清理脏行后直接重跑
`alembic upgrade head` 会在 20261296 撞 `relation "ix_..." already exists`。按
`docs/deployment.md` §四·补 的通用 autocommit_block 恢复步骤走：

    alembic stamp 20261296_retention_indexes   # 索引已确认存在（见 runbook 第 2/3 步）
    alembic upgrade head                       # 续跑 20261297 的 CHECK
    alembic check                              # 应输出 No new upgrade operations detected

**为什么只有 30 条**：`capital_account` 上的 `frozen_cash <= cash` 与
`withdrawable_cash >= 0` 会误拦合法的满仓买单部分成交——下单冻结的 `est_fee` 在成交时
按剩余量**等比**解冻，而首笔成交把最低佣金 5 元**一次性**计入 `fee_delta`，当可用资金
已被这笔委托吃光时，部分成交后 `frozen_cash > cash`、`withdrawable_cash = cash -
frozen_cash < 0` 是修复前就合法的账面中间态；`withdrawable_cash` 只保留为对账观测
（`scripts.reconcile_trading_invariants` 的 `withdrawable_vs_cash`），不落 CHECK。

**约束清单与理由见 `docs/data-model.md` §「库内 CHECK 与对账不变量（数据一致性 P2-6）」**。
命名约定 `ck_%(table_name)s_%(constraint_name)s` 会自动补 `ck_<table>_` 前缀，
所以传给 `op.create_check_constraint` 的是裸名（传全名会双前缀，见 `20261206_audit_actor_type`）。

Revision ID: 20261297_trading_checks
Revises: 20261296_retention_indexes
"""
from __future__ import annotations

from alembic import op

revision = "20261297_trading_checks"
down_revision = "20261296_retention_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ---- capital_account：现金/冻结非负（`frozen_cash <= cash` 与 `withdrawable_cash
    # >= 0` 不落 CHECK：满仓买单部分成交时首笔最低佣金与等比解冻之差会产生合法的
    # `frozen_cash > cash` / 负 `withdrawable_cash` 中间态，见头注释与 §12.2）----
    op.create_check_constraint("cash_non_negative", "capital_account", "cash >= 0")
    op.create_check_constraint(
        "frozen_cash_non_negative", "capital_account", "frozen_cash >= 0"
    )

    # ---- oms_position：数量非负、可卖 ≤ 总量、冻结 ≤ 可卖 ----
    op.create_check_constraint(
        "qty_total_non_negative", "oms_position", "qty_total >= 0"
    )
    op.create_check_constraint(
        "qty_available_non_negative", "oms_position", "qty_available >= 0"
    )
    op.create_check_constraint(
        "frozen_qty_non_negative", "oms_position", "frozen_qty >= 0"
    )
    op.create_check_constraint(
        "available_within_total", "oms_position", "qty_available <= qty_total"
    )
    op.create_check_constraint(
        "frozen_within_available", "oms_position", "frozen_qty <= qty_available"
    )

    # ---- oms_order：正数量/正价格、成交累计自洽、枚举合法 ----
    op.create_check_constraint("qty_positive", "oms_order", "qty > 0")
    op.create_check_constraint("price_positive", "oms_order", "price > 0")
    op.create_check_constraint(
        "filled_qty_non_negative", "oms_order", "filled_qty >= 0"
    )
    op.create_check_constraint(
        "filled_qty_within_qty", "oms_order", "filled_qty <= qty"
    )
    op.create_check_constraint(
        "filled_amount_non_negative", "oms_order", "filled_amount >= 0"
    )
    op.create_check_constraint("est_fee_non_negative", "oms_order", "est_fee >= 0")
    op.create_check_constraint(
        "side_valid", "oms_order", "side IN ('buy', 'sell')"
    )
    op.create_check_constraint(
        "status_valid",
        "oms_order",
        "status IN ('submitted', 'partial', 'filled', 'cancelled', 'expired')",
    )

    # ---- oms_trade：金额 = round(价格×数量,2)、费用合计 = 三项之和、枚举合法 ----
    op.create_check_constraint("qty_positive", "oms_trade", "qty > 0")
    op.create_check_constraint("price_positive", "oms_trade", "price > 0")
    op.create_check_constraint(
        "amount_matches_price_qty",
        "oms_trade",
        "amount = round(price * qty, 2)",
    )
    op.create_check_constraint(
        "commission_non_negative", "oms_trade", "commission >= 0"
    )
    op.create_check_constraint(
        "stamp_tax_non_negative", "oms_trade", "stamp_tax >= 0"
    )
    op.create_check_constraint(
        "transfer_fee_non_negative", "oms_trade", "transfer_fee >= 0"
    )
    op.create_check_constraint(
        "fee_sum", "oms_trade", "fee = commission + stamp_tax + transfer_fee"
    )
    op.create_check_constraint(
        "side_valid", "oms_trade", "side IN ('buy', 'sell')"
    )
    op.create_check_constraint(
        "match_type_valid",
        "oms_trade",
        "match_type IN ('continuous', 'open_auction')",
    )

    # ---- event_delivery：状态/投递方式枚举、重试计数合法 ----
    op.create_check_constraint(
        "status_valid",
        "event_delivery",
        "status IN ('delivered', 'claimed', 'consumed', 'acked', 'skipped', 'failed')",
    )
    op.create_check_constraint(
        "mode_valid",
        "event_delivery",
        "mode IN ('subscription', 'targeted', 'broadcast', 'replay', 'manual')",
    )
    op.create_check_constraint(
        "attempts_non_negative", "event_delivery", "attempts >= 0"
    )
    op.create_check_constraint(
        "max_attempts_positive", "event_delivery", "max_attempts > 0"
    )

    # ---- user_capital：本金池金额非负 ----
    op.create_check_constraint(
        "total_capital_non_negative", "user_capital", "total_capital >= 0"
    )
    op.create_check_constraint(
        "available_capital_non_negative", "user_capital", "available_capital >= 0"
    )


def downgrade() -> None:
    op.drop_constraint("available_capital_non_negative", "user_capital", type_="check")
    op.drop_constraint("total_capital_non_negative", "user_capital", type_="check")

    op.drop_constraint("max_attempts_positive", "event_delivery", type_="check")
    op.drop_constraint("attempts_non_negative", "event_delivery", type_="check")
    op.drop_constraint("mode_valid", "event_delivery", type_="check")
    op.drop_constraint("status_valid", "event_delivery", type_="check")

    op.drop_constraint("match_type_valid", "oms_trade", type_="check")
    op.drop_constraint("side_valid", "oms_trade", type_="check")
    op.drop_constraint("fee_sum", "oms_trade", type_="check")
    op.drop_constraint("transfer_fee_non_negative", "oms_trade", type_="check")
    op.drop_constraint("stamp_tax_non_negative", "oms_trade", type_="check")
    op.drop_constraint("commission_non_negative", "oms_trade", type_="check")
    op.drop_constraint("amount_matches_price_qty", "oms_trade", type_="check")
    op.drop_constraint("price_positive", "oms_trade", type_="check")
    op.drop_constraint("qty_positive", "oms_trade", type_="check")

    op.drop_constraint("status_valid", "oms_order", type_="check")
    op.drop_constraint("side_valid", "oms_order", type_="check")
    op.drop_constraint("est_fee_non_negative", "oms_order", type_="check")
    op.drop_constraint("filled_amount_non_negative", "oms_order", type_="check")
    op.drop_constraint("filled_qty_within_qty", "oms_order", type_="check")
    op.drop_constraint("filled_qty_non_negative", "oms_order", type_="check")
    op.drop_constraint("price_positive", "oms_order", type_="check")
    op.drop_constraint("qty_positive", "oms_order", type_="check")

    op.drop_constraint("frozen_within_available", "oms_position", type_="check")
    op.drop_constraint("available_within_total", "oms_position", type_="check")
    op.drop_constraint("frozen_qty_non_negative", "oms_position", type_="check")
    op.drop_constraint("qty_available_non_negative", "oms_position", type_="check")
    op.drop_constraint("qty_total_non_negative", "oms_position", type_="check")

    op.drop_constraint("frozen_cash_non_negative", "capital_account", type_="check")
    op.drop_constraint("cash_non_negative", "capital_account", type_="check")
