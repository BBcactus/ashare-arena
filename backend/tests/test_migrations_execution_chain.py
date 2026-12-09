"""执行链迁移（PR-2）：单头 + upgrade/downgrade 往返 + ORM 漂移。

为什么单独建 schema：`oms_order` 是共享开发库里的真表，测试不能直接 downgrade
（会把别的 worktree 正在用的列删掉）。这里在随机 schema 里搭出迁移依赖的最小前置
（`capital_account` / `oms_order` / `risk_breaker`），只跑本文件自己的 upgrade/downgrade，
结束后 `DROP SCHEMA ... CASCADE`。

全库级的 `alembic check` 仍是交付门禁（见 changelog 条目）；本用例额外把两张新表和
两张老表的新增列反射回来，与 ORM 的定义逐列比对，防止「迁移建了、模型没改」的漂移。
"""
from __future__ import annotations

import ast
import pathlib
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.config import get_settings
from app.trading.infrastructure.models import (
    OmsOrder,
    OmsOrderReject,
    OmsOrderTrigger,
    RiskBreaker,
)

VERSIONS = pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions"
REVISION = "20261264_execution_chain"
PREVIOUS = "20261263_etl_source_merge"
MIGRATION_FILE = VERSIONS / f"{REVISION}.py"


def _assignments(path: pathlib.Path) -> dict[str, object]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: dict[str, object] = {}
    for node in tree.body:
        if not isinstance(node, ast.AnnAssign | ast.Assign):
            continue
        targets = [node.target] if isinstance(node, ast.AnnAssign) else node.targets
        names = [t.id for t in targets if isinstance(t, ast.Name)]
        if not names or names[0] not in {"revision", "down_revision"}:
            continue
        try:
            found[names[0]] = ast.literal_eval(node.value)
        except ValueError:  # pragma: no cover - 非字面量声明直接忽略
            continue
    return found


def _heads() -> set[str]:
    revisions: dict[str, object] = {}
    referenced: set[str] = set()
    for path in sorted(VERSIONS.glob("*.py")):
        data = _assignments(path)
        revision = data.get("revision")
        if not isinstance(revision, str):
            continue
        revisions[revision] = data.get("down_revision")
        down = data.get("down_revision")
        if isinstance(down, str):
            referenced.add(down)
        elif isinstance(down, list | tuple):
            referenced.update(down)
    return set(revisions) - referenced


def _ancestors(revision: str) -> set[str]:
    """`revision` 自己 + 沿 down_revision 可达的全部祖先（merge 点会走两支）。"""
    graph = _parents()
    seen: set[str] = set()
    queue = [revision]
    while queue:
        current = queue.pop()
        if current in seen:
            continue
        seen.add(current)
        queue.extend(graph.get(current, []))
    return seen


def test_down_revision_follows_previous_head() -> None:
    """本片必须接在当前单头后面，不能凭空分叉。

    只断言「迁移图单头 + 本片在该头的祖先链上」，不写死当前头号——每加一片迁移就
    回来改一次硬编码头号，测试会变成绊脚石而不是守卫（item 60 起改为不变量）。
    """
    data = _assignments(MIGRATION_FILE)
    assert data["revision"] == REVISION
    assert data["down_revision"] == PREVIOUS
    heads = _heads()
    assert len(heads) == 1, f"迁移图出现多头：{sorted(heads)}"
    [head] = heads
    assert REVISION in _ancestors(head), f"{REVISION} 不在单头 {head} 的祖先链上（分叉了）"


@asynccontextmanager
async def _temp_schema() -> AsyncIterator[tuple[AsyncEngine, str]]:
    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    schema = f"pr2_exec_{uuid.uuid4().hex[:12]}"
    try:
        async with engine.connect() as conn:
            await conn.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
            await conn.commit()
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
        await engine.dispose()
        pytest.skip(f"执行链迁移往返需要真库：{exc}")

    try:
        yield engine, schema
    finally:
        async with engine.connect() as conn:
            await conn.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await conn.commit()
        await engine.dispose()


@asynccontextmanager
async def _scoped(engine: AsyncEngine, schema: str):
    async with engine.connect() as conn:
        await conn.execute(sa.text(f'SET search_path TO "{schema}", pg_catalog'))
        yield conn


