"""item 94：`oms_auction_settlement.id` 对齐模型（uuid → bigint 自增）。

背景：迁移 `20261279_auction_matching` 把 `oms_auction_settlement.id` 建成
`uuid NOT NULL` 且无默认值，而 ORM 模型（`OmsAuctionSettlement`）是
`BigInteger` 自增，`docs/data-model.md` 与 domain 实体也都是 `bigint`。
仓储 `SqlTradingRepository.upsert_auction_settlement` 的 INSERT 不带 id，
全新库上 09:25 竞价结算写台账直接 `NotNullViolation`——成交已提交、台账缺失，
异常冒到任务层。

取舍：**把库对齐模型**（bigint + 序列，与其它 `oms_*` 表的 BIGSERIAL 同口径），
不把模型改成 uuid + `gen_random_uuid()`：
- `docs/data-model.md`、设计文档与 domain `AuctionSettlement.id: int | None`
  写的就是 bigint；改模型要连带改 domain / 文档，还会让这张表成为唯一
  uuid 主键的 `oms_*` 表；
- 纯 SQL 迁移，不 import 应用代码，`alembic upgrade --sql` 离线可跑。

为什么新增迁移而不是改 `20261279_auction_matching`：已合并迁移不可变
（历史只加不改），已经跑过它的库不会重放；改历史文件只会让新旧库分叉。

数据安全：已有行（若存在）保留——新列由序列回填后再换主键；`id` 是纯代理键，
无外键引用，值变化不影响关联数据。downgrade 反向回填随机 uuid，同样不丢行。

历史备注：本迁移落地时，`alembic check` 仍会报告同一基线的其它漂移——
`auction_price` 精度（迁移 12,3 vs 旧模型 PRICE 10,3）、
`ix_oms_auction_settlement_status` 列组合、`ix_oms_order_auction_pending`
索引列，以及 `fact_indicator_daily_*` 分区表差异（当时属本 item 之外的存量债，
见 roadmap #20⑥ 与 item 85 changelog，本迁移不动它们）。这些漂移其后已由
item 101（2026-12-11，见 `docs/changelog.md`）清零：模型对齐库/迁移事实、
分区子表进豁免过滤，清零后门禁 `alembic check` 当时输出
`No new upgrade operations detected.`。其后新增迁移另起的漂移与本迁移文件
无关（门禁现行状态以 CI 实测输出为准）。

Revision ID: 20261283_auction_settlement_id
Revises: 20261282_sector_member_code_idx
"""

from __future__ import annotations

from alembic import op

revision = "20261283_auction_settlement_id"
down_revision = "20261282_sector_member_code_idx"
branch_labels = None
depends_on = None

_PK = "pk_oms_auction_settlement"
_SEQ = "oms_auction_settlement_id_seq"


def upgrade() -> None:
    # 1) 摘主键（它依赖旧的 uuid 列）。
    op.execute(f"ALTER TABLE oms_auction_settlement DROP CONSTRAINT {_PK}")
    # 2) 新 bigint 列 + 序列。序列名按 <table>_<column>_seq 惯例；OWNED BY 让
    #    删列时序列自动跟随删除。先建可空列，已有行按序列回填后再收紧 NOT NULL。
    op.execute("ALTER TABLE oms_auction_settlement ADD COLUMN id_new BIGINT")
    op.execute(f"CREATE SEQUENCE {_SEQ} OWNED BY oms_auction_settlement.id_new")
    op.execute(f"UPDATE oms_auction_settlement SET id_new = nextval('{_SEQ}')")
    op.execute(
        "ALTER TABLE oms_auction_settlement ALTER COLUMN id_new"
        f" SET DEFAULT nextval('{_SEQ}')"
    )
    op.execute("ALTER TABLE oms_auction_settlement ALTER COLUMN id_new SET NOT NULL")
    # 3) 换列并恢复主键（名字与命名约定一致，downgrade 反向复原同一形状）。
    op.execute("ALTER TABLE oms_auction_settlement DROP COLUMN id")
    op.execute("ALTER TABLE oms_auction_settlement RENAME COLUMN id_new TO id")
    op.execute(
        f"ALTER TABLE oms_auction_settlement ADD CONSTRAINT {_PK} PRIMARY KEY (id)"
    )


def downgrade() -> None:
    # 回到 20261279 的形状：uuid NOT NULL、无默认值。已有行保留，随机 uuid 回填。
    op.execute(f"ALTER TABLE oms_auction_settlement DROP CONSTRAINT {_PK}")
    op.execute(
        "ALTER TABLE oms_auction_settlement"
        " ADD COLUMN id_new UUID NOT NULL DEFAULT gen_random_uuid()"
    )
    # 旧 id 列上的序列随 OWNED BY 级联删除。
    op.execute("ALTER TABLE oms_auction_settlement DROP COLUMN id")
    op.execute("ALTER TABLE oms_auction_settlement RENAME COLUMN id_new TO id")
    op.execute("ALTER TABLE oms_auction_settlement ALTER COLUMN id DROP DEFAULT")
    op.execute(
        f"ALTER TABLE oms_auction_settlement ADD CONSTRAINT {_PK} PRIMARY KEY (id)"
    )
