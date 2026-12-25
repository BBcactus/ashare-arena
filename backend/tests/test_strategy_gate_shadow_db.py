"""S2 DB 测试（item 640）：迁移往返 + 唯一约束 + 部分索引 + 信号幂等。

全部在随机临时 schema 中进行（结束 DROP SCHEMA CASCADE），不触碰共享测试库业务数据。
"""

from __future__ import annotations

import importlib.util
import pathlib
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import get_settings
from app.shared.kernel.errors import Conflict
from app.strategy.domain.rule_gate import StrategyReplayGate
from app.strategy.infrastructure.models import (
    StrategyCodeStateRow,
    StrategyDailyStateRow,
    StrategyReplayGateRow,
    StrategyRuleRow,
    StrategyRuleVersionRow,
    StrategyShadowObservationRow,
    StrategySignalRow,
    StrategySkipStatRow,
)
from app.strategy.infrastructure.rule_repository import SqlRuleRepository

VERSIONS = pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions"
REVISION = "20261315_strategy_gate_shadow"
PREVIOUS = "20261314_strategy_rules"
MIGRATION_FILE = VERSIONS / f"{REVISION}.py"

S2_TABLES = {
    "strategy_replay_gate",
    "strategy_shadow_observation",
    "strategy_signal",
    "strategy_code_state",
    "strategy_daily_state",
    "strategy_skip_stat",
}

NOW = datetime(2026, 11, 20, 2, 0, tzinfo=UTC)
ACCOUNT_ID = uuid4()


def _module_assignments(path: pathlib.Path) -> dict[str, object]:
    import ast

    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: dict[str, object] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        names = [t.id for t in targets if isinstance(t, ast.Name)]
        if not names or names[0] not in {"revision", "down_revision"}:
            continue
        try:
            found[names[0]] = ast.literal_eval(node.value)
        except ValueError:
            continue
    return found


