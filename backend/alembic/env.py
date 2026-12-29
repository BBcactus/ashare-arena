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
  2. `lock_timeout`：**按事务**设置（每个事务开始时 `SET LOCAL lock_timeout =
     ALEMBIC_LOCK_TIMEOUT_MS`，默认 5s）——迁移要 `ACCESS EXCLUSIVE`（如
     `oms_order ADD COLUMN`），被 idle 事务占着就快速失败，而不是让整库的读堵在锁队列里
     任意久。**故意不设会话级 GUC**：会话级会连带覆盖 `autocommit_block()`，
     而里面的 `CREATE INDEX CONCURRENTLY` 被 `lock_timeout` 打断会留下
     `indisvalid=false` 的索引（评审 P1 真链实测），版本号还不前进；`SET LOCAL`
     只作用于事务内语句，autocommit 块里的 CIC 只等不被打断。大表迁移/低峰窗口可调大。
- 锁对所有 online 命令生效（`upgrade` / `downgrade` / `current` / `check` /
  `revision --autogenerate`）：只读命令也拿锁，避免与正在跑的 upgrade 交错反射出半截结构。
"""
from __future__ import annotations

import asyncio
import contextlib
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
from app.shared.infra.migration_lock_timeout import (
    LOCK_APP_NAME,
    LOCK_KEEPALIVE_SERVER_SETTINGS,
    apply_per_transaction_lock_timeout,
)

config = context.config

#: 迁移锁的键：`hashtextextended('ashare-arena:alembic:' || current_database(), 0)`。
#: 单参数 int8 形式（`pg_locks.objsubid=1`），由 SQL 侧算——不在 Python 里重算哈希，
#: 也就不会因 PG 版本换哈希实现而漂移。
#:
#: **锁的真实语义（评审 P2 实测修正）**：advisory lock 在 PostgreSQL 里**按数据库隔离**
#: （`pg_locks.database` 有值；同一把键在两张库里各自都能拿到），所以「跨库互不阻塞」
#: 是数据库保证的，**不是**这段哈希的功劳。键里带 `current_database()` 的作用是：
#: ① `_describe_holders` 不按库过滤 `pg_locks`（它显示全实例的行），带库名的键天然只命中
#: 本库的持有者；② 日志/排障时键能对应到库。真正的互斥范围是：
#: **同一张库同一时刻只允许一路迁移**；不同库天然无关；同库不同 schema 也会互斥
#: （这是有意的——冒烟用临时 schema 也不能和真升级同时跑）。
_LOCK_KEY_SQL = "hashtextextended('ashare-arena:alembic:' || current_database(), 0)"

#: 取锁连接的服务端 TCP keepalive 参数定义在 `app/shared/infra/migration_lock_timeout.py`
#: （`LOCK_KEEPALIVE_SERVER_SETTINGS`，随 asyncpg `server_settings` 启动包下发，PG 16
#: 实测 `SHOW` 回读 60/10/3/30000，默认是 7200/75/9/0）。
#:
#: **必须设在服务端**：会话锁挂在服务端这条连接上，要判定「对端已死、释放锁」的是
#: PG 服务端——客户端 socket 的 keepalive 只让客户端发现服务端失联，缩短不了服务端的
#: 僵尸锁窗口（评审 P2-1 实测：只设客户端时服务端 `tcp_keepalives_idle` 仍是 7200s）。
#: 单位：`tcp_keepalives_*` 是秒，`tcp_user_timeout` 是毫秒（PG ≥12）。
#: 上界 ≈ idle 60s + interval 10s × count 3 = 90s（再叠客户端 `_tune_socket` 的双向探测）。
#: 放在可导入模块而非本文件，是为了让 pytest 能用同一个 dict 真库 `SHOW` 回读。

#: 等待迁移锁时的轮询间隔（秒）。等待者两次尝试之间必须空闲，不能停在事务里——
#: 否则 `CREATE INDEX CONCURRENTLY`（20261264_execution_chain）会等它而僵持。
_POLL_SECONDS = 0.5

#: 拿不到迁移锁时的退出码。`start-dev.sh` / `start-dev.ps1` 见到 3 会先用
#: `scripts.check_alembic_at_head` 校验库版本：已到 head 才继续启动，未到则停止。
EXIT_LOCK_BUSY = 3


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
    """同一张库内单点的会话级迁移锁，持在一条独立连接上；等待用 `pg_try_advisory_lock` 轮询。

    四条实测结论决定了这个形状（改任一条都会坏，细节见 `docs/deployment.md`）：

    1. **互斥范围是「同一张库」**。advisory lock 在 PostgreSQL 里按数据库隔离
       （`pg_locks.database` 有值；同一把键在两张库上都能各自拿到），跨库天然无关。
       键里带 `current_database()` 只为让持有者诊断查询只命中本库、日志可读；
       同库不同 schema 共用一把锁（有意：冒烟用临时 schema 也不能和真升级并发）。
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

    生命周期：`acquire()` → 迁移 → `release()`（`finally`）。取锁连接带
    `application_name='alembic-migration-lock'`，并把**服务端** TCP keepalive 参数
    （`tcp_keepalives_idle=60 / interval=10 / count=3 / tcp_user_timeout=30000ms`，
    PG 16 `SHOW` 回读）随连接下发——**进程退出**（含 kill -9 / 服务端 terminate）时
    PG 立刻释放会话锁；网络分区/主机假死时连接没断，锁挂到**服务端**判定对端已死为止
    （PG 默认 7200/75/9 ≈ 2h；这里 ≈ 90 秒：idle 60s + 3 次探活 × 10s）。因此**不要**随手 terminate
    取锁会话：杀掉它等于静默放弃互斥（迁移侧无感），本轮迁移结果不可信，必须按 runbook
    核对版本表与 invalid 索引。
    """

    def __init__(self, url: str) -> None:
        self.url = url
        self._conn: object | None = None
        #: 等另一路迁移结束的总窗口（毫秒）。来自 `Settings.alembic_lock_wait_ms`
        #: （环境变量 `ALEMBIC_LOCK_WAIT_MS` / `.env` / 默认 120s 同一入口；评审 P2-2：
        #: 以前只读进程环境变量，写在 `.env` 里会被静默忽略）。
        self.lock_wait_ms = settings.alembic_lock_wait_ms
        #: 迁移 DDL 抢表锁的超时（毫秒），在迁移连接上生效。同上，来源
        #: `Settings.alembic_lock_timeout_ms`（环境变量 `ALEMBIC_LOCK_TIMEOUT_MS`）。
        self.table_lock_timeout_ms = settings.alembic_lock_timeout_ms
        self.poll_seconds = _POLL_SECONDS

    async def acquire(self) -> None:
        import asyncpg

        dsn = self.url.replace("postgresql+asyncpg://", "postgresql://")
        # server_settings：application_name 让运维在 pg_stat_activity 里认出
        # 「这是持锁会话、别杀」；四个 keepalive GUC 决定**服务端**多久判定对端已死
        # （僵尸锁窗口），见 LOCK_KEEPALIVE_SERVER_SETTINGS。客户端 socket 侧是
        # _tune_socket（best-effort，双向探测）。
        self._conn = await asyncpg.connect(
            dsn, server_settings=dict(LOCK_KEEPALIVE_SERVER_SETTINGS)
        )
        self._tune_socket()
        deadline = time.monotonic() + self.lock_wait_ms / 1000
        while True:
            try:
                got = await self._conn.fetchval(
                    f"SELECT pg_try_advisory_lock({_LOCK_KEY_SQL})"
                )
            except Exception as exc:  # 连接被掐断 = 锁已不在
                print(
                    f"\n[fail] 取锁连接在等待期间断开：{type(exc).__name__}: {exc}\n"
                    "  迁移不会开始；重跑即可。\n",
                    file=sys.stderr,
                )
                await self.release()
                raise SystemExit(EXIT_LOCK_BUSY) from exc
            if got:
                # 拿到后复核一次：若这条连接刚被 terminate（或事务级降级），
                # pg_locks 里查不到本 pid 的锁，此时继续迁移就是无锁裸奔。
                await self._verify_held()
                return
            if time.monotonic() >= deadline:
                holders = await self._describe_holders()
                print(
                    "\n[fail] 拿不到迁移锁（同一张库上另一个 alembic 迁移正在跑）\n"
                    f"  数据库：{_mask_url(self.url)}\n"
                    f"  锁键：pg_try_advisory_lock({_LOCK_KEY_SQL})，"
                    f"等待上限 {self.lock_wait_ms / 1000:.0f}s\n"
                    f"  持有者：{holders}\n"
                    "  处理：等它结束后重试。持有者**进程退出**会立刻释放；网络分区/"
                    "主机假死要等服务端 TCP keepalive 判死（server_settings 下发 "
                    "60/10/3 + tcp_user_timeout=30s，实际上界约 90 秒）。\n"
                    "  不要随手 terminate 持锁会话（application_name="
                    f"{LOCK_APP_NAME!r}）：杀掉它等于静默放弃互斥，"
                    "正在跑的迁移结果不可信。\n"
                    f"  start-dev 脚本收到退出码 {EXIT_LOCK_BUSY} 会先校验库是否已到 head：\n"
                    "  已到 head 才跳过本次自动迁移继续启动，未到则停止启动。\n",
                    file=sys.stderr,
                )
                await self.release()
                raise SystemExit(EXIT_LOCK_BUSY)
            await asyncio.sleep(self.poll_seconds)

    def _tune_socket(self) -> None:
        """客户端 socket 侧收紧 TCP keepalive（**best-effort**，不是僵尸锁上界）。

        真正决定服务端多久释放僵尸锁的是 **服务端** GUC（`LOCK_KEEPALIVE_SERVER_SETTINGS`
        通过 `server_settings` 下发，`SHOW tcp_keepalives_idle` 回读 60）；客户端这半
        只让本进程更快发现服务端失联。两边都设成 60/10/3 才有 MTU 对称的探测。
        非 TCP（Unix socket）或平台不支持的选项直接跳过——环境调优，不是业务逻辑。

        实现依赖 asyncpg 的私有属性 `Connection._transport.get_extra_info("socket")`
        （在 asyncpg 0.32 上验证）；升级 asyncpg 若改名/移除，这里 `except` 直接返回，
        降级为「只靠服务端 GUC 兜底」，不影响迁移功能。
        """
        import socket

        try:
            sock = self._conn._transport.get_extra_info("socket")
        except Exception:  # noqa: BLE001 - 私有属性取不到就跳过，不影响迁移
            return
        if sock is None or sock.family not in (socket.AF_INET, socket.AF_INET6):
            return
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            for opt_name, value in (
                ("TCP_KEEPIDLE", 60),
                ("TCP_KEEPINTVL", 10),
                ("TCP_KEEPCNT", 3),
                ("TCP_USER_TIMEOUT", 30_000),
            ):
                opt = getattr(socket, opt_name, None)
                if opt is not None:
                    sock.setsockopt(socket.IPPROTO_TCP, opt, value)
        except OSError:
            # 平台不支持某些选项：保持系统默认，迁移照跑。
            pass

    async def _verify_held(self) -> None:
        """拿到锁后复核 `pg_locks` 里确实有本 pid 的这把锁。"""
        try:
            held = await self._conn.fetchval(
                "SELECT count(*) FROM pg_locks "
                "WHERE pid = pg_backend_pid() AND locktype = 'advisory' AND granted "
                "AND objsubid = 1 "
                "AND ((classid::bigint << 32) | objid::bigint) = "
                f"(({_LOCK_KEY_SQL}) & x'FFFFFFFFFFFFFFFF'::bigint)"
            )
        except Exception as exc:  # 连接断了就没有互斥
            print(
                f"\n[fail] 取锁后复核失败（连接已断开）：{type(exc).__name__}: {exc}\n",
                file=sys.stderr,
            )
            await self.release()
            raise SystemExit(EXIT_LOCK_BUSY) from exc
        if not held:
            print(
                "\n[fail] 取锁后复核不到本会话的 advisory lock——"
                "会话可能刚被 terminate，继续迁移会失去互斥。\n",
                file=sys.stderr,
            )
            await self.release()
            raise SystemExit(EXIT_LOCK_BUSY)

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
        import asyncpg

        # 先显式解锁（立刻对其它迁移可见），再关连接（连接关闭也会释放，双保险）。
        # 连接已被 terminate / 断开时锁已随会话释放；这里绝不能把 InterfaceError 抛出去，
        # 否则它是 `finally` 里的唯一异常，会盖掉「迁移其实已提交」的真实结果（评审实测）。
        try:
            if not conn.is_closed():
                await conn.execute(f"SELECT pg_advisory_unlock({_LOCK_KEY_SQL})")
        except (asyncpg.InterfaceError, OSError) as exc:
            print(f"[warn] 取锁连接已断开（锁随会话释放）：{exc}", file=sys.stderr)
        finally:
            # close 是幂等的；连接已断时 close 可能再抛，不能盖掉迁移结果。
            with contextlib.suppress(Exception):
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


def _apply_per_transaction_lock_timeout(target: object, timeout_ms: int):
    """在每个事务 `BEGIN` 时 `SET LOCAL lock_timeout`（实现见 `shared/infra`）。

    为什么按事务而不是按会话：会话级 GUC 会覆盖 `autocommit_block()`，而里面
    `CREATE INDEX CONCURRENTLY` 被 `lock_timeout` 打断会留下 `indisvalid=false` 的索引，
    版本号还不前进（评审 P1 真链实测：5s 默认值 + 9s 只读事务 → 迁移 rc=1、
    重跑撞 already exists）。`SET LOCAL` 只在事务内生效：普通 DDL 照旧快速失败，
    autocommit 块里的 CIC 没有事务、只等不被打断。
    """
    return apply_per_transaction_lock_timeout(target, timeout_ms)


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
        # 迁移要 ACCESS EXCLUSIVE：被 idle 事务占着时快速失败，而不是让整库的读
        # 堵在锁队列里。按事务 SET LOCAL（不是会话级）：autocommit_block 里的 CIC
        # 必须不受 lock_timeout 约束，见函数 docstring 与模块顶部说明。
        _apply_per_transaction_lock_timeout(
            connectable.sync_engine, lock.table_lock_timeout_ms
        )
        async with connectable.connect() as own:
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
    lock_wait_ms = settings.alembic_lock_wait_ms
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
        from sqlalchemy import event

        _acquire_lock_sync(connection)
        # 外部连接分支也按事务设 lock_timeout（评审 D5：此前只有自建连接路径设，
        # ALEMBIC_LOCK_TIMEOUT_MS 在这条路径上静默失效）。用完把监听摘掉，
        # 不把超时留给调用方后续的语句。
        listener = _apply_per_transaction_lock_timeout(
            connection, settings.alembic_lock_timeout_ms
        )
        try:
            do_run_migrations(connection)
        finally:
            event.remove(connection, "begin", listener)
        return
    asyncio.run(_run_guarded())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