def _prerequisites(conn: sa.Connection) -> None:
    """迁移只依赖这三张表的少量列；用最小 DDL 复刻，避免跑几百条历史迁移。"""
    statements = [
        "CREATE TABLE capital_account (id UUID PRIMARY KEY)",
        (
            "CREATE TABLE oms_order (id BIGSERIAL PRIMARY KEY, agent_id UUID NULL, "
            "status TEXT NOT NULL DEFAULT 'submitted', "
            "submitted_at TIMESTAMPTZ NOT NULL DEFAULT now())"
        ),
        """
        CREATE TABLE risk_breaker (
            id BIGSERIAL PRIMARY KEY,
            account_id UUID NOT NULL,
            kind TEXT NOT NULL,
            day DATE NOT NULL,
            CONSTRAINT uq_risk_breaker_account_day_kind UNIQUE (account_id, kind, day)
        )
        """,
        (
            "INSERT INTO oms_order (agent_id) VALUES (NULL), "
            "('00000000-0000-0000-0000-000000000001')"
        ),
    ]
    for statement in statements:
        conn.execute(sa.text(statement))


def _load_migration() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location(REVISION, MIGRATION_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _parents() -> dict[str, list[str]]:
    """revision → down_revision 列表（合并点可能不止一个父）。"""
    graph: dict[str, list[str]] = {}
    for path in sorted(VERSIONS.glob("*.py")):
        data = _assignments(path)
        rev = data.get("revision")
        if not isinstance(rev, str):
            continue
        down = data.get("down_revision")
        if isinstance(down, str):
            graph[rev] = [down]
        elif isinstance(down, list | tuple):
            graph[rev] = [d for d in down if isinstance(d, str)]
        else:
            graph[rev] = []
    return graph


def _chain_after(revision: str) -> list[pathlib.Path]:
    """`revision` 之后（沿任意父链）的迁移文件，按 BFS 升级顺序返回。"""
    graph = _parents()
    by_rev: dict[str, pathlib.Path] = {}
    for path in sorted(VERSIONS.glob("*.py")):
        rev = _assignments(path).get("revision")
        if isinstance(rev, str):
            by_rev[rev] = path
    children: dict[str, list[str]] = {}
    for rev, downs in graph.items():
        for down in downs:
            children.setdefault(down, []).append(rev)
    seen = {revision}
    queue = [revision]
    order: list[str] = []
    while queue:
        current = queue.pop(0)
        for child in children.get(current, []):
            if child not in seen:
                seen.add(child)
                order.append(child)
                queue.append(child)
    return [by_rev[rev] for rev in order if rev in by_rev]


def _later_table_migrations() -> list[pathlib.Path]:
    """本用例比对的两张表，后续迁移若还在加列，就必须一起升级再比对。"""
    watched = ("oms_order_trigger", "oms_order_reject")
    return [
        path
        for path in _chain_after(REVISION)
        if any(name in path.read_text(encoding="utf-8") for name in watched)
    ]


def _load(path: pathlib.Path) -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(conn: sa.Connection, fn: Any) -> None:
    """在给定连接上执行迁移函数（Alembic 的 op 代理指向临时 schema 连接）。

    `autocommit_block()` 要求 MigrationContext 自己持有一个事务句柄
    （`context._transaction`）。如果连接上已经有事务，configure 会判定为
    「外部事务」而不接管，块内断言失败；所以先提交干净，再照 `command.upgrade`
    的写法 `with context.begin_transaction()`。
    """
    if conn.in_transaction():
        conn.commit()
    context = MigrationContext.configure(conn)
    with context.begin_transaction(), Operations.context(context):
        fn()


async def _columns(conn: sa.Connection, table: str) -> dict[str, tuple[str, bool]]:
    rows = (
        await conn.execute(
            sa.text(
                """
                SELECT column_name, data_type, is_nullable
                  FROM information_schema.columns
                 WHERE table_schema = current_schema() AND table_name = :table
                """
            ),
            {"table": table},
        )
    ).all()
    return {name: (dtype, nullable == "YES") for name, dtype, nullable in rows}


async def _indexes(conn: sa.Connection, table: str) -> set[str]:
    rows = (
        await conn.execute(
            sa.text(
                """
                SELECT indexname FROM pg_indexes
                 WHERE schemaname = current_schema() AND tablename = :table
                """
            ),
            {"table": table},
        )
    ).all()
    return {row[0] for row in rows}


async def _assert_matches_orm(conn: sa.Connection, table: sa.Table) -> None:
    reflected = await conn.run_sync(
        lambda sync_conn: sa.Table(
            table.name, sa.MetaData(), autoload_with=sync_conn
        )
    )
    orm_columns = {column.name for column in table.columns}
    reflected_columns = {column.name for column in reflected.columns}
    assert reflected_columns == orm_columns, (
        f"{table.name} 迁移与 ORM 列不一致："
        f"仅迁移有 {reflected_columns - orm_columns}，仅 ORM 有 {orm_columns - reflected_columns}"
    )
    for name in orm_columns:
        assert reflected.c[name].nullable == table.c[name].nullable, (
            f"{table.name}.{name} nullable 不一致"
        )


@pytest.mark.asyncio(loop_scope="session")
async def test_upgrade_downgrade_roundtrip() -> None:
    module = _load_migration()
    async with _temp_schema() as (engine, schema), _scoped(engine, schema) as conn:
        await conn.run_sync(_prerequisites)
        await conn.run_sync(lambda sync_conn: _run(sync_conn, module.upgrade))
        # 本片之后仍有迁移给这两张表加列（如 20261271 的行情身份三列），
        # 不补跑就会把正常演进误报成「ORM 比迁移多列」的漂移。
        for later in _later_table_migrations():
            later_module = _load(later)
            await conn.run_sync(
                lambda sync_conn, m=later_module: _run(sync_conn, m.upgrade)
            )

        trigger_columns = await _columns(conn, "oms_order_trigger")
        assert "child_idempotency_key" in trigger_columns
        assert "last_observed_price" in trigger_columns
        reject_columns = await _columns(conn, "oms_order_reject")
        assert "price_band" in reject_columns
        order_columns = await _columns(conn, "oms_order")
        added = {"origin", "parent_trigger_id", "replaces_order_id", "priority"}
        assert added <= set(order_columns)
        assert (await _columns(conn, "risk_breaker"))["rule"][1] is True

        assert {
            "ix_oms_order_trigger_account_status",
            "ix_oms_order_trigger_status_valid_until",
            "ix_oms_order_trigger_code_status",
            "ix_oms_order_trigger_oco_group",
            "ix_oms_order_trigger_child_order",
            "ix_oms_order_trigger_parent_order",
        } <= await _indexes(conn, "oms_order_trigger")
        assert {
            "ix_oms_order_reject_account_created",
            "ix_oms_order_reject_agent_created",
            "ix_oms_order_reject_reason_created",
        } <= await _indexes(conn, "oms_order_reject")
        assert {
            "ix_oms_order_queue_order",
            "ix_oms_order_parent_trigger",
        } <= await _indexes(conn, "oms_order")

        # 回填：agent_id 为空 → admin，其余 agent；priority 全部 100。
        origins = (
            await conn.execute(
                sa.text("SELECT origin, priority FROM oms_order ORDER BY id")
            )
        ).all()
        assert [row[0] for row in origins] == ["admin", "agent"]
        assert {row[1] for row in origins} == {100}

        # 反射比对：迁移建出来的两张新表 + 两张老表的新增列与 ORM 一致。
        await _assert_matches_orm(conn, OmsOrderTrigger.__table__)
        await _assert_matches_orm(conn, OmsOrderReject.__table__)
        for table in (OmsOrder.__table__, RiskBreaker.__table__):
            reflected = await conn.run_sync(
                lambda sync_conn, t=table: sa.Table(
                    t.name, sa.MetaData(), autoload_with=sync_conn
                )
            )
            for name in {
                "origin",
                "parent_trigger_id",
                "replaces_order_id",
                "priority",
                "rule",
            } & {column.name for column in table.columns}:
                assert name in reflected.c

        await conn.run_sync(lambda sync_conn: _run(sync_conn, module.downgrade))
        remaining = (
            await conn.execute(
                sa.text(
                    """
                    SELECT to_regclass('oms_order_trigger'), to_regclass('oms_order_reject')
                    """
                )
            )
        ).one()
        assert remaining == (None, None)
        downgraded = await _columns(conn, "oms_order")
        assert not added & set(downgraded)
        assert "rule" not in await _columns(conn, "risk_breaker")

        # 再升一次：确认 downgrade 没留下不可逆状态（索引/默认值都能重建）。
        await conn.run_sync(lambda sync_conn: _run(sync_conn, module.upgrade))
        assert "ix_oms_order_queue_order" in await _indexes(conn, "oms_order")
