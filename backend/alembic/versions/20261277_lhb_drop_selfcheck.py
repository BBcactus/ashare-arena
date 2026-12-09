"""删除 `lhb_stock_stat.inst_gap` / `seat_check` 两列（item 60）

两列是 P12 时代给 `lhb_stock_stat` 加的「自证」校验：`inst_gap` 是采集侧
`lhb_record.buy_inst`（买榜 inst 席位 buy 之和）与从落库席位行重算的同一个和的差，
`seat_check` 是它的 ok/mismatch 标签。item 49 审计确认**全仓无读取方**（REST /
MCP / 前端 / 定时审计都不消费，mismatch 也不会被任何人看到），且只抓 `lhb_seat`
在采集后被单边改动的场景、抓不到上游口径错误——判别力有限，item 60 直接删除。
派生侧写入（`lhb_stats.stock_stats`）与 ORM/领域模型同步移除，本迁移只删列。

downgrade 只把两列按原类型加回，**数据不回填**（`nullable=True`，历史值已随
upgrade 丢弃）：回滚后的库在旧代码眼里两列全 NULL，旧代码本身就能容忍
（`seat_check` 对 NULL 记 ok 的分支、`inst_gap` 允许 NULL）。要恢复历史数值只能
按派生数据重算（`python -m scripts.backfill_lhb_derived --since … --until … --apply`）。
downgrade 加回的列会落在表尾（PG 不支持指定列序），列序与最初定义不同，但对
按列名读写的旧代码无影响。

**运维注记（上线/回滚顺序）**：

1. **应用代码与新迁移须同版本回滚**：旧代码的派生写入 INSERT 仍显式列出
   `inst_gap` / `seat_check`（`sync_repository.replace_lhb_derived`），若先回滚代码
   而库已 upgrade（列已删），下一次龙虎榜派生写入会报 `UndefinedColumn`。回滚时
   先 `alembic downgrade 20261276_binding_owner_backfill` 再回滚应用代码；上线时
   先部署新代码（INSERT 不再列这两列，旧库上照常可写）再 `alembic upgrade`——
   反过来先 upgrade 会让仍在跑的旧代码在下一次派生写入报 `UndefinedColumn`。
2. **DROP COLUMN 持 ACCESS EXCLUSIVE 锁**：`lhb_stock_stat` 是派生小表（真库数百行/
   日），两条 DROP 在单个迁移事务里瞬间完成；仍建议低峰执行，避免与 20:30 重评分
   的整日覆盖写（先删后插）争锁。
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261277_lhb_drop_selfcheck"
down_revision = "20261276_binding_owner_backfill"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_column("lhb_stock_stat", "seat_check")
    op.drop_column("lhb_stock_stat", "inst_gap")


def downgrade() -> None:
    op.add_column(
        "lhb_stock_stat",
        sa.Column("inst_gap", sa.Numeric(precision=18, scale=2), nullable=True),
    )
    op.add_column(
        "lhb_stock_stat",
        sa.Column("seat_check", sa.Text(), nullable=True),
    )
