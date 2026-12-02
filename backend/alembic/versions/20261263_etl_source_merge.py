"""Merge legacy `etl_source` into `source` before dropping it (P5.7 137 回流).

137 侧的 `kline_daily` / `index_kline` 在 P3.1 之前用手工 `ALTER` 加过
`etl_source` 列，develop 的 `20261261_market_data_provenance` 加的是 `source`。
如果直接跑 develop 迁移再手工删 `etl_source`，11-30 / 12-01 的值会留在被删的
列里（137 已发生：11147 行 `source` 为 NULL）。

本迁移把「搬值」和「删列」放进同一个一次性动作：

1. 仅当表上还存在 `etl_source` 时，`UPDATE ... SET source = etl_source
   WHERE source IS NULL AND etl_source IS NOT NULL`——只补空洞，不覆盖
   develop 侧已经写入的真实来源；
2. 然后在同一条迁移里 `DROP COLUMN etl_source`。

没有 `etl_source` 的环境（develop / 全新库）是 no-op；列已不存在时 inspector
直接跳过，重复执行安全。`source` 保持 `TEXT NULL`：历史行来源未知就是 NULL，
**不用 `mixed-backfill` 之类的兜底值冒充来源**；新数据由 `upsert_*` 写入真实源
（eastmoney / tencent / sina）。补 amount 空洞也不改 `source`（见
`docs/data-model.md` 的 kline_daily 写入策略）。

downgrade 重建 `etl_source` 并把 `source` 拷回去，只用于回滚，不产生新语义。
"""
import sqlalchemy as sa
from sqlalchemy.engine import Connection

from alembic import op

revision = "20261263_etl_source_merge"
down_revision = "20261262_market_data_gap"
branch_labels = None
depends_on = None

#: 137 侧手工加过 `etl_source` 的两张表（设计稿 H4）。
ETL_SOURCE_TABLES = ("kline_daily", "index_kline")


def _columns(bind: Connection, table: str) -> set[str]:
    """表上的列名；表不存在时返回空集（迁移跑在缺表的库上也不该炸）。"""
    inspector = sa.inspect(bind)
    if not inspector.has_table(table):
        return set()
    return {column["name"] for column in inspector.get_columns(table)}


def merge_etl_source(
    bind: Connection,
    tables: tuple[str, ...] = ETL_SOURCE_TABLES,
) -> list[str]:
    """把 `etl_source` 的值并进 `source` 再删列；返回真正处理过的表。

    拆成独立函数是为了能在一个临时表上做幂等单测，不用碰真实行情表。
    """
    merged: list[str] = []
    for table in tables:
        columns = _columns(bind, table)
        if "etl_source" not in columns:
            continue
        if "source" in columns:
            bind.execute(
                sa.text(
                    f'UPDATE "{table}" SET source = etl_source '
                    "WHERE source IS NULL AND etl_source IS NOT NULL"
                )
            )
        else:  # pragma: no cover - 20261261 已保证 source 存在；仅防御性分支
            bind.execute(sa.text(f'ALTER TABLE "{table}" RENAME COLUMN etl_source TO source'))
            merged.append(table)
            continue
        bind.execute(sa.text(f'ALTER TABLE "{table}" DROP COLUMN etl_source'))
        merged.append(table)
    return merged


def upgrade() -> None:
    merge_etl_source(op.get_bind())


def downgrade() -> None:
    bind = op.get_bind()
    for table in ETL_SOURCE_TABLES:
        columns = _columns(bind, table)
        if "etl_source" in columns or "source" not in columns:
            continue
        bind.execute(sa.text(f'ALTER TABLE "{table}" ADD COLUMN etl_source TEXT'))
        bind.execute(
            sa.text(f'UPDATE "{table}" SET etl_source = source WHERE source IS NOT NULL')
        )
