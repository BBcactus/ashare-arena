"""数据清理（2026-11-23 开盘前）：只读巡检 → 备份 → 删除。

用法（在 backend/ 下）：
    .venv/Scripts/python.exe -m scripts.cleanup_dirty_data            # 只读巡检
    .venv/Scripts/python.exe -m scripts.cleanup_dirty_data --apply    # 巡检 + 备份 + 真删

保留：user_account id=1（awu）及其 principal、agent 2/3/4（awu/awu-alpha/awu-beta）及其 principal/账户。
只清 A–E 五类：11-21 非交易日脏行、principal 孤儿、capital_account 孤儿、测试 agent、重复 user_account。

每条 DELETE 各自一个 savepoint，某张表列名不存在不会把整个事务打挂。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import date
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from app.core.config import settings

DIRTY_TABLES = ("zt_pool", "zb_pool", "dt_pool", "stock_flow", "emotion_daily")
DIRTY_DATE = date(2026, 11, 21)
KEEP_USER_IDS = (1,)
KEEP_AGENT_IDS = (2, 3, 4)
DROP_AGENT_IDS = (13, 71)

# 按 agent_id 引用的表（按外键依赖由浅到深：先删叶子，最后删 agent 本身）
AGENT_TABLES = (
    "agent_account_binding",
    "agent_conversation",
    "agent_record",
    "contest_entry",
    "chat_message",
    "chat_room_member",
    "agenda_item",
    "note",
    "plan",
    "desk",
    "watch_item",
    "wake_policy",
    "wake_queue",
    "run_record",
    "bridge_channel",
    "pairing_code",
    "principal_session",
    "risk_breaker",
    "role",
    "playbook",
    "oms_order",
    "apikey",
)
# 按 principal_id 引用的表
PRINCIPAL_TABLES = (
    "apikey",
    "capital_transfer",
    "user_capital",
    "principal_session",
    "risk_breaker",
    "pairing_code",
    "user_account",
    "capital_account",
)
# 账户下挂的表（按外键依赖由深到浅：oms_trade -> oms_order -> capital_account）
ACCOUNT_TABLES = (
    "oms_trade",
    "oms_ledger",
    "oms_roll",
    "oms_position",
    "oms_order",
    "risk_breaker",
    "agent_account_binding",
    "capital_transfer",
)


async def _try_delete(conn: AsyncConnection, sql: str, params: dict, label: str) -> int:
    """每条 DELETE 一个 savepoint：某张表列不存在就跳过，不打挂事务。"""
    try:
        async with conn.begin_nested():
            result = await conn.execute(text(sql), params)
            n = result.rowcount
        if n:
            print(f"    {label}: 删 {n} 行")
        return n
    except Exception as exc:  # noqa: BLE001 - 巡检脚本，失败即跳过
        print(f"    {label}: 跳过（{type(exc).__name__}: {str(exc).splitlines()[0][:90]}）")
        return 0


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真删（默认只读）")
    ap.add_argument("--out", default="cleanup-backup-20261123.json")
    args = ap.parse_args()

    engine = create_async_engine(settings.database_url, future=True)

    async with engine.begin() as conn:
        # ---------- 保留集合 ----------
        rows = await conn.execute(
            text("select principal_id from user_account where id = any(:ids)"), {"ids": list(KEEP_USER_IDS)}
        )
        keep_principal_ids = {r[0] for r in rows}
        rows = await conn.execute(
            text("select principal_id from agent where id = any(:ids) and principal_id is not null"),
            {"ids": list(KEEP_AGENT_IDS)},
        )
        keep_principal_ids |= {r[0] for r in rows}
        keep_principal_ids.discard(None)

        print("=" * 72)
        print(f"保留 principal_id: {sorted(keep_principal_ids)}")
        print("=" * 72)

        # ---------- A. 11-21 脏行 ----------
        print("\n--- A. 非交易日脏行 (trade_date=2026-11-21) ---")
        dirty: dict[str, list] = {}
        for table in DIRTY_TABLES:
            rows = await conn.execute(text(f"select * from {table} where trade_date = :d"), {"d": DIRTY_DATE})
            dirty[table] = [dict(r._mapping) for r in rows]
            print(f"  {table}: {len(dirty[table])} 行")

        # ---------- B. principal 孤儿 ----------
        print("\n--- B. principal 孤儿 ---")
        rows = await conn.execute(text("select id, kind, display_name from principal order by id"))
        all_principals = [dict(r._mapping) for r in rows]
        orphan_principals = [p for p in all_principals if p["id"] not in keep_principal_ids]
        orphan_principal_ids = [p["id"] for p in orphan_principals]
        print(f"  总 {len(all_principals)} 行，孤儿 {len(orphan_principals)} 行")
        for p in orphan_principals[:8]:
            print(f"    id={p['id']} {p['kind']} {p['display_name']}")
        if len(orphan_principals) > 8:
            print(f"    ... 还有 {len(orphan_principals) - 8} 行")

        # ---------- C. capital_account 孤儿 ----------
        print("\n--- C. capital_account 孤儿 ---")
        rows = await conn.execute(
            text(
                "select ca.id, ca.principal_id, ca.name, ca.initial_capital, ca.cash "
                "from capital_account ca "
                "where not exists (select 1 from principal p where p.id = ca.principal_id) "
                "order by ca.id"
            )
        )
        orphan_accounts = [dict(r._mapping) for r in rows]
        orphan_account_ids = [a["id"] for a in orphan_accounts]
        print(f"  {len(orphan_accounts)} 个")
        for a in orphan_accounts:
            print(f"    id={a['id']} principal={a['principal_id']} {a['name']} 初始={a['initial_capital']} 现金={a['cash']}")

        # ---------- D. 测试 agent ----------
        print("\n--- D. 测试 agent ---")
        rows = await conn.execute(
            text("select id, name, status from agent where id = any(:ids) order by id"), {"ids": list(DROP_AGENT_IDS)}
        )
        drop_agents = [dict(r._mapping) for r in rows]
        for a in drop_agents:
            print(f"    id={a['id']} {a['name']} {a['status']}")

        # ---------- E. 重复 user_account ----------
        print("\n--- E. 重复 user_account ---")
        rows = await conn.execute(
            text(
                "select id, username, principal_id, status from user_account "
                "where id <> all(:keep) order by id"
            ),
            {"keep": list(KEEP_USER_IDS)},
        )
        drop_users = [dict(r._mapping) for r in rows]
        for u in drop_users:
            print(f"    id={u['id']} {u['username']} principal={u['principal_id']} {u['status']}")

        # ---------- 备份 ----------
        report = {
            "keep_principal_ids": sorted(keep_principal_ids),
            "A_dirty_rows": dirty,
            "B_orphan_principals": orphan_principals,
            "C_orphan_accounts": orphan_accounts,
            "D_drop_agents": drop_agents,
            "E_drop_users": drop_users,
        }
        out = Path(args.out)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print(f"\n备份已写 {out.resolve()}")

        if not args.apply:
            print("\n[只读] 未删除任何行。加 --apply 才真删。")
            return 0

        # ---------- 执行删除 ----------
        print("\n" + "=" * 72)
        print("执行删除")
        print("=" * 72)

        print("\n  A. 非交易日脏行")
        for table in ("zt_pool", "stock_flow", "emotion_daily"):
            await _try_delete(
                conn, f"delete from {table} where trade_date = :d", {"d": DIRTY_DATE}, table
            )

        print("\n  D. 测试 agent（先叶子表，最后 agent 本身）")
        for table in AGENT_TABLES:
            await _try_delete(
                conn,
                f"delete from {table} where agent_id = any(:ids)",
                {"ids": list(DROP_AGENT_IDS)},
                table,
            )
        await _try_delete(
            conn,
            "update capital_account set owner_agent_id = null where owner_agent_id = any(:ids)",
            {"ids": list(DROP_AGENT_IDS)},
            "capital_account.owner_agent_id 置空",
        )
        await _try_delete(
            conn, "delete from agent where id = any(:ids)", {"ids": list(DROP_AGENT_IDS)}, "agent"
        )

        print("\n  E. 重复 user_account")
        drop_user_ids = [u["id"] for u in drop_users]
        if drop_user_ids:
            await _try_delete(
                conn,
                "delete from user_account where id = any(:ids)",
                {"ids": drop_user_ids},
                "user_account",
            )

        print("\n  C. 孤儿账户（含成交相关）")
        if orphan_account_ids:
            for table in ACCOUNT_TABLES:
                await _try_delete(
                    conn,
                    f"delete from {table} where account_id = any(:ids)",
                    {"ids": orphan_account_ids},
                    table,
                )
            await _try_delete(
                conn,
                "delete from capital_account where id = any(:ids)",
                {"ids": orphan_account_ids},
                "capital_account",
            )

        print("\n  B. principal 孤儿（最后删，上面都指向它）")
        if orphan_principal_ids:
            for table in PRINCIPAL_TABLES:
                await _try_delete(
                    conn,
                    f"delete from {table} where principal_id = any(:ids)",
                    {"ids": orphan_principal_ids},
                    table,
                )
            await _try_delete(
                conn,
                "delete from principal where id = any(:ids)",
                {"ids": orphan_principal_ids},
                "principal",
            )

        print("\n删除完成。")

    # ---------- 复核 ----------
    async with engine.begin() as conn:
        print("\n" + "=" * 72)
        print("复核")
        print("=" * 72)
        checks = (
            ("zt_pool 11-21", "select count(*) from zt_pool where trade_date = '2026-11-21'"),
            ("stock_flow 11-21", "select count(*) from stock_flow where trade_date = '2026-11-21'"),
            ("emotion_daily 11-21", "select count(*) from emotion_daily where trade_date = '2026-11-21'"),
            ("principal", "select count(*) from principal"),
            ("capital_account", "select count(*) from capital_account"),
            ("agent", "select count(*) from agent"),
            ("user_account", "select count(*) from user_account"),
        )
        for label, sql in checks:
            rows = await conn.execute(text(sql))
            print(f"  {label} = {[r[0] for r in rows][0]}")

    await engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