def _load_migration() -> Any:
    spec = importlib.util.spec_from_file_location(REVISION, MIGRATION_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _heads() -> set[str]:
    revisions: dict[str, object] = {}
    referenced: set[str] = set()
    for path in sorted(VERSIONS.glob("*.py")):
        data = _module_assignments(path)
        rev = data.get("revision")
        if not isinstance(rev, str):
            continue
        revisions[rev] = data.get("down_revision")
        down = data.get("down_revision")
        if isinstance(down, str):
            referenced.add(down)
        elif isinstance(down, list | tuple):
            referenced.update(d for d in down if isinstance(d, str))
    return set(revisions) - referenced


def _down_map() -> dict[str, object]:
    out: dict[str, object] = {}
    for path in sorted(VERSIONS.glob("*.py")):
        data = _module_assignments(path)
        rev = data.get("revision")
        if isinstance(rev, str):
            out[rev] = data.get("down_revision")
    return out


def _ancestors(head: str) -> list[str]:
    down = _down_map()
    chain: list[str] = []
    cur: object = head
    while isinstance(cur, str) and cur not in chain:
        chain.append(cur)
        cur = down.get(cur)
    return chain


def test_revision_chain_single_head() -> None:
    data = _module_assignments(MIGRATION_FILE)
    assert data["revision"] == REVISION
    assert data["down_revision"] == PREVIOUS
    assert len(REVISION) <= 32
    heads = _heads()
    assert len(heads) == 1, f"迁移图多头：{sorted(heads)}"
    head = next(iter(heads))
    # S3 起新增后续迁移（20261316_strategy_execution）叠在本迁移之上，只允许单链扩展
    assert REVISION in _ancestors(head)


@asynccontextmanager
async def _temp_schema(prefix: str = "s2_db") -> AsyncIterator[tuple[AsyncEngine, str]]:
    settings = get_settings()
    engine = create_async_engine(settings.database_url)
    schema = f"{prefix}_{uuid.uuid4().hex[:12]}"
    try:
        async with engine.connect() as conn:
            await conn.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
            await conn.commit()
    except Exception as exc:  # noqa: BLE001 - 连不上库（无 PG）时跳过
        await engine.dispose()
        pytest.skip(f"需要真实 PG：{exc}")
    try:
        yield engine, schema
    finally:
        async with engine.connect() as conn:
            await conn.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await conn.commit()
        await engine.dispose()


def _run_migration(sync_conn: sa.Connection, fn: Any) -> None:
    if sync_conn.in_transaction():
        sync_conn.commit()
    context = MigrationContext.configure(sync_conn)
    with context.begin_transaction(), Operations.context(context):
        fn()


@pytest.mark.asyncio(loop_scope="session")
async def test_migration_upgrade_downgrade_upgrade_roundtrip() -> None:
    module = _load_migration()
    async with _temp_schema("s2_mig") as (engine, schema), engine.connect() as conn:
        await conn.execute(sa.text(f'SET search_path TO "{schema}", pg_catalog'))
        # 迁移 FK 只需被引用表的主键：最小策略版本前置
        await conn.execute(
            sa.text("CREATE TABLE strategy_rule_version (id BIGSERIAL PRIMARY KEY)")
        )
        await conn.commit()
        await conn.run_sync(lambda sync_conn: _run_migration(sync_conn, module.upgrade))

        tables = {
            row[0]
            for row in (
                await conn.execute(
                    sa.text(
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = current_schema()"
                    )
                )
            ).all()
        }
        assert S2_TABLES <= tables

        index_rows = (
            await conn.execute(
                sa.text(
                    "SELECT indexname, indexdef FROM pg_indexes "
                    "WHERE schemaname = current_schema()"
                )
            )
        ).all()
        indexes = {name: definition for name, definition in index_rows}
        assert "ix_strategy_replay_gate_version" in indexes
        assert "ix_strategy_signal_version_day" in indexes
        assert "ix_strategy_signal_account_created" in indexes
        assert "ix_strategy_code_state_last_entry" in indexes
        claimed = indexes["ix_strategy_signal_claimed"]
        assert "WHERE" in claimed and "claimed" in claimed

        constraints = {
            row[0]
            for row in (
                await conn.execute(
                    sa.text(
                        "SELECT conname FROM pg_constraint "
                        "WHERE connamespace = current_schema()::regnamespace"
                    )
                )
            ).all()
        }
        assert {
            "uq_strategy_signal_idempotency_key",
            "ck_strategy_signal_leg",
            "ck_strategy_signal_mode",
            "ck_strategy_signal_status",
            "uq_strategy_code_state",
            "uq_strategy_daily_state",
            "uq_strategy_skip_stat",
        } <= constraints

        # 与 ORM 反射比对列名与 nullable
        for table in (
            StrategyReplayGateRow.__table__,
            StrategyShadowObservationRow.__table__,
            StrategySignalRow.__table__,
            StrategyCodeStateRow.__table__,
            StrategyDailyStateRow.__table__,
            StrategySkipStatRow.__table__,
        ):
            reflected = await conn.run_sync(
                lambda sync_conn, table=table: sa.Table(
                    table.name, sa.MetaData(), autoload_with=sync_conn
                )
            )
            assert set(reflected.columns.keys()) == set(table.columns.keys()), table.name
            for column in table.columns:
                assert reflected.c[column.name].nullable == column.nullable, (
                    f"{table.name}.{column.name} nullable 不一致"
                )

        # downgrade → 6 表全部删除
        await conn.run_sync(lambda sync_conn: _run_migration(sync_conn, module.downgrade))
        await conn.commit()
        remaining = {
            row[0]
            for row in (
                await conn.execute(
                    sa.text(
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = current_schema()"
                    )
                )
            ).all()
        }
        assert not (S2_TABLES & remaining), f"down 后仍残留：{S2_TABLES & remaining}"
        # 再 upgrade 一次（up/down 可重复往返）
        await conn.run_sync(lambda sync_conn: _run_migration(sync_conn, module.upgrade))
        await conn.commit()
        again = {
            row[0]
            for row in (
                await conn.execute(
                    sa.text(
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = current_schema()"
                    )
                )
            ).all()
        }
        assert S2_TABLES <= again


@asynccontextmanager
async def _seeded_schema() -> AsyncIterator[tuple[AsyncSession, AsyncEngine, str, StrategyRuleVersionRow]]:
    """在隔离 schema 建策略域表 + S2 表，并插入一条 validated 版本。"""
    settings = get_settings()
    async with _temp_schema("s2_repo") as (admin_engine, schema):
        scoped = create_async_engine(
            settings.database_url,
            connect_args={"server_settings": {"search_path": f'"{schema}", pg_catalog'}},
        )
        try:
            async with scoped.begin() as conn:
                await conn.execute(
                    sa.text("CREATE TABLE trial_budget (id BIGSERIAL PRIMARY KEY)")
                )
                for table in (
                    StrategyRuleRow.__table__,
                    StrategyRuleVersionRow.__table__,
                    StrategyReplayGateRow.__table__,
                    StrategyShadowObservationRow.__table__,
                    StrategySignalRow.__table__,
                    StrategyCodeStateRow.__table__,
                    StrategyDailyStateRow.__table__,
                    StrategySkipStatRow.__table__,
                ):
                    await conn.run_sync(lambda sync_conn, table=table: table.create(sync_conn))
                await conn.execute(
                    sa.text(
                        "INSERT INTO strategy_rule "
                        "(id, rule_key, name, account_id, agent_id, user_id, created_by_type, "
                        " created_by_actor_id, current_version, status, created_at, updated_at) "
                        "VALUES (11, 'rule_test0001', 't', :acc, :acc, :acc, 'owner', 'user:x', 1, "
                        " 'validated', now(), now())"
                    ),
                    {"acc": ACCOUNT_ID},
                )
                await conn.execute(
                    sa.text(
                        "INSERT INTO strategy_rule_version "
                        "(id, rule_id, version, status, spec, spec_hash, created_at, updated_at) "
                        "VALUES (21, 11, 1, 'validated', '{}'::jsonb, :h, now(), now())"
                    ),
                    {"h": "b" * 64},
                )
            session_factory = async_sessionmaker(scoped, expire_on_commit=False)
            async with session_factory() as session:
                yield session, admin_engine, schema, StrategyRuleVersionRow(
                    id=21, rule_id=11, version=1, status="validated"
                )
        finally:
            await scoped.dispose()


def _gate_payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "rule_id": 11,
        "version_id": 21,
        "account_id": ACCOUNT_ID,
        "spec_hash": "b" * 64,
        "engine_version": "intraday-replay/1",
        "conclusion_allowed": True,
        "exit_count": 40,
        "trading_days": 20,
        "missing_data_ratio": Decimal("0.01"),
        "reason_code": None,
        "data_fingerprint": "deadbeef",
        "request": {"kind": "rule"},
        "summary": {"closed_trades": 40},
        "warnings": [],
        "as_of": NOW,
        "created_by_actor": "user:x",
        "now": NOW,
    }
    base.update(overrides)
    return base


