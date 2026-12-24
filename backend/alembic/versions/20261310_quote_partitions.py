"""`quote_tick` / `quote_book` 按交易日 RANGE 分区（M1a，M1 实时行情流硬前置）。

为什么按现有 `ts` 列分区、不新增 `trade_date` 列：
- 两表主键是 `(code, ts)`，写入用 `ON CONFLICT (code, ts) DO NOTHING` 幂等；PG 分区表
  唯一约束必须包含分区键——按 `ts` 分区可直接保留现有主键/唯一语义，现有查询
  （`ts >= day_start` / `ts BETWEEN ...`）也能按范围裁剪。按 `trade_date` 分区得把
  主键改成 `(code, ts, trade_date)`（唯一语义变弱）并回填、改查询，收益为零。
- `ts` 是 timestamptz，分区边界按 Asia/Shanghai 自然日切（`[D 00:00+08, D+1 00:00+08)`），
  子表 `quote_tick_YYYYMMDD` / `quote_book_YYYYMMDD`。
- 不建 DEFAULT 分区：写错日期必须响亮报错，不落进永远清不掉的兜底分区。运行期写入前
  由 `ensure_quote_partitions` 保证当日分区存在（并发安全，见
  `app/marketdata/infrastructure/quote_partitions.py`）。

迁移做法（单事务、可回滚）：
1. 旧表改名为 `<table>_legacy`；建同名分区父表（先不建 PK/索引，省去逐行维护索引）。
2. 按旧数据 `ts AT TIME ZONE 'Asia/Shanghai'` 的**不同自然日**逐个建子表，已有种子行
   一条不丢、按日期落进对应分区；空表升级则不预建任何子表（首个写入前自动补）。
3. `INSERT ... SELECT` 复制全部行（含 `source` / `ingested_at` 原值）→ `DROP` 旧表
   （释放旧索引/约束名）→ 在父表上 `ADD PRIMARY KEY (code, ts)` 与 `CREATE INDEX
   ix_<table>_ts (ts)`（自动继承到所有子表，后续新分区也继承）。
4. 降级镜像：分区父表改名 → 建普通表 → 复制全部行 → 删分区父表（连同子表）→
   重建 PK/索引；数据保留，schema 回到升级前形态。

部署前置检查与大表风险（务必先看）：
- 整条迁移在**一个事务**里，期间 `RENAME TABLE` / DDL 持有 ACCESS EXCLUSIVE 锁，
  两张表的读写都会阻塞到事务结束；执行前先确认没有长事务/空闲事务占锁
  （`SELECT pid, state, xact_start, query FROM pg_stat_activity WHERE state <>
  'idle' ORDER BY xact_start LIMIT 20`），并选低峰窗口（收盘后/凌晨）。
- 复制期间旧表 + 新分区行 + 复制后再建索引并存，磁盘峰值约为原表**含索引**大小的
  2 倍以上，另加 WAL；先查 `pg_size_pretty(pg_total_relation_size('quote_tick'))`、
  `pg_size_pretty(pg_total_relation_size('quote_book'))` 与剩余磁盘。
- 用时与行数成正比：按 3 秒 × ≤50 只估算每表约 24 万行/交易日（设计稿 §4.10），
  5 个交易日约 118 万行；若历史存量更大（旧采集按 30 秒/全市场写入），按实际
  `count(*)` 预估并在低峰执行。索引在复制后统一建，比复制时逐行维护快。
- `alembic/env.py` 每事务 `lock_timeout` 默认 5s（`ALEMBIC_LOCK_TIMEOUT_MS`），等不到
  锁会快速失败而不是无限排他；失败后事务回滚，原表原样保留，可重跑。
- 降级同样是一次全量复制（反向），需要同样的空间与低峰窗口；紧急回退也可用升级前
  快照/备份恢复。本迁移**绝不删除任何已有行**，也不启用保留期清理。

Revision ID: 20261310_quote_partitions
Revises: 20261309_agenda_auto_closed
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import sqlalchemy as sa

from alembic import op

revision = "20261310_quote_partitions"
down_revision = "20261309_agenda_auto_closed"
branch_labels = None
depends_on = None

_CN_TZ = ZoneInfo("Asia/Shanghai")
_TABLES = ("quote_tick", "quote_book")


def _column_specs(table: str) -> list[tuple[str, sa.types.TypeEngine]]:
    """与升级前物理表逐列对齐（含后加的 nullable `source`）。"""
    if table == "quote_tick":
        return [
            ("code", sa.Text()),
            ("ts", sa.DateTime(timezone=True)),
            ("price", sa.Numeric(10, 3)),
            ("change_pct", sa.Numeric(7, 4)),
            ("volume", sa.BigInteger()),
            ("amount", sa.Numeric(18, 2)),
            ("etl_error", sa.Text()),
            ("ingested_at", sa.DateTime(timezone=True)),
            ("source", sa.Text()),
        ]
    specs: list[tuple[str, sa.types.TypeEngine]] = [
        ("code", sa.Text()),
        ("ts", sa.DateTime(timezone=True)),
    ]
    for side in ("ask", "bid"):
        for level in range(1, 6):
            specs.append((f"{side}{level}_price", sa.Numeric(10, 3)))
            specs.append((f"{side}{level}_vol", sa.Integer()))
    specs.extend(
        [
            ("ingested_at", sa.DateTime(timezone=True)),
            ("source", sa.Text()),
        ]
    )
    return specs


def _columns(table: str) -> list[sa.Column]:
    columns: list[sa.Column] = []
    for name, type_ in _column_specs(table):
        if name == "ingested_at":
            columns.append(sa.Column(name, type_, nullable=False, server_default=sa.text("now()")))
        elif name in {"code", "ts"}:
            columns.append(sa.Column(name, type_, nullable=False))
        else:
            columns.append(sa.Column(name, type_, nullable=True))
    return columns


def _create_table(table: str, *, partitioned: bool) -> None:
    kwargs: dict[str, str] = {"postgresql_partition_by": "RANGE (ts)"} if partitioned else {}
    op.create_table(table, *_columns(table), **kwargs)


def _create_day_partition(table: str, day: date) -> None:
    name = f"{table}_{day.strftime('%Y%m%d')}"
    start = datetime.combine(day, time.min, tzinfo=_CN_TZ)
    end = start + timedelta(days=1)
    start_literal = start.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S+00")
    end_literal = end.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S+00")
    op.execute(
        f"CREATE TABLE {name} PARTITION OF {table} "
        f"FOR VALUES FROM ('{start_literal}') TO ('{end_literal}')"
    )


def _copy_rows(conn: sa.Connection, table: str, source: str) -> None:
    names = ", ".join(name for name, _ in _column_specs(table))
    conn.execute(sa.text(f"INSERT INTO {table} ({names}) SELECT {names} FROM {source}"))


def _add_pk_and_index(table: str) -> None:
    op.create_primary_key(f"pk_{table}", table, ["code", "ts"])
    op.create_index(f"ix_{table}_ts", table, ["ts"])


def upgrade() -> None:
    conn = op.get_bind()
    for table in _TABLES:
        legacy = f"{table}_legacy"
        op.rename_table(table, legacy)
        _create_table(table, partitioned=True)
        days = [
            row[0]
            for row in conn.execute(
                sa.text(
                    "SELECT DISTINCT (ts AT TIME ZONE 'Asia/Shanghai')::date"
                    f" FROM {legacy} ORDER BY 1"
                )
            )
        ]
        for day in days:
            _create_day_partition(table, day)
        _copy_rows(conn, table, legacy)
        op.drop_table(legacy)
        _add_pk_and_index(table)


def downgrade() -> None:
    conn = op.get_bind()
    for table in _TABLES:
        partitioned = f"{table}_partitioned"
        op.rename_table(table, partitioned)
        _create_table(table, partitioned=False)
        _copy_rows(conn, table, partitioned)
        op.drop_table(partitioned)
        _add_pk_and_index(table)
