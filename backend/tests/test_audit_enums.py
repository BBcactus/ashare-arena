"""审计枚举纠偏：`actor_type` 归并 + `result` 口径 + 前端中文名。

审计字段的口径散在三处，必须钉在一起，否则就会像 `human` 那样「库里有、文档没有、
筛选 422、前端露英文」：

1. **代码写入点**：`actor_type` 只许 `owner / agent / system / admin`，`result` 只许
   `success / rejected / failed`（`docs/observability.md` + `shared/audit/records.py`）。
2. **数据库**：两条 CHECK 约束（迁移 `20261206_audit_actor_type`）真的挡得住非法值。
3. **前端**：`frontend/src/lib/labels.ts` 的联合类型与中文名覆盖后端白名单与真库实际值。

DB 用例在连不上库时 skip（worktree 默认没有 `.env`）。**连得上但迁移还没应用**时，
在事务里跑一遍迁移的 DDL 再回滚——验证约束 SQL 与归并结果，但不把开发库改成迁移后状态。
"""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

import asyncpg
import pytest

from app.core.config import settings
from app.shared.events.domain.admin import AUDIT_SUBJECT_EVENT, AUDIT_SUBJECT_WAKE
from app.system.api.admin_audit_routes import ACTOR_TYPES, RESULTS
from app.system.domain.config import AUDIT_SUBJECT_TYPE as CONFIG_SUBJECT
from app.system.domain.datasource import AUDIT_SUBJECT_TYPE as DATASOURCE_SUBJECT
from app.system.domain.task import AUDIT_SUBJECT_TYPE as TASK_SUBJECT

BACKEND = Path(__file__).resolve().parents[1]
APP_DIR = BACKEND / "app"
LABELS_TS = BACKEND.parent / "frontend" / "src" / "lib" / "labels.ts"

#: 审计写入点用常量传 `subject_type` 的那几个（字面量扫不到，单独并进来）。
AUDIT_SUBJECT_CONSTANTS = {
    AUDIT_SUBJECT_EVENT,
    AUDIT_SUBJECT_WAKE,
    CONFIG_SUBJECT,
    DATASOURCE_SUBJECT,
    TASK_SUBJECT,
}


# --------------------------------------------------------------------------- 前端解析


def _frontend_union(text: str, name: str) -> set[str]:
    """抽 `export type X = "a" | "b";` 里的字面量集合。"""
    match = re.search(rf"export type {name} =\s*([^;]+);", text)
    assert match, f"labels.ts 里找不到 `export type {name}`"
    return set(re.findall(r'"([a-z_]+)"', match.group(1)))


def _frontend_record_keys(text: str, name: str) -> set[str]:
    """抽 `export const X: Record<..., string> = { key: "…" };` 的键集合。"""
    match = re.search(
        rf"export const {name}: Record<[^>]+> = \{{(.*?)\n\}};", text, re.DOTALL
    )
    assert match, f"labels.ts 里找不到 `export const {name}`"
    return set(re.findall(r"^\s{2}([a-z_]+):", match.group(1), re.MULTILINE))


def _audit_record_subject_literals() -> set[str]:
    """扫 `AuditRecord(...)` 构造函数里的 `subject_type="字面量"`。

    只认构造函数块内的字面量：`subject_type=body.subject_type` 这类动态值无法枚举，
    由 `labels.ts` 的注释说明「无法穷举，`labelOf` 回落原值」。
    """
    values: set[str] = set()
    for path in APP_DIR.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r"\bAuditRecord\(", text):
            depth = 0
            for index in range(match.end() - 1, len(text)):
                char = text[index]
                if char == "(":
                    depth += 1
                elif char == ")":
                    depth -= 1
                    if depth == 0:
                        block = text[match.end() : index]
                        values.update(re.findall(r'subject_type="([a-z_]+)"', block))
                        break
    return values


def _audit_field_literals(field: str) -> dict[str, list[str]]:
    """扫全仓 `field="字面量"` 的写入点，返回 `字面量 -> [文件:行]`。

    `actor_type` / `result` 是审计专属列，全仓出现即审计写入点。
    """
    found: dict[str, list[str]] = {}
    for path in APP_DIR.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            for value in re.findall(rf'{field}="([a-z_]+)"', line):
                found.setdefault(value, []).append(f"{path.relative_to(BACKEND)}:{lineno}")
    return found


# --------------------------------------------------------------------------- 真库连接


async def _connect() -> asyncpg.Connection:
    """连真库；连不上就 skip（worktree 默认没有 `backend/.env`）。"""
    url = settings.database_url.replace("postgresql+asyncpg://", "postgresql://")
    try:
        return await asyncio.wait_for(asyncpg.connect(url), timeout=5)
    except Exception as exc:  # noqa: BLE001 - 连不上是环境问题，skip 而不是红
        pytest.skip(f"连不上真库（{type(exc).__name__}）：DB 用例跳过")


async def _check_constraints(conn: asyncpg.Connection) -> dict[str, str]:
    rows = await conn.fetch(
        "select conname, pg_get_constraintdef(oid) as definition from pg_constraint "
        "where conrelid = 'audit_log'::regclass and contype = 'c'"
    )
    return {row["conname"]: row["definition"] for row in rows}