@pytest.mark.asyncio(loop_scope="session")
async def test_repository_replay_gate_append_only_and_version_transition() -> None:
    async with _seeded_schema() as (session, _engine, _schema, _v):
        repo = SqlRuleRepository(session)
        gate1 = await repo.insert_replay_gate(**_gate_payload(conclusion_allowed=False, reason_code="gate.not_allowed"))
        assert gate1.reason_code == "gate.not_allowed"
        latest = await repo.fetch_latest_replay_gate(21)
        assert latest is not None and latest.id == gate1.id and latest.created_at == NOW
        # 失败不改状态，仅记录最新 gate
        v_failed = await repo.record_replay_gate_result(
            version_id=21, gate_id=gate1.id, passed=False, now=NOW
        )
        assert v_failed.status == "validated"
        assert v_failed.replay_gate_id == gate1.id
        # 通过 → validated 才转 replay_checked
        gate2 = await repo.insert_replay_gate(**_gate_payload())
        assert gate2.id > gate1.id
        v_passed = await repo.record_replay_gate_result(
            version_id=21, gate_id=gate2.id, passed=True, now=NOW
        )
        assert v_passed.status == "replay_checked"
        assert v_passed.replay_gate_id == gate2.id
        # replay_checked 重跑通过：保持 replay_checked，只更新 replay_gate_id（append-only）
        gate3 = await repo.insert_replay_gate(**_gate_payload())
        v_rerun = await repo.record_replay_gate_result(
            version_id=21, gate_id=gate3.id, passed=True, now=NOW
        )
        assert v_rerun.status == "replay_checked"
        assert v_rerun.replay_gate_id == gate3.id
        # 已有更新 gate，旧 gate 结果不得回写（gate.superseded）
        with pytest.raises(Conflict) as exc_info:
            await repo.record_replay_gate_result(
                version_id=21, gate_id=gate2.id, passed=True, now=NOW
            )
        assert exc_info.value.code == "strategy.state_conflict"
        assert exc_info.value.detail.get("reason") == "gate.superseded"

        # shadow 重跑失败：保持 shadow，最新 gate 记录（gate_valid 由最新 gate 决定）
        await session.execute(
            sa.text("UPDATE strategy_rule_version SET status = 'shadow' WHERE id = 21")
        )
        gate4 = await repo.insert_replay_gate(
            **_gate_payload(conclusion_allowed=False, reason_code="gate.not_allowed")
        )
        v_shadow = await repo.record_replay_gate_result(
            version_id=21, gate_id=gate4.id, passed=False, now=NOW
        )
        assert v_shadow.status == "shadow"
        assert v_shadow.replay_gate_id == gate4.id
        assert (await repo.fetch_latest_replay_gate(21)).id == gate4.id

        # paused 重跑通过：保持 paused
        await session.execute(
            sa.text("UPDATE strategy_rule_version SET status = 'paused' WHERE id = 21")
        )
        gate5 = await repo.insert_replay_gate(**_gate_payload())
        v_paused = await repo.record_replay_gate_result(
            version_id=21, gate_id=gate5.id, passed=True, now=NOW
        )
        assert v_paused.status == "paused"
        assert v_paused.replay_gate_id == gate5.id

        # active/draft/retired 拒绝重跑回写
        for rejected_status in ("active", "draft", "retired"):
            await session.execute(
                sa.text("UPDATE strategy_rule_version SET status = :s WHERE id = 21"),
                {"s": rejected_status},
            )
            gate_bad = await repo.insert_replay_gate(**_gate_payload())
            with pytest.raises(Conflict) as exc_info:
                await repo.record_replay_gate_result(
                    version_id=21, gate_id=gate_bad.id, passed=True, now=NOW
                )
            assert exc_info.value.detail.get("reason") == "version.status_changed"
            await session.execute(
                sa.text(
                    "SELECT status FROM strategy_rule_version WHERE id = 21"
                )
            )
            assert (
                await session.execute(
                    sa.text("SELECT status FROM strategy_rule_version WHERE id = 21")
                )
            ).scalar_one() == rejected_status
        await session.commit()


