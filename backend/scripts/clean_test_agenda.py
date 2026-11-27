"""清理 276 调研里点名的测试脏数据（A4/B2）：只改 `status`，不删行。

为什么只改状态：这些行都是真实跑过的测试痕迹（`agenda_item` 的 question 里写着
item2xx / 复验 / 自测 / 验收 / prompt audit / token 自检 / 重装 / MCP 工具测试），
删掉会连带丢审计线索；置成 `dropped` / `failed` 后它们不再进未结议程、不再被派发，
需要时还能按 id 回滚。

用法（在 `backend/` 下）：
    .venv/Scripts/python.exe -m scripts.clean_test_agenda              # 只读，打印要改哪些行
    .venv/Scripts/python.exe -m scripts.clean_test_agenda --dry-run    # 同上（显式写法）
    .venv/Scripts/python.exe -m scripts.clean_test_agenda --apply      # 备份 + 真改

`--apply` 会先把命中的原始行写到 `clean-test-agenda-backup.json`（含原 status 与
回滚 SQL），改完打印变更行数；只改 status，回滚就是把 status 改回原值。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from app.core.config import settings

#: agent 3 的测试议程（item 224/227 自检、prompt audit、listener 重装、244 复验…）
AGENDA_IDS_AGENT_3 = (74, 75, 76, 77, 79, 80, 84, 85, 99, 105, 106, 107, 152)
#: agent 4 的测试议程（item 227 验收）
AGENDA_IDS_AGENT_4 = (81, 82, 83)
#: 永久 pending 的脏任务（建了就没人接，也不该再占「待办」）
TASK_PENDING_IDS = (1977, 5098, 9157)
#: declined 但 decline_reason 是乱码的任务
TASK_DECLINED_IDS = (5411,)

AGENDA_TARGET = "dropped"
TASK_TARGET = "failed"


def _ids(*groups: tuple[int, ...]) -> list[int]:
    return sorted({item for group in groups for item in group})


async def _fetch(
    conn: AsyncConnection, sql: str, ids: list[int]
) -> list[dict[str, Any]]:
    rows = await conn.execute(text(sql), {"ids": ids})
    return [dict(row._mapping) for row in rows]


def _print_agenda(rows: list[dict[str, Any]], ids: list[int]) -> None:
    by_agent: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        by_agent.setdefault(int(row["agent_id"]), []).append(row)
    for agent_id in sorted(by_agent):
        print(f"\n  agent {agent_id}（{len(by_agent[agent_id])} 条）")
        for row in by_agent[agent_id]:
            print(
                f"    id={row['id']:<4} status={row['status']:<8} "
                f"due_at={row['due_at']} note={row['result_note_id']} "
                f"{str(row['question'])[:48]}"
            )
    missing = sorted(set(ids) - {int(row["id"]) for row in rows})
    if missing:
        print(f"\n  ! 库里找不到这些 id（跳过）: {missing}")


def _print_tasks(rows: list[dict[str, Any]], ids: list[int]) -> None:
    print()
    for row in rows:
        print(
            f"    id={row['id']:<5} status={row['status']:<9} "
            f"{row['from_agent_id']}→{row['to_agent_id']} {str(row['title'])[:40]}"
        )
    missing = sorted(set(ids) - {int(row["id"]) for row in rows})
    if missing:
        print(f"  ! 库里找不到这些 task id（跳过）: {missing}")


async def _update_status(
    conn: AsyncConnection, *, table: str, ids: list[int], target: str
) -> int:
    """只改 status 与 updated_at（`agent_task` 有 updated_at，`agenda_item` 没有）。"""
    if not ids:
        return 0
    sets = "status = :target"
    if table == "agent_task":
        sets += ", updated_at = now()"
    result = await conn.execute(
        text(f"update {table} set {sets} where id = any(:ids) and status <> :target"),
        {"ids": ids, "target": target},
    )
    return int(result.rowcount or 0)


async def _run(apply: bool, out: Path) -> int:
    agenda_ids = _ids(AGENDA_IDS_AGENT_3, AGENDA_IDS_AGENT_4)
    task_ids = _ids(TASK_PENDING_IDS, TASK_DECLINED_IDS)
    engine = create_async_engine(settings.database_url, future=True)

    async with engine.begin() as conn:
        agenda_rows = await _fetch(
            conn,
            "select id, agent_id, status, due_at, result_note_id, question "
            "from agenda_item where id = any(:ids) order by agent_id, id",
            agenda_ids,
        )
        task_rows = await _fetch(
            conn,
            "select id, from_agent_id, to_agent_id, status, title, decline_reason "
            "from agent_task where id = any(:ids) order by id",
            task_ids,
        )

        print("=" * 72)
        print(f"agenda_item → {AGENDA_TARGET}（{len(agenda_rows)}/{len(agenda_ids)} 条命中）")
        print("=" * 72)
        _print_agenda(agenda_rows, agenda_ids)

        print()
        print("=" * 72)
        print(f"agent_task → {TASK_TARGET}（{len(task_rows)}/{len(task_ids)} 条命中）")
        print("=" * 72)
        _print_tasks(task_rows, task_ids)

        report = {
            "agenda_item": {"target": AGENDA_TARGET, "rows": agenda_rows},
            "agent_task": {"target": TASK_TARGET, "rows": task_rows},
        }

        if not apply:
            print(
                f"\n[只读] 未改任何行。加 --apply 才把上面 "
                f"{len(agenda_rows)} 条议程置 {AGENDA_TARGET}、{len(task_rows)} 条任务置 "
                f"{TASK_TARGET}（原值先备份到 {out}）。"
            )
            return 0

        out.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        print(f"\n原值已备份 {out.resolve()}")

        agenda_changed = await _update_status(
            conn, table="agenda_item", ids=[int(r["id"]) for r in agenda_rows], target=AGENDA_TARGET
        )
        task_changed = await _update_status(
            conn, table="agent_task", ids=[int(r["id"]) for r in task_rows], target=TASK_TARGET
        )

    print("\n" + "=" * 72)
    print(f"已改：agenda_item {agenda_changed} 行 → {AGENDA_TARGET}；"
          f"agent_task {task_changed} 行 → {TASK_TARGET}")
    for table, ids in (("agenda_item", [int(r["id"]) for r in agenda_rows]),
                       ("agent_task", [int(r["id"]) for r in task_rows])):
        if ids:
            print(f"  回滚 {table}: update {table} set status = <原值> where id in {tuple(ids)}")
    print("只改 status、没删行，原值见备份文件；要回滚按上面 SQL 把 status 改回去。")
    print("=" * 72)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="清理测试议程与脏任务（只改 status）")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只打印要改的行（默认行为）")
    mode.add_argument("--apply", action="store_true", help="真改，原值写备份文件")
    ap.add_argument(
        "--out", default="clean-test-agenda-backup.json", help="原值备份文件路径"
    )
    args = ap.parse_args()
    try:
        return asyncio.run(_run(args.apply, Path(args.out)))
    except DBAPIError as exc:
        # 连库失败只可能是环境问题（backend/.env 的 DATABASE_URL / 中间件没起），
        # 打原始错误 + 怎么查，不留一段 asyncpg 栈。
        print(f"连库失败：{exc.orig or exc}", file=sys.stderr)
        print("检查 backend/.env 的 DATABASE_URL，或先起中间件（见 docs/deploy-local.md）。", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