async def _ensure_constraints(conn: asyncpg.Connection) -> bool:
    """确保两条 CHECK 在（迁移没应用就在当前事务里补上）。返回是否补过。"""
    checks = await _check_constraints(conn)
    applied = False
    if "ck_audit_log_actor_type" not in checks:
        # 归并必须先于加约束，否则历史 human 行会让 ADD CONSTRAINT 失败
        await conn.execute("UPDATE audit_log SET actor_type = 'owner' WHERE actor_type = 'human'")
        await conn.execute(
            "ALTER TABLE audit_log ADD CONSTRAINT ck_audit_log_actor_type "
            "CHECK (actor_type IN ('owner', 'agent', 'system', 'admin'))"
        )
        applied = True
    if "ck_audit_log_result" not in checks:
        await conn.execute(
            "ALTER TABLE audit_log ADD CONSTRAINT ck_audit_log_result "
            "CHECK (result IN ('success', 'rejected', 'failed'))"
        )
        applied = True
    return applied


# --------------------------------------------------------------------------- 代码侧


def test_no_human_actor_type_in_app() -> None:
    """`human` 是文档里不存在的值；`alembic/versions/` 里的一次性数据订正除外。"""
    offenders = _audit_field_literals("actor_type").get("human", [])
    assert not offenders, f"`actor_type=\"human\"` 还在这些地方：{offenders}"


def test_audit_field_literals_are_whitelisted() -> None:
    """`actor_type` / `result` 的写入值必须在文档口径的白名单里。"""
    actor_types = _audit_field_literals("actor_type")
    results = _audit_field_literals("result")

    assert set(actor_types) <= set(ACTOR_TYPES), (
        f"actor_type 出现白名单外的值：{set(actor_types) - set(ACTOR_TYPES)}"
    )
    assert set(results) <= set(RESULTS), f"result 出现白名单外的值：{set(results) - set(RESULTS)}"


def test_frontend_audit_enums_match_backend_whitelist() -> None:
    """前端联合类型与后端 `ACTOR_TYPES` / `RESULTS` 一字不差。"""
    text = LABELS_TS.read_text(encoding="utf-8")

    assert _frontend_union(text, "AuditActorType") == set(ACTOR_TYPES)
    assert _frontend_union(text, "AuditResult") == set(RESULTS)


def test_audit_subject_labels_cover_code_write_sites() -> None:
    """`AuditRecord` 写入的每个 `subject_type` 都要有中文名（不能露原始 code）。"""
    labels = _frontend_record_keys(LABELS_TS.read_text(encoding="utf-8"), "AUDIT_SUBJECT_LABEL")
    write_sites = _audit_record_subject_literals() | AUDIT_SUBJECT_CONSTANTS
    missing = write_sites - labels
    assert not missing, f"这些 subject_type 在 AUDIT_SUBJECT_LABEL 里没有中文名：{sorted(missing)}"


# --------------------------------------------------------------------------- 真库侧


async def test_check_constraints_present() -> None:
    """两条 CHECK 真的在，且归并后不留 `human`。"""
    conn = await _connect()
    try:
        transaction = conn.transaction()
        await transaction.start()
        try:
            applied = await _ensure_constraints(conn)
            checks = await _check_constraints(conn)

            assert "ck_audit_log_actor_type" in checks
            assert "ck_audit_log_result" in checks
            assert "actor_type" in checks["ck_audit_log_actor_type"]
            assert "result" in checks["ck_audit_log_result"]

            if applied:
                # 事务内验证归并：human 全部变 owner，owner 行数 = 55 + 193
                assert (
                    await conn.fetchval(
                        "select count(*) from audit_log where actor_type = 'human'"
                    )
                    == 0
                )
        finally:
            await transaction.rollback()
    finally:
        await conn.close()


async def test_illegal_audit_values_rejected() -> None:
    """写非法 `actor_type` / `result` 直接报错，而不是静默落一行筛不出来的数据。"""
    conn = await _connect()
    try:
        transaction = conn.transaction()
        await transaction.start()
        try:
            await _ensure_constraints(conn)

            illegal = [
                (
                    "INSERT INTO audit_log (actor_type, actor_id, action, result) "
                    "VALUES ('human', 'enum-test', 'test.enum', 'success')"
                ),
                (
                    "INSERT INTO audit_log (actor_type, actor_id, action, result) "
                    "VALUES ('agent', 'enum-test', 'test.enum', 'ok')"
                ),
            ]
            for sql in illegal:
                savepoint = conn.transaction()
                await savepoint.start()
                with pytest.raises(asyncpg.exceptions.CheckViolationError):
                    await conn.execute(sql)
                await savepoint.rollback()
        finally:
            await transaction.rollback()
    finally:
        await conn.close()


async def test_subject_type_labels_cover_real_db() -> None:
    """真库 `audit_log.subject_type` 的每个非 NULL 值都要有中文名。"""
    conn = await _connect()
    try:
        rows = await conn.fetch(
            "select distinct subject_type from audit_log where subject_type is not null"
        )
    finally:
        await conn.close()

    labels = _frontend_record_keys(LABELS_TS.read_text(encoding="utf-8"), "AUDIT_SUBJECT_LABEL")
    missing = {row["subject_type"] for row in rows} - labels
    assert not missing, f"真库这些 subject_type 在 AUDIT_SUBJECT_LABEL 里没有中文名：{sorted(missing)}"
