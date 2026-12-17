"""ORM 列类型别名：全项目统一精度口径，见 `docs/data-model.md` §约定。

- 金额 `Numeric(18,2)`、价格 `Numeric(10,3)`、比例 `Numeric(7,4)`、仓位/上限 `Numeric(5,4)`
- 时间一律 `timestamptz`（带时区），交易日一律 `date`
"""
from __future__ import annotations

from sqlalchemy import BigInteger, DateTime, Numeric, SmallInteger, Text

# 主键 / 计数
ID = BigInteger
SMALLINT = SmallInteger()

# 文本（不设长度上限：A股名称、资讯标题、payload 说明都不适合硬截断）
TEXT = Text()

# 时间：timestamptz
TZ = DateTime(timezone=True)

# 数值精度
PRICE = Numeric(10, 3)       # 价格：17.350
AMOUNT = Numeric(18, 2)      # 金额：成交额 / 资金 / 费用
RATIO = Numeric(7, 4)        # 比例：涨跌幅 0.0512 = +5.12%
# 相对偏差：分子分母都可能趋零，比值可到千级（上游 -5e8 vs 本地 -5e5 → 1000+）；
# 用 `RATIO(7,4)` 存 sector_flow_recon 会在上游趋零时 `numeric field overflow`。
REL_DIFF = Numeric(12, 4)
PCT = Numeric(5, 4)          # 仓位/阈值上限：0.2000 = 20%
CONFIDENCE = Numeric(4, 3)   # 置信度：0.850