@pytest.mark.asyncio(loop_scope="session")
async def test_repository_signal_idempotency_and_shadow_observation() -> None:
    async with _seeded_schema() as (session, _engine, _schema, _v):
        repo = SqlRuleRepository(session)
        obs = await repo.start_shadow_observation(rule_id=11, version_id=21, now=NOW)
        assert obs.covered_seconds == 0 and obs.qualified_at is None
        await repo.update_shadow_observation(
            version_id=21,
            covered_seconds=6,
            evaluations=2,
            triggers=1,
            triggers_today=1,
            trade_date=NOW.date(),
            gaps_count=0,
            invariant_errors=0,
            qualified_at=None,
            last_eval_at=NOW,
            last_code_tick_at=NOW,
            now=NOW,
        )
        assert (await repo.fetch_shadow_observation(21)).covered_seconds == 6

        fire1 = await repo.record_shadow_trigger(
            version_id=21, code="600000", trade_date=NOW.date(), now=NOW
        )
        fire2 = await repo.record_shadow_trigger(
            version_id=21, code="600000", trade_date=NOW.date(), now=NOW
        )
        assert (fire1, fire2) == (1, 2)

        base_sig = {
            "version_id": 21,
            "rule_id": 11,
            "account_id": ACCOUNT_ID,
            "code": "600000",
            "trade_date": NOW.date(),
            "fire_seq": 1,
            "leg": "b",
            "idempotency_key": f"srule:21:600000:{NOW.date():%Y%m%d}:1:b",
            "ref_price": Decimal("10.20"),
            "features": {"ret_30s": "2.0"},
            "snapshot": {"shadow_mode": True},
            "as_of": NOW,
            "now": NOW,
        }
        first = await repo.insert_shadow_signal(**base_sig)
        assert first is not None
        assert first.mode == "shadow" and first.status == "shadow"
        second = await repo.insert_shadow_signal(**base_sig)
        assert second is None  # 唯一 idempotency_key，on conflict do nothing
        assert await repo.count_signals_for_day(
            version_id=21, trade_date=NOW.date(), mode="shadow"
        ) == 1

        items, total = await repo.list_signals(
            version_id=21, status=None, mode="shadow", code=None, trade_date=None, limit=50, offset=0
        )
        assert total == 1 and items[0].idempotency_key == base_sig["idempotency_key"]
        # DB 级唯一约束确实存在（直接插入重复行会冲突）
        nested = await session.begin_nested()
        with pytest.raises(IntegrityError):
            await session.execute(
                sa.text(
                    "INSERT INTO strategy_signal (version_id, rule_id, account_id, code, "
                    " trade_date, fire_seq, leg, mode, status, idempotency_key, as_of) "
                    "VALUES (21, 11, :acc, '600000', :d, 1, 'b', 'shadow', 'shadow', :k, now())"
                ),
                {"acc": ACCOUNT_ID, "d": NOW.date(), "k": base_sig["idempotency_key"]},
            )
        await nested.rollback()

        # CHECK 约束：非法 leg / status 被库拒绝
        for bad_leg, bad_status in (("z", "shadow"), ("b", "weird")):
            nested = await session.begin_nested()
            with pytest.raises(IntegrityError):
                await session.execute(
                    sa.text(
                        "INSERT INTO strategy_signal (version_id, rule_id, account_id, code, "
                        " trade_date, fire_seq, leg, mode, status, idempotency_key, as_of) "
                        "VALUES (21, 11, :acc, '600000', :d, 9, :leg, 'shadow', :st, :k, now())"
                    ),
                    {
                        "acc": ACCOUNT_ID,
                        "d": NOW.date(),
                        "leg": bad_leg,
                        "st": bad_status,
                        "k": f"k-{bad_leg}-{bad_status}",
                    },
                )
            await nested.rollback()

        await repo.add_skip_stat(
            version_id=21,
            trade_date=NOW.date(),
            reason="cooldown",
            count=1,
            first_at=NOW,
            last_at=NOW,
            sample={"code": "600000"},
            now=NOW,
        )
        # 样本取最近一次上下文：新样本覆盖旧样本
        await repo.add_skip_stat(
            version_id=21,
            trade_date=NOW.date(),
            reason="cooldown",
            count=1,
            first_at=NOW,
            last_at=NOW,
            sample={"code": "000001", "price": "10.5"},
            now=NOW,
        )
        skips = await repo.list_skip_stats(21, NOW.date())
        assert len(skips) == 1 and skips[0]["reason"] == "cooldown"
        assert skips[0]["count"] == 2
        assert skips[0]["sample"] == {"code": "000001", "price": "10.5"}
        # 无新样本时保留最近一次旧样本
        await repo.add_skip_stat(
            version_id=21,
            trade_date=NOW.date(),
            reason="cooldown",
            count=1,
            first_at=NOW,
            last_at=NOW,
            sample=None,
            now=NOW,
        )
        skips = await repo.list_skip_stats(21, NOW.date())
        assert skips[0]["count"] == 3
        assert skips[0]["sample"] == {"code": "000001", "price": "10.5"}
        await repo.upsert_daily_state(
            version_id=21,
            trade_date=NOW.date(),
            entries=0,
            orders=0,
            rejects_autostop=0,
            rejects_other=0,
            evaluations=2,
            evaluated_codes=1,
            gap_ticks=0,
            shadow_evals=2,
            shadow_triggers=1,
            duration_ms_total=0,
            duration_ms_max=0,
            last_run_at=NOW,
            now=NOW,
        )
        daily = await repo.fetch_daily_state(21, NOW.date())
        assert daily is not None and daily.evaluations == 2 and daily.shadow_triggers == 1

        # 部分索引 ix_strategy_signal_claimed 可用于 claimed 恢复扫描
        rows = (
            await session.execute(
                sa.text(
                    "SELECT indexdef FROM pg_indexes "
                    "WHERE schemaname = current_schema() AND indexname = 'ix_strategy_signal_claimed'"
                )
            )
        ).all()
        assert rows and "claimed" in rows[0][0]
        await session.commit()



