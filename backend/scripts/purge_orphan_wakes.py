"""一次性清理孤儿唤醒与订阅（`agent_id` 指向的 agent 行已不存在）。

用法（在 `backend/` 下）：
    .venv/Scripts/python.exe -m scripts.purge_orphan_wakes            # 只读盘点（默认）
    .venv/Scripts/python.exe -m scripts.purge_orphan_wakes --apply    # 真删

三张表都会留孤儿：`wake_queue`（唤醒项）、`wake_policy`（订阅声明）、`run_record`
（运行账）。`agent` 表归 identity 域，跨域刻意不加外键，所以任何 agent 硬删 / 库还原 /
测试清理都不会顺带清这三张表——这些行没人认领、也没有 agent 可唤醒，`reap` 只处理
超时和超租约，管不到它们。

口径见 `docs/agent-bridge.md` §容错契约：**行真的没了才是孤儿**，软删（`status='disabled'`）
的 agent 行还在，它的唤醒仍可能被 listener 认领后走 `agent.deleted` 流程，不清。

- 默认只读：按表打印孤儿条数（`wake_queue` / `wake_policy` / `run_record`）+ 总数。
- `--apply` 才真删；删完打印每张表实际删了多少行。
- 清理逻辑走 `ReapOrphanWakes` 用例，SQL 只在 `SqlEventStore` 一处。
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.shared.events.application.wake import ReapOrphanWakes
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import dispose_engine, session_scope

# 打印顺序与判据里的表顺序一致（脚本只负责展示，判据不在这里）
_TABLES = ("wake_queue", "wake_policy", "run_record")


async def _run(*, apply: bool) -> int:
    """返回退出码：0 = 正常（有无孤儿都是 0，孤儿是数据残留不是错误）。"""
    try:
        async with session_scope() as session:
            store = SqlEventStore(session)
            report = await store.inspect_orphan_wakes()
            print("orphan rows:")
            for table in _TABLES:
                print(f"  {table}: {report[table]}")
            print(f"  total: {report['total']}")
            if report["total"] == 0:
                print("nothing to purge")
                return 0
            if not apply:
                print("dry run: nothing deleted; re-run with --apply to purge")
                return 0
            print(f"purging {report['total']} rows ...")
            purged = await ReapOrphanWakes(store).execute()
            print(f"purged {purged['total']} rows:")
            for table in _TABLES:
                print(f"  {table}: {purged[table]}")
        return 0
    finally:
        # 与查询在同一个事件循环里释放连接池，避免 asyncpg "Event loop is closed" 噪声
        await dispose_engine()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="清理孤儿唤醒与订阅（agent 行已不存在）"
    )
    parser.add_argument("--apply", action="store_true", help="真删；不加则只读盘点")
    args = parser.parse_args()
    try:
        sys.exit(asyncio.run(_run(apply=args.apply)))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
