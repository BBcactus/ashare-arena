"""Alembic 迁移环境。

- 数据库 URL 从 `app.core.config.settings` 读（asyncpg 驱动），不写进 `alembic.ini`
- `import_all_models()` 把各领域的 ORM 模型导入一遍，autogenerate 才看得全
- 迁移走 async 引擎：本项目只装 asyncpg，没有同步驱动
- **迁移安全**（`docs/deployment.md` §四「迁移与回滚」）：
  1. 单点 advisory lock：两个 `alembic upgrade` 并发打同一张库会一起建
     `alembic_version`/表，后到的一方撞 `UniqueViolationError`（`pg_type_typname_nsp_index`）
     或 `relation ... already exists`。修正前实测 **4 路并发 3 路失败**（命令与原文见
     runbook）。锁取在**一条独立的 asyncpg 连接**上（不跑迁移），拿不到就按
     `ALEMBIC_LOCK_WAIT_MS` 等待，超时打印持有者并以退出码 3 快速失败。
     `start-dev` 收到退出码 3 时**不会**直接继续启动：它先跑
     `scripts.check_alembic_at_head`（不拿锁的读）比对版本，库已到 head 才跳过本次
     自动迁移继续启动，未到 head 则停止启动——持锁者可能是只读命令，也可能是还没升完
     的另一路 upgrade，盲目跳过会起一个 schema 落后/半迁移的后端。
     为什么必须独立连接：见 `MigrationLock` 类注释（在迁移自己的事务连接上取会话锁，
     commit 会把它降级成事务锁并与 DDL 表锁成环 → 死锁，实测）。
  2. `lock_timeout`：拿到锁后把表锁超时收到 `ALEMBIC_LOCK_TIMEOUT_MS`（默认 5s）——
     迁移要 `ACCESS EXCLUSIVE`（如 `oms_order ADD COLUMN`），被 idle 事务占着就快速
     失败，而不是让整库的读堵在锁队列里任意久。大表迁移/低峰窗口可调大。
- 锁对所有 online 命令生效（`upgrade` / `downgrade` / `current` / `check` /
  `revision --autogenerate`）：只读命令也拿锁，避免与正在跑的 upgrade 交错反射出半截结构。
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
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

#: 迁移锁的键：`hashtextextended('ashare-arena:alembic:' || current_database(), 0)`。
#: 单参数 int8 形式（`pg_locks.objsubid=1`），由 SQL 侧算——不在 Python 里重算哈希，
#: 也就不会因 PG 版本换哈希实现而漂移。
#:
#: **必须按库名分域**：advisory lock 是 PostgreSQL **集群级**的，不按库隔离。固定 key
#: 会让同一实例上不同库（开发库 / 各 worktree 的临时测试库 / 冒烟库）互相阻塞，
#: 实测表现是「没人在迁移却 30s 拿不到锁」、并发迁移全部 3 号退出。加上库名后
#: 同库严格互斥、跨库完全无关。
_LOCK_KEY_SQL = "hashtextextended('ashare-arena:alembic:' || current_database(), 0)"

#: 迁移 DDL 抢表锁的超时（毫秒）。被 idle 事务占着就快速失败，别让整库的读排队。
_DEFAULT_LOCK_TIMEOUT_MS = 5000
#: 拿不到迁移锁时最多等多久（毫秒）。与上面分开：等另一路迁移结束值得多等一点，
#: 抢表锁不值得（表被长事务占着，再等也是白等）。
_DEFAULT_LOCK_WAIT_MS = 30_000

#: 等待迁移锁时的轮询间隔（秒）。等待者两次尝试之间必须空闲，不能停在事务里——
#: 否则 `CREATE INDEX CONCURRENTLY`（20261264_execution_chain）会等它而僵持。
_POLL_SECONDS = 0.5

#: 拿不到迁移锁时的退出码。`start-dev.sh` / `start-dev.ps1` 见到 3 会先用
#: `scripts.check_alembic_at_head` 校验库版本：已到 head 才继续启动，未到则停止。
EXIT_LOCK_BUSY = 3


def _env_ms(name: str, default: int) -> int:
    """读一个正整数毫秒环境变量；非法值按默认（迁移脚本不该因为 typo 起不来）。"""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _mask_url(url: str) -> str:
    """日志里把密码打码：迁移失败输出常被贴进 issue/聊天记录。"""
    if "://" not in url or "@" not in url:
        return url
    scheme, rest = url.split("://", 1)
    creds, tail = rest.rsplit("@", 1)
    user = creds.split(":", 1)[0]
    return f"{scheme}://{user}:***@{tail}"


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


class MigrationLock:
    """按库分域的会话级迁移锁，持在一条独立连接上；等待用 `pg_try_advisory_lock` 轮询。

    四条实测结论决定了这个形状（改任一条都会坏，细节见 `docs/deployment.md`）：

    1. **锁必须按库分域**。advisory lock 是 PostgreSQL **集群级**的；固定键会让同一实例
       上不同库（开发库 / 各 worktree 的临时测试库）互相阻塞，表现为「没人在迁移却
       一直拿不到锁」。键用 `hashtextextended('ashare-arena:alembic:' || current_database(), 0)`，
       在 SQL 侧算，同库互斥、跨库无关。
    2. **锁必须持在独立连接上**。在迁移自己的事务连接上取锁，SQLAlchemy 的 autobegin /
       commit 会让这条锁与迁移 DDL 的表锁在同一会话里纠缠，多路并发时成环 → 死锁；
       独立连接只跑一次 `SELECT`，迁移连接怎么提交都不牵连它。
    3. **等待必须轮询 `pg_try_advisory_lock`，不能用阻塞的 `pg_advisory_lock`**。阻塞版
       会让等待者停在一条**未结束的隐式事务**里，而链尾迁移
       `20261264_execution_chain` 里有 `CREATE INDEX CONCURRENTLY`——CIC 要等所有已开启
       的事务结束，于是持锁方的迁移反过来等等待者，等待者又在等锁，形成「谁都不动」
       的僵持，直到等待者 `lock_timeout` 超时（实测：持锁方 0.2s 的迁移被拖到 8s / 60s，
       3/4 路以退出码 3 结束）。try 轮询下等待者在两次尝试之间是**空闲**的，CIC 不会被
       它挡住。
    4. **锁的键形态决定 `pg_locks` 的列**。单参数 int8 形式在 `pg_locks` 里是
       `objsubid=1`；两参数 int(int) 形式是 `objsubid=2`。诊断查询按 1 过滤。

    生命周期：`acquire()` → 迁移 → `release()`（`finally`）。连接关闭时 PG 也释放会话锁，
    所以进程被杀不会留下死锁。
    """

    def __init__(self, url: str) -> None:
        self.url = url
        self._conn: object | None = None
        #: 等另一路迁移结束的总窗口（毫秒）。
        self.lock_wait_ms = _env_ms("ALEMBIC_LOCK_WAIT_MS", _DEFAULT_LOCK_WAIT_MS)
        #: 迁移 DDL 抢表锁的超时（毫秒），在迁移连接上生效。
        self.table_lock_timeout_ms = _env_ms(
            "ALEMBIC_LOCK_TIMEOUT_MS", _DEFAULT_LOCK_TIMEOUT_MS
        )
        self.poll_seconds = _POLL_SECONDS

    async def acquire(self) -> None:
        import asyncpg

        dsn = self.url.replace("postgresql+asyncpg://", "postgresql://")
        self._conn = await asyncpg.connect(dsn)
        deadline = time.monotonic() + self.lock_wait_ms / 1000
        while True:
            if await self._conn.fetchval(
                f"SELECT pg_try_advisory_lock({_LOCK_KEY_SQL})"
            ):
                return
            if time.monotonic() >= deadline:
                holders = await self._describe_holders()
                print(
                    "\n[fail] 拿不到迁移锁（同一张库上另一个 alembic 迁移正在跑）\n"
                    f"  数据库：{_mask_url(self.url)}\n"
                    f"  锁键：pg_try_advisory_lock({_LOCK_KEY_SQL})，"
                    f"等待上限 {self.lock_wait_ms / 1000:.0f}s\n"
                    f"  持有者：{holders}\n"
                    "  处理：等它结束后重试；持有者进程被杀会自动释放，不会留下死锁。\n"
                    f"  start-dev 脚本收到退出码 {EXIT_LOCK_BUSY} 会先校验库是否已到 head：\n"
                    "  已到 head 才跳过本次自动迁移继续启动，未到则停止启动。\n",
                    file=sys.stderr,
                )
                await self.release()
                raise SystemExit(EXIT_LOCK_BUSY)
            await asyncio.sleep(self.poll_seconds)

    async def _describe_holders(self) -> str:
        """查谁持锁（单参数 int8 形式 = `objsubid=1`）。"""
        try:
            # 列必须显式别名：`coalesce(...)` 在 asyncpg Record 里键名就是 `coalesce`，
            # 两列同名会 KeyError，而它会把「拿不到锁」的真实原因盖掉（实测踩过）。
            # 单参数 int8 键在 pg_locks 里被拆成 classid（高 32 位）与 objid（低 32 位），
            # 逐列比会 int 溢出，拼回 64 位做等值比较最稳。
            rows = await self._conn.fetch(
                "SELECT l.pid AS pid, "
                "coalesce(a.application_name, '') AS app, "
                "coalesce(a.state, '') AS state, "
                "EXTRACT(EPOCH FROM (now() - a.state_change))::float AS age "
                "FROM pg_locks AS l "
                "LEFT JOIN pg_stat_activity AS a ON a.pid = l.pid "
                "WHERE l.locktype = 'advisory' AND l.granted "
                "AND ((l.classid::bigint << 32) | l.objid::bigint) = "
                f"(({_LOCK_KEY_SQL}) & x'FFFFFFFFFFFFFFFF'::bigint) "
                "AND l.objsubid = 1"
            )
        except Exception:  # noqa: BLE001 - 诊断失败不能盖掉主错误
            return "（查不到：pg_locks 访问失败）"
        if not rows:
            return "（查不到：可能刚释放，或持有者会话对 pg_stat_activity 不可见）"
        return "；".join(
            f"pid={r['pid']} app={r['app']!r} "
            f"state={r['state'] or 'unknown'} 已持有 {float(r['age'] or 0):.1f}s"
            for r in rows
        )

    async def release(self) -> None:
        conn, self._conn = self._conn, None
        if conn is None:
            return
        # 先显式解锁（立刻对其它迁移可见），再关连接：连接关闭也会释放，这里是双保险。
        try:
            await conn.execute(f"SELECT pg_advisory_unlock({_LOCK_KEY_SQL})")
        finally:
            await conn.close()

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


async def _run_guarded() -> None:
    """取锁 → 迁移 → 放锁（自建 async engine 连接）。"""
    lock = MigrationLock(settings.database_url)
    await lock.acquire()
    try:
        connectable = async_engine_from_config(
            config.get_section(config.config_ini_section, {}),
            prefix="sqlalchemy.",
            poolclass=pool.NullPool,
        )
        async with connectable.connect() as own:
            # 迁移要 ACCESS EXCLUSIVE：被 idle 事务占着时快速失败，而不是让整库的读
            # 堵在锁队列里。SET 后 commit，确保它作为会话 GUC 覆盖整段迁移。
            await own.execute(
                text(f"SET lock_timeout = '{lock.table_lock_timeout_ms}ms'")
            )
            await own.commit()
            await own.run_sync(do_run_migrations)
        await connectable.dispose()
    finally:
        await lock.release()


def _acquire_lock_sync(connection: Connection) -> None:
    """在调用方给的**同步**连接上取迁移锁（不能 `asyncio.run`：已在事件循环里）。

    `alembic_roundtrip_smoke` 这类调用方在 `Connection.run_sync()` 的 greenlet 里调
    `command.upgrade`，此时再 `asyncio.run()` 会抛「cannot be called from a running
    event loop」——所以这条路径只能用同步 API：`exec_driver_sql` 经 greenlet 回到
    asyncpg 执行，随后 `commit()` 收掉 autobegin（会话级 advisory lock 不受提交影响，
    而留着那个事务会让 `begin_transaction()` 退化成 nullcontext，20261264 的
    `autocommit_block()` 断言会失败）。

    轮询用 `pg_try_advisory_lock` + `time.sleep`：这条路径只服务单进程的冒烟/测试，
    短暂阻塞事件循环可接受；生产路径（自己建连接）走异步轮询。

    **复用连接的要求**（P3-2，评审）：会话级 advisory lock 只由显式 unlock / 连接关闭
    释放，而这里**不**主动 unlock（unlock 会让后续迁移或冒烟步骤失去互斥）。所以调用方
    必须保证命令结束时这条连接真的关掉：要么像 `alembic_roundtrip_smoke` 那样用
    `NullPool` 且每次 `async with engine.connect()`，要么直接传入一次性连接。**不要**
    把池化连接传进来——锁会跟着连接回到池里，被后续无关调用持有到该连接真正关闭。
    """
    lock_wait_ms = _env_ms("ALEMBIC_LOCK_WAIT_MS", _DEFAULT_LOCK_WAIT_MS)
    deadline = time.monotonic() + lock_wait_ms / 1000
    while True:
        got = connection.exec_driver_sql(
            f"SELECT pg_try_advisory_lock({_LOCK_KEY_SQL})"
        ).scalar()
        # 收掉 exec_driver_sql 的 autobegin：见 docstring，留着会把迁移包进外部事务。
        if connection.in_transaction():
            connection.commit()
        if got:
            return
        if time.monotonic() >= deadline:
            print(
                "\n[fail] 拿不到迁移锁（同一张库上另一个 alembic 迁移正在跑）\n"
                f"  锁键：pg_try_advisory_lock({_LOCK_KEY_SQL})，"
                f"等待上限 {lock_wait_ms / 1000:.0f}s\n"
                f"  start-dev 脚本收到退出码 {EXIT_LOCK_BUSY} 会先校验库是否已到 head，"
                "未到则停止启动。\n",
                file=sys.stderr,
            )
            raise SystemExit(EXIT_LOCK_BUSY)
        time.sleep(_POLL_SECONDS)


def run_migrations_online() -> None:
    # 已经有连接就复用它（Alembic 标准用法）：让调用方能先把 `search_path` 指到
    # 隔离 schema 里再跑升级，迁移往返测试才不会碰到公共库的表。
    #
    # 复用外部连接时**同样**拿迁移锁：`alembic_roundtrip_smoke` 用临时 schema，锁键仍
    # 按库名——同一张库上不允许「一边冒烟一边真升级」。
    connection = config.attributes.get("connection")
    if connection is not None:
        _acquire_lock_sync(connection)
        do_run_migrations(connection)
        return
    asyncio.run(_run_guarded())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