@pytest.mark.asyncio(loop_scope="session")
async def test_repository_activate_demotes_other_active_and_mirror_monotonic() -> None:
    async with _seeded_schema() as (session, _engine, _schema, _v):
        repo = SqlRuleRepository(session)
        # v1 已 active（作为既有激活版本），v2 处于 standby → activate
        await session.execute(
            sa.text("UPDATE strategy_rule_version SET status = 'active' WHERE id = 21")
        )
        await session.execute(
            sa.text(
                "INSERT INTO strategy_rule_version "
                "(id, rule_id, version, status, spec, spec_hash, created_at, updated_at) "
                "VALUES (22, 11, 2, 'standby', '{}'::jsonb, :h, now(), now())"
            ),
            {"h": "c" * 64},
        )
        activated = await repo.activate_version(version_id=22, now=NOW)
        assert activated.status == "active"
        assert activated.activated_at == NOW
        old = await repo.fetch_version(11, 1)
        assert old is not None and old.status == "standby"
        rule = await repo.fetch_rule(11)
        assert rule is not None
        assert rule.status == "active" and rule.current_version == 2

        # 镜像按最大版本行重算：新版本 draft 成为 current_version，重复同步不倒退
        await repo.insert_version(
            rule_id=11, version=3, spec={}, spec_hash="d" * 64, now=NOW
        )
        rule = await repo.update_rule_mirror(11, now=NOW)
        assert rule.current_version == 3 and rule.status == "draft"

        # 激活另一个版本（v3 paused）：之前的 active v2 降级 standby，镜像 = v3 active
        await session.execute(
            sa.text(
                "UPDATE strategy_rule_version SET status = 'paused' "
                "WHERE rule_id = 11 AND version = 3"
            )
        )
        v3_row = await repo.fetch_version(11, 3)
        assert v3_row is not None
        v3 = await repo.activate_version(version_id=v3_row.id, now=NOW)
        assert v3.status == "active"
        v2 = await repo.fetch_version(11, 2)
        assert v2 is not None and v2.status == "standby"
        rule = await repo.fetch_rule(11)
        assert rule is not None
        assert rule.current_version == 3 and rule.status == "active"
        await session.commit()


