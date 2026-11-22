"""一次性清理孤儿唤醒行（`wake_queue.agent_id` 指向的 agent 行已不存在）。

用法（在 `backend/` 下）：
    .venv/Scripts/python.exe -m scripts.purge_orphan_wakes            # 只读盘点（默认）
    .venv/Scripts/python.exe -m scripts.purge_orphan_wakes --apply    # 真删

孤儿从哪来：`agent` 表归 identity 域，跨域刻意不加外键，所以任何 agent 硬删 / 库还原 /
测试清理都不会顺带清 `wake_queue`——这些行没人认领、也没有 agent 可唤醒，`reap` 只处理
超时和超租约，管不到它们。

口径见 `docs/agent-bridge.md` §容错契约：**行真的没了才是孤儿**，软删（`status='disabled'`）
的 agent 行还在，它的唤醒仍可能被 listener 认领后走 `agent.deleted` 流程，不清。

- 默认只读：打印孤儿条数、按状态分布、涉及的 agent_id（前 10 个）。
- `--apply` 才真删；删前打印要删多少行，删完打印实际删了多少行。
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


async def _run(*, apply: bool, top_agents: int) -> int:
    """返回退出码：0 = 正常（有无孤儿都是 0，孤儿是数据残留不是错误）。"""
    try:
        async with session_scope() as session:
            store = SqlEventStore(session)
            report = await store.inspect_orphan_wakes(top_agents=top_agents)
            print(f"orphan wakes: {report.total}")
            if report.by_status:
                dist = "，".join(f"{k}={v}" for k, v in report.by_status.items())
                print(f"by status: {dist}")
            if report.agent_ids:
                ids = ", ".join(str(i) for i in report.agent_ids)
                print(f"agent ids (top {min(top_agents, len(report.agent_ids))}): {ids}")
            if report.total == 0:
                print("nothing to purge")
                return 0
            if not apply:
                print("dry run: nothing deleted; re-run with --apply to purge")
                return 0
            print(f"purging {report.total} rows ...")
            purged = await ReapOrphanWakes(store).execute()
            print(f"purged {purged} rows")
        return 0
    finally:
        # 与查询在同一个事件循环里释放连接池，避免 asyncpg "Event loop is closed" 噪声
        await dispose_engine()


def main() -> None:
    parser = argparse.ArgumentParser(description="清理孤儿唤醒行（agent 行已不存在）")
    parser.add_argument("--apply", action="store_true", help="真删；不加则只读盘点")
    parser.add_argument("--top-agents", type=int, default=10, help="列出前 N 个 agent_id")
    args = parser.parse_args()
    try:
        sys.exit(asyncio.run(_run(apply=args.apply, top_agents=args.top_agents)))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
