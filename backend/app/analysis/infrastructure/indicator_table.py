"""`fact_indicator_daily` 的 Core 表定义（读写两侧共用一份列投影）。

列由 `analysis.domain.indicators` 的注册表生成：新增一个指标 = 在注册表加一行配置
+ 一个迁移加列，查询/物化两边都不用改。这里刻意不建 ORM 类——物化是纯批量写，
读侧也只用最小列投影，Core 足够且启动开销更小。

**同时登记进 `Base.metadata`**（item 101）：父表是真实 schema 的一部分，
`alembic check` 要拿它和库比对（注册表加列忘记写迁移时能发现）。分区子表
（`fact_indicator_daily_2024` … `default`）是 `PARTITION OF` 的派生物、列形状永远
跟随父表，由 `alembic/env.py` 在 diff 阶段按 `pg_inherits` + `pg_class.relispartition`
跳过——不是靠名字前缀豁免，父表没登记时照样报漂移。口径见 `docs/data-model.md`。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import (
    Column,
    Date,
    Integer,
    Numeric,
    PrimaryKeyConstraint,
    Table,
    func,
)

from app.analysis.domain.indicators import MATERIALIZED_SPECS
from app.shared.infra.columns import TEXT, TZ
from app.shared.infra.db import Base

#: dtype → 落库类型。`number` 要装成交量级（亿），`ratio` 要装 4 位小数。
INDICATOR_COLUMN_TYPES: dict[str, Any] = {
    "number": Numeric(18, 4),
    "ratio": Numeric(14, 6),
    "int": Integer,
}

#: 与迁移 `20261210_indicator_daily` 的 DDL 逐列对齐：四个元数据列 + 注册表指标列。
#: `postgresql_partition_by` 只是声明（autogenerate 不比对分区策略），保证任何
#: 由 metadata 建表的路径也建出分区父表，不退化成分区缺失的普通表。
FACT_INDICATOR = Table(
    "fact_indicator_daily",
    Base.metadata,
    Column("trade_date", Date, nullable=False),
    Column("code", TEXT, nullable=False),
    Column("data_version", TEXT, nullable=False),
    Column("computed_at", TZ, nullable=False, server_default=func.now()),
    *(
        # 值一律可空：数据不足 min_bars 写 NULL，**不写 0**（见 indicators.py 口径）。
        Column(spec.id, INDICATOR_COLUMN_TYPES[spec.dtype], nullable=True)
        for spec in MATERIALIZED_SPECS
    ),
    PrimaryKeyConstraint("trade_date", "code"),
    postgresql_partition_by="RANGE (trade_date)",
)

#: 物化列名（写库时只写这些 + 四个元数据列）。
INDICATOR_COLUMNS: tuple[str, ...] = tuple(spec.id for spec in MATERIALIZED_SPECS)