@pytest.mark.asyncio(loop_scope="session")
async def test_repository_mirror_tracks_max_version_on_old_version_enter_shadow() -> None:
    """§5.1：v1 replay_checked + v2 draft 时 v1 EnterShadow，镜像仍是 v2 draft。"""
    async with _seeded_schema() as (session, _engine, _schema, _v):
        repo = SqlRuleRepository(session)
        # 门槛通过：v1 validated → replay_checked，镜像同步
        gate = await repo.insert_replay_gate(**_gate_payload())
        checked = await repo.record_replay_gate_result(
            version_id=21, gate_id=gate.id, passed=True, now=NOW
        )
        assert checked.status == "replay_checked"
        rule = await repo.fetch_rule(11)
        assert rule is not None
        assert rule.current_version == 1 and rule.status == "replay_checked"

        # v2 draft（最大版本）→ 镜像 current_version=2、status=draft
        await repo.insert_version(
            rule_id=11, version=2, spec={}, spec_hash="c" * 64, now=NOW
        )
        rule = await repo.fetch_rule(11)
        assert rule is not None
        assert rule.current_version == 2 and rule.status == "draft"

        # 对旧版 v1 EnterShadow：v1 转 shadow，但镜像保持 v2 draft
        shadowed = await repo.enter_shadow_version(version_id=21, now=NOW)
        assert shadowed.status == "shadow"
        rule = await repo.fetch_rule(11)
        assert rule is not None
        assert rule.current_version == 2 and rule.status == "draft"
        await session.commit()


@pytest.mark.asyncio(loop_scope="session")
async def test_repository_mirror_tracks_max_version_on_old_version_activate() -> None:
    """§5.1：v2 active、v1 paused 时 Activate v1，v2 降 standby 且镜像 = v2 standby。"""
    async with _seeded_schema() as (session, _engine, _schema, _v):
        repo = SqlRuleRepository(session)
        await session.execute(
            sa.text("UPDATE strategy_rule_version SET status = 'paused' WHERE id = 21")
        )
        await repo.insert_version(
            rule_id=11, version=2, spec={}, spec_hash="c" * 64, now=NOW
        )
        await session.execute(
            sa.text(
                "UPDATE strategy_rule_version SET status = 'active' "
                "WHERE rule_id = 11 AND version = 2"
            )
        )
        rule = await repo.update_rule_mirror(11, now=NOW)
        assert rule.current_version == 2 and rule.status == "active"

        activated = await repo.activate_version(version_id=21, now=NOW)
        assert activated.status == "active"
        v2 = await repo.fetch_version(11, 2)
        assert v2 is not None and v2.status == "standby"
        rule = await repo.fetch_rule(11)
        assert rule is not None
        assert rule.current_version == 2 and rule.status == "standby"
        await session.commit()


def test_gate_dataclass_payload_roundtrip():
    gate = StrategyReplayGate(
        id=1,
        rule_id=11,
        version_id=21,
        account_id=ACCOUNT_ID,
        spec_hash="b" * 64,
        engine_version="intraday-replay/1",
        conclusion_allowed=True,
        exit_count=40,
        trading_days=20,
        missing_data_ratio=Decimal("0.01"),
        reason_code=None,
        data_fingerprint="deadbeef",
        request={},
        summary={},
        warnings=[],
        as_of=NOW,
        created_by_actor="user:x",
        created_at=NOW,
    )
    payload = gate.to_payload()
    assert payload["conclusion_allowed"] is True
    assert payload["created_at"] == NOW.isoformat()
    assert date.fromisoformat(payload["as_of"][:10]) == NOW.date()
