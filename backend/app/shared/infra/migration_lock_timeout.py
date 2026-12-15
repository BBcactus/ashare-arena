"""Alembic 迁移锁的小工具：按事务的 `lock_timeout` + 取锁连接的服务端 keepalive 参数。

**为什么 `lock_timeout` 不是会话级**：`SET lock_timeout` 是会话 GUC，会覆盖
`autocommit_block()` 里的 `CREATE INDEX CONCURRENTLY`。CIC 被 `lock_timeout` 打断时会
留下 `indisvalid=false` 的索引，且 revision 的事务已回滚、autocommit 块里先提交的 DDL
却留在库里——重跑撞 `already exists`，必须人工恢复（见 `docs/deployment.md` §四·补·3）。
实现在每个事务 `BEGIN` 时 `SET LOCAL`，autocommit 块没有事务，因此 CIC 只等不被打断。

**为什么 keepalive 参数必须下发给服务端**：迁移 advisory lock 挂在服务端这条连接上，
判定「对端已死、释放锁」的是 PG 服务端。只在客户端 socket 上 `setsockopt` 不改变服务端
的 `tcp_keepalives_*`（默认 7200/75/9 ≈ 2h 才发现僵尸锁会话）；随 asyncpg
`server_settings` 启动包下发 `tcp_keepalives_idle=60 / interval=10 / count=3 /
tcp_user_timeout=30000`（PG 16 单位：秒/秒/秒/毫秒；`tcp_user_timeout` 需 PG ≥12），
建连后 `SHOW` 回读实测 60/10/3/30000，僵尸锁窗口实际上界 ≈ idle 60s + 3 × 10s = 90s。

放在 `app/shared/infra/` 而不是 `alembic/env.py` 里，是因为要能被 pytest 直接导入
（env.py 导入即执行迁移，不能当模块测）。`env.py` 是唯一调用方。
"""

from __future__ import annotations

from sqlalchemy import event
from sqlalchemy.engine import Connection

#: 取锁连接的 `application_name`：`pg_stat_activity` 里据此认出「这是持锁会话、别杀」。
LOCK_APP_NAME = "alembic-migration-lock"

#: 取锁连接随 asyncpg `server_settings` 启动包下发给 PG 服务端的参数。
#: `application_name` 之外四个 GUC 决定服务端多久判定对端已死（僵尸锁窗口上界）。
LOCK_KEEPALIVE_SERVER_SETTINGS: dict[str, str] = {
    "application_name": LOCK_APP_NAME,
    "tcp_keepalives_idle": "60",
    "tcp_keepalives_interval": "10",
    "tcp_keepalives_count": "3",
    "tcp_user_timeout": "30000",
}


def apply_per_transaction_lock_timeout(target: object, timeout_ms: int):
    """在每个事务 `BEGIN` 时 `SET LOCAL lock_timeout`，返回 listener（便于取消注册）。

    `target` 可以是被监听的 `Engine`（传 `.sync_engine`）或同步 `Connection`。
    autocommit 模式下 SQLAlchemy 仍会触发一次 `begin` 事件，此时 `SET LOCAL` 落在
    无事务上下文里是一条 no-op（PG 只给 warning），不会误设超时。
    """

    def _on_begin(conn: Connection) -> None:
        conn.exec_driver_sql(f"SET LOCAL lock_timeout = '{timeout_ms}ms'")

    event.listen(target, "begin", _on_begin)
    return _on_begin
