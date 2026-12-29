#!/usr/bin/env python
"""判断「库里的 alembic 版本是否已经等于 head」——供 `start-dev` 在迁移锁抢不到时决策。

**为什么要这个脚本**：`start-dev` 自动跑 `alembic upgrade head`，拿不到迁移锁时
env.py 以退出码 3 结束。此时**不能盲目跳过迁移继续启动**：

- 持锁者可能是另一路刚起、正在升链的 `upgrade`——库还没到 head，后端起来会缺表/缺列；
- 持锁者也可能是 `alembic check` / `current` / `downgrade`（env.py 对所有 online 命令
  都取锁）——那就没有人在升级，库可能真的落后。默认空库全链 41.9s，30s 的默认等待
  根本不够第一路升完，所以「3 就继续启动」这个假设不成立（评审 P1）。

这里只回答一个问题：`alembic_version` 里的版本号是不是已经等于离线算出的 head。

- 是 → 退出码 0，调用方可以跳过本次自动迁移继续启动；
- 否（版本落后 / 版本表不存在 / 库里是不认识的 revision）→ 退出码 1 并打印实际值。

**不拿迁移锁**：head 走 `ScriptDirectory` 离线读取（不 import env.py、不连库），
库版本用 asyncpg 直连读一条 `SELECT`。两条路径都不会和持锁者互等——脚本本来就是在
「锁被别人占着」时才会被调用。

用法（在 `backend/` 下，与 alembic 同 cwd）：

    python -m scripts.check_alembic_at_head
"""

from __future__ import annotations

import asyncio
import sys

import asyncpg
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.core.config import settings


def _offline_heads() -> list[str]:
    """`alembic heads` 的离线等价物：只读 ini + versions/，不执行 env.py。"""
    return sorted(ScriptDirectory.from_config(Config("alembic.ini")).get_heads())


async def _db_versions(dsn: str) -> list[str]:
    conn = await asyncpg.connect(dsn)
    try:
        # 空库（还没跑过任何迁移）没有这张表：当成「无版本」，不是错误。
        has_table = await conn.fetchval(
            "SELECT to_regclass('alembic_version') IS NOT NULL"
        )
        if not has_table:
            return []
        rows = await conn.fetch("SELECT version_num FROM alembic_version")
        return sorted(str(row["version_num"]) for row in rows)
    finally:
        await conn.close()


def main() -> int:
    heads = _offline_heads()
    dsn = settings.database_url.replace("postgresql+asyncpg://", "postgresql://")
    try:
        versions = asyncio.run(_db_versions(dsn))
    except (OSError, asyncpg.PostgresError) as exc:
        # 连不上/没权限属于「状态不可知」：按未到 head 处理，让调用方停止启动。
        print(f"[fail] 读不到库里的 alembic 版本：{exc}", file=sys.stderr)
        return 1

    if len(heads) != 1:
        # 多头时 `upgrade head` 本身就会失败，不属于「可以继续启动」的任何情形。
        print(f"[fail] 迁移目录有 {len(heads)} 个 head：{heads}；不是单头，无法判断是否已到 head", file=sys.stderr)
        return 1
    if versions == heads:
        print(f"      库已在 head：{heads[0]}")
        return 0
    shown = versions or ["（无 alembic_version 行，空库）"]
    print(
        f"[fail] 库不在 head：当前 {shown}，head {heads[0]}。\n"
        "  说明另一路迁移可能仍在进行，或持锁者只是只读命令而库确实落后。\n"
        "  等迁移结束后重试；详见 docs/deployment.md §四·补·2。",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
