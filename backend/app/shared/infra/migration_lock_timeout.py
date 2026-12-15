"""Alembic 迁移的 `lock_timeout` 作用域（按事务，而不是按会话）。

**为什么不是会话级**：`SET lock_timeout` 是会话 GUC，会覆盖 `autocommit_block()` 里的
`CREATE INDEX CONCURRENTLY`。CIC 被 `lock_timeout` 打断时会留下 `indisvalid=false` 的
索引，且 revision 的事务已回滚、autocommit 块里先提交的 DDL 却留在库里——重跑撞
`already exists`，必须人工恢复（见 `docs/deployment.md` §四·补·3）。实现在每个事务
`BEGIN` 时 `SET LOCAL`，autocommit 块没有事务，因此 CIC 只等不被打断。

放在 `app/shared/infra/` 而不是 `alembic/env.py` 里，是因为要能被 pytest 直接导入
（env.py 导入即执行迁移，不能当模块测）。`env.py` 是唯一调用方。
"""

from __future__ import annotations

from sqlalchemy import event
from sqlalchemy.engine import Connection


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
