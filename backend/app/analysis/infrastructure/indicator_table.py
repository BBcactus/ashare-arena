"""`fact_indicator_daily` 的 Core 表定义（读写两侧共用一份列投影）。

列由 `analysis.domain.indicators` 的注册表生成：新增一个指标 = 在注册表加一行配置
+ 一个迁移加列，查询/物化两边都不用改。这里刻意不建 ORM 类——物化是纯批量写，
读侧也只用最小列投影，Core 足够且启动开销更小。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import Date, Integer, Numeric, column, table

from app.analysis.domain.indicators import MATERIALIZED_SPECS
from app.shared.infra.columns import TEXT, TZ

#: dtype → 落库类型。`number` 要装成交量级（亿），`ratio` 要装 4 位小数。
INDICATOR_COLUMN_TYPES: dict[str, Any] = {
    "number": Numeric(18, 4),
    "ratio": Numeric(14, 6),
    "int": Integer,
}

FACT_INDICATOR = table(
    "fact_indicator_daily",
    column("trade_date", Date),
    column("code", TEXT),
    column("data_version", TEXT),
    column("computed_at", TZ),
    *(
        column(spec.id, INDICATOR_COLUMN_TYPES[spec.dtype])
        for spec in MATERIALIZED_SPECS
    ),
)

#: 物化列名（写库时只写这些 + 四个元数据列）。
INDICATOR_COLUMNS: tuple[str, ...] = tuple(spec.id for spec in MATERIALIZED_SPECS)
