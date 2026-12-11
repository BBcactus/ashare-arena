"""Alembic 迁移环境。

- 数据库 URL 从 `app.core.config.settings` 读（asyncpg 驱动），不写进 `alembic.ini`
- `import_all_models()` 把各领域的 ORM 模型导入一遍，autogenerate 才看得全
- 迁移走 async 引擎：本项目只装 asyncpg，没有同步驱动
"""
from __future__ import annotations

import asyncio
from logging.config import fileConfig

from sqlalchemy import pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context
from app.core.config import settings
from app.shared.infra.autogenerate_filters import (
    autogenerate_include_object,
    set_partition_child_tables,
)
from app.shared.infra.db import Base, import_all_models

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# 密码里若有 % 会被 ConfigParser 当插值，先转义
config.set_main_option("sqlalchemy.url", settings.database_url.replace("%", "%%"))

import_all_models()
target_metadata = Base.metadata

# 备份表豁免（item 230 / 2c）：手工建的数据备份表（如
# `margin_north_daily_bak_20261124`）只存在于开发库，模型里没有，autogenerate /
# `alembic check` 会把它误报成 `remove_table`。它是**数据**不是 schema，代码 0 引用，
# 删不删由 owner 决定，所以不写迁移删它，而是在 diff 阶段跳过（连同它的列/索引/约束）。
#
# 新增同类表：按 `*_bak_*` 命名（表名中段带 `_bak_`）即自动豁免，不用改这里。
# 真要删一张备份表：先由 owner 确认数据已归档，再写一条显式迁移 `op.drop_table(...)`，
# 并在同一条 PR 里删掉/收窄本豁免规则——不要留一条让同类表被静默忽略的规则。
# 规则只认 `_bak_` 中缀，`backup_orders` 这类正常表不受影响。


def _register_partition_child_tables(connection: Connection) -> None:
    """把声明式分区的子表登记给 autogenerate 过滤器（item 101）。

    `fact_indicator_daily` 由迁移 20261210 建成分区父表，`_2024.._2027` / `_default`
    子表是 `PARTITION OF` 的派生物，metadata 只登记父表（`indicator_table.py`）。
    子表判定用 `pg_inherits`（父子关系）+ `pg_class.relispartition`（只认声明式
    分区，含分区索引；普通表继承不在豁免范围），**不按表名前缀猜**。只看当前
    schema——与 `include_schemas=False` 的反射范围一致（roundtrip 冒烟会把
    search_path 指到隔离 schema，同样成立）。父表不在 metadata 时仍会报漂移，
    豁免只作用于子表，不掩盖普通表。
    """
    already_in_transaction = connection.in_transaction()
    rows = connection.execute(
        text(
            "SELECT child.relname "
            "FROM pg_inherits AS inh "
            "JOIN pg_class AS child ON child.oid = inh.inhrelid "
            "JOIN pg_namespace AS ns ON ns.oid = child.relnamespace "
            "WHERE ns.nspname = current_schema() AND child.relispartition"
        )
    )
    names = [str(row[0]) for row in rows]
    if not already_in_transaction:
        # SQLAlchemy 2.x 的 execute 会 autobegin。这里必须收掉自己开的事务：
        # 否则 alembic 会认为连接处于「外部事务」，`begin_transaction()` 返回
        # nullcontext，迁移 20261264 的 `autocommit_block()` 断言
        # `_transaction is not None` 直接失败。调用方自带事务时不碰它。
        connection.rollback()
    set_partition_child_tables(names)


def run_migrations_offline() -> None:
    """离线模式：只生成 SQL，不连库（`alembic upgrade head --sql`）。"""
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        include_schemas=False,
        include_object=autogenerate_include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    _register_partition_child_tables(connection)
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        include_schemas=False,
        include_object=autogenerate_include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    # 已经有连接就复用它（Alembic 标准用法）：让调用方能先把 `search_path` 指到
    # 隔离 schema 里再跑升级，迁移往返测试才不会碰到公共库的表。
    connection = config.attributes.get("connection")
    if connection is not None:
        do_run_migrations(connection)
        return
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
