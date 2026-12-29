"""S3 策略执行 DB 测试（item 641）：迁移往返 + 认领/回写/超时 + 状态机 + 守卫归因。

全部在随机临时 schema 中进行（结束 DROP SCHEMA CASCADE），不触碰共享测试库业务数据。
"""

from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import get_settings
from app.shared.kernel.errors import Conflict, InvalidArgument
from app.strategy.domain.rule_gate import signal_idempotency_key
from app.strategy.infrastructure.models import (
    StrategyAccountSwitchRow,
    StrategyCodeStateRow,
    StrategyDailyStateRow,
    StrategyFillRow,
    StrategyPositionRow,
    StrategyReplayGateRow,
    StrategyRuleRow,
    StrategyRuleVersionRow,
    StrategyShadowObservationRow,
    StrategySignalRow,
    StrategySkipStatRow,
)
from app.strategy.infrastructure.rule_repository import SqlRuleRepository
from app.strategy.infrastructure.strategy_execution_guard import SqlStrategyExecutionGuard
from app.trading.infrastructure.models import OmsOrder

VERSIONS = pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions"
REVISION = "20261316_strategy_execution"
PREVIOUS = "20261315_strategy_gate_shadow"
MIGRATION_FILE = VERSIONS / f"{REVISION}.py"

NOW = datetime(2026, 11, 20, 2, 0, tzinfo=UTC)
TRADE_DATE = date(2026, 11, 20)
ACCOUNT_ID = uuid4()
AGENT_ID = uuid4()
USER_ID = uuid4()


def _load_migration() -> Any:
    spec = importlib.util.spec_from_file_location(REVISION, MIGRATION_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@asynccontextmanager
async def _temp_schema(prefix: str = "s3_db") -> AsyncIterator[tuple[AsyncEngine, str]]:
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


async def _table_names(conn: Any) -> set[str]:
    rows = (
        await conn.execute(
            sa.text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = current_schema()"
            )
        )
    ).all()
    return {r[0] for r in rows}


@pytest.mark.asyncio(loop_scope="session")
async def test_migration_upgrade_downgrade_upgrade_roundtrip() -> None:
    module = _load_migration()
    assert module.revision == REVISION
    assert module.down_revision == PREVIOUS
    assert len(REVISION) <= 32
    async with _temp_schema("s3_mig") as (engine, schema), engine.connect() as conn:
        await conn.execute(sa.text(f'SET search_path TO "{schema}", pg_catalog'))
        # 前置最小表：策略版本主键 + oms_order 被加列/建索引
        await conn.execute(
            sa.text("CREATE TABLE strategy_rule_version (id BIGSERIAL PRIMARY KEY)")
        )
        await conn.execute(
            sa.text(
                "CREATE TABLE oms_order (id BIGSERIAL PRIMARY KEY, "
                " account_id UUID NOT NULL, status VARCHAR(20) NOT NULL)"
            )
        )
        await conn.commit()
        await conn.run_sync(lambda sync_conn: _run_migration(sync_conn, module.upgrade))

        tables = await _table_names(conn)
        assert {"strategy_fill", "strategy_position"} <= tables

        index_rows = (
            await conn.execute(
                sa.text(
                    "SELECT indexname, indexdef FROM pg_indexes "
                    "WHERE schemaname = current_schema()"
                )
            )
        ).all()
        indexes = {name: definition for name, definition in index_rows}
        assert "ix_strategy_fill_version_day" in indexes
        assert "ix_strategy_fill_account_traded" in indexes
        assert "DESC" in indexes["ix_strategy_fill_account_traded"].upper()
        assert "ix_strategy_position_account" in indexes
        assert "ix_oms_order_strategy_version_id" in indexes
        assert "ix_oms_order_strategy_account_status" in indexes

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
            "uq_strategy_fill_trade_id",
            "ck_strategy_fill_side",
            "uq_strategy_position",
        } <= constraints

        order_cols = {
            row[0]
            for row in (
                await conn.execute(
                    sa.text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = current_schema() AND table_name = 'oms_order'"
                    )
                )
            ).all()
        }
        assert {
            "strategy_rule_id",
            "strategy_version_id",
            "strategy_signal_id",
        } <= order_cols

        for table in (StrategyFillRow.__table__, StrategyPositionRow.__table__):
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
        oms_cols = {c.name for c in OmsOrder.__table__.columns}
        assert {
            "strategy_rule_id",
            "strategy_version_id",
            "strategy_signal_id",
        } <= oms_cols

        # downgrade → 新表/列/索引全撤
        await conn.run_sync(lambda sync_conn: _run_migration(sync_conn, module.downgrade))
        await conn.commit()
        remaining = await _table_names(conn)
        assert not ({"strategy_fill", "strategy_position"} & remaining)
        order_cols_after = {
            row[0]
            for row in (
                await conn.execute(
                    sa.text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = current_schema() AND table_name = 'oms_order'"
                    )
                )
            ).all()
        }
        assert not (
            {"strategy_rule_id", "strategy_version_id", "strategy_signal_id"}
            & order_cols_after
        )
        # 再 upgrade 一次（可重复往返）
        await conn.run_sync(lambda sync_conn: _run_migration(sync_conn, module.upgrade))
        await conn.commit()
        assert {"strategy_fill", "strategy_position"} <= await _table_names(conn)


# --------------------------------------------------------------------------- 隔离 schema 夹具


@asynccontextmanager
async def _seeded_schema() -> AsyncIterator[tuple[AsyncSession, AsyncEngine, str]]:
    settings = get_settings()
    async with _temp_schema("s3_repo") as (admin_engine, schema):
        scoped = create_async_engine(
            settings.database_url,
            connect_args={"server_settings": {"search_path": f'"{schema}", pg_catalog'}},
        )
        try:
            async with scoped.begin() as conn:
                await conn.execute(
                    sa.text("CREATE TABLE trial_budget (id BIGSERIAL PRIMARY KEY)")
                )
                await conn.execute(
                    sa.text("INSERT INTO trial_budget (id) VALUES (7)")
                )
                for table in (
                    StrategyRuleRow.__table__,
                    StrategyRuleVersionRow.__table__,
                    StrategyReplayGateRow.__table__,
                    StrategyShadowObservationRow.__table__,
                    StrategyAccountSwitchRow.__table__,
                    StrategySignalRow.__table__,
                    StrategyCodeStateRow.__table__,
                    StrategyDailyStateRow.__table__,
                    StrategySkipStatRow.__table__,
                    StrategyFillRow.__table__,
                    StrategyPositionRow.__table__,
                ):
                    await conn.run_sync(lambda sync_conn, table=table: table.create(sync_conn))
                await conn.execute(
                    sa.text(
                        "INSERT INTO strategy_rule "
                        "(id, rule_key, name, account_id, agent_id, user_id, created_by_type, "
                        " created_by_actor_id, current_version, status, created_at, updated_at) "
                        "VALUES (11, 'rule_s3_0001', 't', :acc, :agent, :user, 'owner', 'user:x', "
                        " 1, 'active', now(), now())"
                    ),
                    {"acc": ACCOUNT_ID, "agent": AGENT_ID, "user": USER_ID},
                )
                await conn.execute(
                    sa.text(
                        "INSERT INTO strategy_rule_version "
                        "(id, rule_id, version, status, spec, spec_hash, trial_budget_id, "
                        " playbook_key, playbook_version, created_at, updated_at) "
                        "VALUES (21, 11, 1, 'active', '{}'::jsonb, :h, 7, 'daban', 2, now(), now())"
                    ),
                    {"h": "c" * 64},
                )
            factory = async_sessionmaker(scoped, expire_on_commit=False)
            async with factory() as session:
                yield session, admin_engine, schema
        finally:
            await scoped.dispose()


def _claim_kwargs(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "version_id": 21,
        "rule_id": 11,
        "account_id": ACCOUNT_ID,
        "code": "600000",
        "trade_date": TRADE_DATE,
        "leg": "b",
        "now": NOW,
        "max_entries_per_day": 3,
        "max_entries_per_code_per_day": 1,
        "max_orders_per_day": 6,
        "entry_cooldown_seconds": 0,
        "exit_cooldown_seconds": 0,
        "ref_price": Decimal("10.00"),
        "intent_price": Decimal("10.00"),
        "intent_qty": 200,
        "sizing_pct": 20,
        "features": {"ret_30s": "2.0"},
        "snapshot": {"quote": {"price": "10.00"}, "decision": {"leg": "b"}},
        "as_of": NOW,
    }
    base.update(overrides)
    return base


@pytest.mark.asyncio(loop_scope="session")
async def test_claim_finalize_limits_and_stale() -> None:
    async with _seeded_schema() as (session, _engine, _schema):
        repo = SqlRuleRepository(session)

        # 认领 b → claimed 信号 + fire_seq/orders 计数
        signal, reason = await repo.claim_live_trigger(**_claim_kwargs())
        assert signal is not None and reason is None
        assert signal.status == "claimed" and signal.mode == "live"
        assert signal.fire_seq == 1
        expected_key = signal_idempotency_key(
            version_id=21, code="600000", trade_date=TRADE_DATE, fire_seq=1, leg="b"
        )
        assert signal.idempotency_key == expected_key
        daily = await repo.fetch_daily_state(21, TRADE_DATE)
        assert daily is not None and daily.orders == 1 and daily.entries == 0
        await session.commit()

        # 重复发同一笔：leg b 未回写前 code_state 无 last_entry_at，但 entries 未记，
        # 同 code 冷却为 0 时仍可认领第二次（幂等由 fire_seq 键保证）
        signal2, _ = await repo.claim_live_trigger(**_claim_kwargs())
        assert signal2 is not None and signal2.fire_seq == 2
        assert signal2.idempotency_key != signal.idempotency_key

        # 回写第一笔 placed → entries_today / entries / last_entry_at
        d1 = await repo.finalize_live_signal(
            signal_id=signal.id,
            status="placed",
            order_id=501,
            reject_code=None,
            counts_autostop=False,
            now=NOW,
        )
        assert d1 is not None and d1.entries == 1 and d1.orders == 2
        row = await repo.fetch_signal(signal.id)
        assert row is not None and row.status == "placed" and row.order_id == 501
        # 幂等：再 finalize 同一 signal 不重复计数
        d1b = await repo.finalize_live_signal(
            signal_id=signal.id,
            status="placed",
            order_id=501,
            reject_code=None,
            counts_autostop=False,
            now=NOW,
        )
        assert d1b is not None and d1b.entries == 1 and d1b.orders == 2
        await session.commit()

        # 同代码已入场 1 次（每代码上限 1）→ daily_limit
        blocked, reason = await repo.claim_live_trigger(**_claim_kwargs())
        assert blocked is None and reason == "daily_limit"

        # 回写第二笔 rejected（非停用类）→ rejects_other
        d2 = await repo.finalize_live_signal(
            signal_id=signal2.id,
            status="rejected",
            order_id=None,
            reject_code="t1_locked",
            counts_autostop=False,
            now=NOW,
        )
        assert d2 is not None and d2.rejects_other == 1 and d2.rejects_autostop == 0

        # 自动停用类 → rejects_autostop
        s3, _ = await repo.claim_live_trigger(**_claim_kwargs(code="600001"))
        assert s3 is not None
        d3 = await repo.finalize_live_signal(
            signal_id=s3.id,
            status="rejected",
            order_id=None,
            reject_code="strategy.trial_budget.paused",
            counts_autostop=True,
            now=NOW,
        )
        assert d3 is not None and d3.rejects_autostop == 1

        # 时间退出 x 腿一天一次
        sx, _ = await repo.claim_live_trigger(**_claim_kwargs(code="600001", leg="x"))
        assert sx is not None and sx.fire_seq >= 1
        sx2, reason_x = await repo.claim_live_trigger(
            **_claim_kwargs(code="600001", leg="x")
        )
        assert sx2 is None and reason_x == "exit_already_sent"

        # 订单总数上限
        s4, _ = await repo.claim_live_trigger(
            **_claim_kwargs(code="600002", max_orders_per_day=6)
        )
        assert s4 is not None  # orders 已达 4+? 取决于上面 x 腿，这里再认领一次应量上限
        await session.commit()

        # 超时 claimed 查询：把 s4.created_at 改早
        await session.execute(
            sa.text("UPDATE strategy_signal SET created_at = :t WHERE id = :sid"),
            {"t": NOW - timedelta(seconds=30), "sid": s4.id},
        )
        await session.commit()
        stale = await repo.list_stale_claimed(
            version_id=21, before=NOW - timedelta(seconds=15)
        )
        assert [s.id for s in stale] == [s4.id]

        # 健康统计
        assert await repo.count_claimed_stale(
            before=NOW - timedelta(seconds=15)
        ) >= 1
        await session.rollback()


@pytest.mark.asyncio(loop_scope="session")
async def test_state_transitions_pause_resume_retire_auto_stop() -> None:
    async with _seeded_schema() as (session, _engine, _schema):
        repo = SqlRuleRepository(session)

        paused = await repo.pause_versions(rule_id=11, version_ids=[21], now=NOW)
        assert [v.status for v in paused] == ["paused"]
        assert paused[0].paused_at is not None
        await session.commit()

        resumed = await repo.resume_version(version_id=21, now=NOW)
        assert resumed.status == "active"
        assert resumed.auto_stop_reason is None
        await session.commit()

        stopped = await repo.auto_stop_version(
            version_id=21,
            reason="trial_budget_inactive",
            detail={"reject_code": "strategy.trial_budget.paused"},
            now=NOW,
        )
        assert stopped is not None and stopped.status == "auto_stopped"
        assert stopped.auto_stop_reason == "trial_budget_inactive"
        assert stopped.auto_stopped_at is not None
        # 非 active 再自动停用是幂等 no-op
        again = await repo.auto_stop_version(
            version_id=21, reason="order_error", detail=None, now=NOW
        )
        assert again is None
        await session.commit()

        assert await repo.count_auto_stopped_since(NOW - timedelta(hours=24)) == 1

        # 孤儿持仓：auto_stopped 版本的策略持仓
        await session.execute(
            sa.text(
                "INSERT INTO strategy_position "
                "(version_id, rule_id, account_id, code, qty, avg_cost, updated_at) "
                "VALUES (21, 11, :acc, '600000', 100, 10.05, now())"
            ),
            {"acc": ACCOUNT_ID},
        )
        await session.commit()
        orphans = await repo.list_orphan_positions()
        assert len(orphans) == 1 and orphans[0]["qty"] == 100
        assert orphans[0]["version_status"] == "auto_stopped"

        # 过期门槛计数：绑定一条 40 天前的有效 gate 到 auto_stopped 版本
        gate_id = (
            await session.execute(
                sa.text(
                    "INSERT INTO strategy_replay_gate "
                    "(rule_id, version_id, account_id, spec_hash, engine_version, "
                    " conclusion_allowed, exit_count, trading_days, missing_data_ratio, "
                    " data_fingerprint, request, summary, warnings, as_of, created_by_actor, "
                    " created_at) "
                    "VALUES (11, 21, :acc, :h, 'intraday-replay/1', true, 40, 20, 0.01, "
                    " 'fp', '{}'::jsonb, '{}'::jsonb, '[]'::jsonb, :old, 'user:x', :old) "
                    "RETURNING id"
                ),
                {"acc": ACCOUNT_ID, "h": "c" * 64, "old": NOW - timedelta(days=40)},
            )
        ).scalar_one()
        await session.execute(
            sa.text("UPDATE strategy_rule_version SET replay_gate_id = :gid WHERE id = 21"),
            {"gid": gate_id},
        )
        await session.commit()
        assert await repo.count_expired_gates(now=NOW, valid_days=30) == 1
        assert await repo.count_expired_gates(now=NOW, valid_days=60) == 0
        assert await repo.count_expired_gates(
            now=NOW, valid_days=30, version_ids=[999]
        ) == 0

        # 回 active 后不再是孤儿
        await repo.resume_version(version_id=21, now=NOW)
        await session.commit()
        assert await repo.list_orphan_positions() == []

        # 退役终态
        _rule, retired = await repo.retire_versions(rule_id=11, version=None, now=NOW)
        assert [v.status for v in retired] == ["retired"]
        rule = await repo.fetch_rule(11)
        assert rule is not None and rule.status == "retired"
        await session.commit()


# --------------------------------------------------------------------------- 守卫


def _order(**overrides: Any) -> Any:
    base: dict[str, Any] = {
        "id": 501,
        "strategy_rule_id": 11,
        "strategy_version_id": 21,
        "strategy_signal_id": 90,
        "account_id": ACCOUNT_ID,
        "code": "600000",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _trade(trade_id: int, side: str, qty: int, price: str, amount: str, fee: str = "0") -> Any:
    return SimpleNamespace(
        id=trade_id,
        order_id=501,
        code="600000",
        side=side,
        qty=qty,
        price=Decimal(price),
        amount=Decimal(amount),
        fee=SimpleNamespace(total=Decimal(fee)),
        traded_at=NOW,
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_guard_authorize_and_settlement_gate() -> None:
    async with _seeded_schema() as (session, _engine, _schema):
        guard = SqlStrategyExecutionGuard(session, protection_enabled=False)

        ok_buy = await guard.authorize_order(
            account_id=ACCOUNT_ID,
            agent_id=AGENT_ID,
            side="buy",
            code="600000",
            strategy_rule_id=11,
            strategy_version_id=21,
            strategy_signal_id=90,
            now=NOW,
        )
        assert ok_buy == {
            "strategy_rule_id": 11,
            "strategy_version_id": 21,
            "strategy_signal_id": 90,
        }

        # 归属列不齐 → guard_unavailable（fail-closed）
        with pytest.raises(InvalidArgument) as exc:
            await guard.authorize_order(
                account_id=ACCOUNT_ID,
                agent_id=AGENT_ID,
                side="buy",
                code="600000",
                strategy_rule_id=11,
                strategy_version_id=21,
                strategy_signal_id=None,
                now=NOW,
            )
        assert exc.value.code == "strategy.guard_unavailable"

        # 非策略单（无 version_id）透传
        plain = await guard.authorize_order(
            account_id=ACCOUNT_ID,
            agent_id=None,
            side="buy",
            code="600000",
            strategy_rule_id=None,
            strategy_version_id=None,
            strategy_signal_id=None,
            now=NOW,
        )
        assert plain == {
            "strategy_rule_id": None,
            "strategy_version_id": None,
            "strategy_signal_id": None,
        }

        # 版本暂停：BUY 拒 strategy.version_inactive；SELL 放行
        await session.execute(
            sa.text("UPDATE strategy_rule_version SET status = 'paused' WHERE id = 21")
        )
        await session.commit()
        with pytest.raises(Conflict) as exc2:
            await guard.authorize_order(
                account_id=ACCOUNT_ID,
                agent_id=AGENT_ID,
                side="buy",
                code="600000",
                strategy_rule_id=11,
                strategy_version_id=21,
                strategy_signal_id=90,
                now=NOW,
            )
        assert exc2.value.code == "strategy.version_inactive"
        sell_ok = await guard.authorize_order(
            account_id=ACCOUNT_ID,
            agent_id=AGENT_ID,
            side="sell",
            code="600000",
            strategy_rule_id=11,
            strategy_version_id=21,
            strategy_signal_id=91,
            now=NOW,
        )
        assert sell_ok["strategy_version_id"] == 21

        # 成交前守卫（开关尚未启用）：active / paused（人工 drain-only）均放行
        order = _order()
        assert await guard.allow_buy_settlement(
            repo=None, order=order, account=None, position=None, now=NOW
        ) is True
        await session.execute(
            sa.text("UPDATE strategy_rule_version SET status = 'paused' WHERE id = 21")
        )
        await session.commit()
        guard2 = SqlStrategyExecutionGuard(session, protection_enabled=False)
        assert await guard2.allow_buy_settlement(
            repo=None, order=order, account=None, position=None, now=NOW
        ) is True

        # 账户开关启用 → BUY 拒 strategy.account_switch_enabled；即使版本 active 成交前也 fail-closed
        await session.execute(
            sa.text("UPDATE strategy_rule_version SET status = 'active' WHERE id = 21")
        )
        await session.execute(
            sa.text(
                "INSERT INTO strategy_account_switch "
                "(account_id, enabled, reason, by_type, by_actor_id, updated_at) "
                "VALUES (:acc, true, 'r', 'owner', 'user:x', now())"
            ),
            {"acc": ACCOUNT_ID},
        )
        await session.commit()
        with pytest.raises(Conflict) as exc3:
            await guard.authorize_order(
                account_id=ACCOUNT_ID,
                agent_id=AGENT_ID,
                side="buy",
                code="600000",
                strategy_rule_id=11,
                strategy_version_id=21,
                strategy_signal_id=90,
                now=NOW,
            )
        assert exc3.value.code == "strategy.account_switch_enabled"

        cancelled: list[Any] = []

        async def fake_cancel(**kwargs: Any) -> list[int]:
            cancelled.append(kwargs)
            return [501]

        guard2.cancel_open_buy_orders = fake_cancel  # type: ignore[method-assign]
        assert await guard2.allow_buy_settlement(
            repo=None, order=order, account=None, position=None, now=NOW
        ) is False
        assert cancelled and cancelled[0]["strategy_version_id"] == 21
        await session.commit()
        stats = await session.execute(
            sa.text(
                "SELECT reason, count FROM strategy_skip_stat "
                "WHERE version_id = 21 AND reason = 'fill_rejected'"
            )
        )
        row = stats.one()
        assert row[0] == "fill_rejected" and row[1] == 1

        # 非策略单永不拦截
        assert await guard2.allow_buy_settlement(
            repo=None,
            order=_order(strategy_version_id=None),
            account=None,
            position=None,
            now=NOW,
        ) is True


@pytest.mark.asyncio(loop_scope="session")
async def test_guard_allocate_trade_attribution_and_idempotency() -> None:
    async with _seeded_schema() as (session, _engine, _schema):
        guard = SqlStrategyExecutionGuard(session, protection_enabled=False)
        order = _order()

        # 买 100 @10.00，费 5.00 → 成本 (1000+5)/100 = 10.05
        pnl1 = await guard.allocate_trade(
            order=order,
            trade=_trade(9001, "buy", 100, "10.00", "1000.00", "5.00"),
            now=NOW,
        )
        assert pnl1 is None
        pos = (
            await session.execute(
                sa.text(
                    "SELECT qty, avg_cost FROM strategy_position "
                    "WHERE version_id = 21 AND code = '600000'"
                )
            )
        ).one()
        assert int(pos[0]) == 100 and Decimal(pos[1]) == Decimal("10.05")

        # 同一 trade_id 重放 → 幂等，不重复加仓
        pnl_dup = await guard.allocate_trade(
            order=order,
            trade=_trade(9001, "buy", 100, "10.00", "1000.00", "5.00"),
            now=NOW,
        )
        assert pnl_dup is None
        pos2 = (
            await session.execute(
                sa.text(
                    "SELECT qty FROM strategy_position "
                    "WHERE version_id = 21 AND code = '600000'"
                )
            )
        ).scalar_one()
        assert int(pos2) == 100

        # 再买 100 @12.00（费 0）→ 均价 (100*10.05 + 1200)/200 = 11.025 → 11.025
        await guard.allocate_trade(
            order=order,
            trade=_trade(9002, "buy", 100, "12.00", "1200.00", "0"),
            now=NOW,
        )
        pos3 = (
            await session.execute(
                sa.text(
                    "SELECT qty, avg_cost FROM strategy_position "
                    "WHERE version_id = 21 AND code = '600000'"
                )
            )
        ).one()
        assert int(pos3[0]) == 200 and Decimal(pos3[1]) == Decimal("11.0250")

        # 卖 50 @12.50（费 0.31）→ realized = 625 − 0.31 − 50×11.025 = 73.44；余 150
        pnl2 = await guard.allocate_trade(
            order=order,
            trade=_trade(9003, "sell", 50, "12.50", "625.00", "0.31"),
            now=NOW,
        )
        assert pnl2 == Decimal("73.44")
        pos4 = (
            await session.execute(
                sa.text(
                    "SELECT qty, avg_cost FROM strategy_position "
                    "WHERE version_id = 21 AND code = '600000'"
                )
            )
        ).one()
        assert int(pos4[0]) == 150 and Decimal(pos4[1]) == Decimal("11.0250")
        fills = (
            await session.execute(
                sa.text("SELECT trade_id, side, qty, realized_pnl FROM strategy_fill ORDER BY trade_id")
            )
        ).all()
        assert [(r[0], r[1], r[2]) for r in fills] == [
            (9001, "buy", 100),
            (9002, "buy", 100),
            (9003, "sell", 50),
        ]
        assert Decimal(fills[2][3]) == Decimal("73.44")

        # 清仓（卖 150）→ qty 0、均价 0
        pnl3 = await guard.allocate_trade(
            order=order,
            trade=_trade(9004, "sell", 150, "11.50", "1725.00", "0"),
            now=NOW,
        )
        assert pnl3 == Decimal("1725.00") - Decimal(150) * Decimal("11.0250")
        pos5 = (
            await session.execute(
                sa.text(
                    "SELECT qty, avg_cost FROM strategy_position "
                    "WHERE version_id = 21 AND code = '600000'"
                )
            )
        ).one()
        assert int(pos5[0]) == 0 and Decimal(pos5[1]) == Decimal(0)

        # 非策略单不写归属
        assert await guard.allocate_trade(
            order=_order(strategy_version_id=None),
            trade=_trade(9005, "buy", 100, "10.00", "1000.00"),
            now=NOW,
        ) is None
        count = (
            await session.execute(sa.text("SELECT count(*) FROM strategy_fill"))
        ).scalar_one()
        assert int(count) == 4


# --------------------------------------------------------------------------- 复核回归（PR #473）


@pytest.mark.asyncio(loop_scope="session")
async def test_guard_paused_with_account_switch_fails_closed() -> None:
    """复核 #1：paused drain-only + 账户开关启用 → 成交前守卫必须 fail-closed。"""
    async with _seeded_schema() as (session, _engine, _schema):
        await session.execute(
            sa.text("UPDATE strategy_rule_version SET status = 'paused' WHERE id = 21")
        )
        await session.execute(
            sa.text(
                "INSERT INTO strategy_account_switch "
                "(account_id, enabled, reason, by_type, by_actor_id, updated_at) "
                "VALUES (:acc, true, '止血', 'owner', 'user:x', now())"
            ),
            {"acc": ACCOUNT_ID},
        )
        await session.commit()
        guard = SqlStrategyExecutionGuard(session, protection_enabled=False)

        # 开关启用后 paused 版本的新 BUY 拒（account_switch 优先于版本状态）
        with pytest.raises(Conflict) as exc:
            await guard.authorize_order(
                account_id=ACCOUNT_ID,
                agent_id=AGENT_ID,
                side="buy",
                code="600000",
                strategy_rule_id=11,
                strategy_version_id=21,
                strategy_signal_id=90,
                now=NOW,
            )
        assert exc.value.code == "strategy.account_switch_enabled"

        cancelled: list[dict[str, Any]] = []

        async def fake_cancel(**kwargs: Any) -> list[int]:
            cancelled.append(kwargs)
            return [501]

        guard.cancel_open_buy_orders = fake_cancel  # type: ignore[method-assign]
        order = _order()
        assert (
            await guard.allow_buy_settlement(
                repo=None, order=order, account=None, position=None, now=NOW
            )
            is False
        )
        assert len(cancelled) == 1
        assert cancelled[0]["strategy_version_id"] == 21
        assert cancelled[0]["account_id"] == ACCOUNT_ID
        assert cancelled[0]["prefer_order"] is order
        await session.commit()
        row = (
            await session.execute(
                sa.text(
                    "SELECT count, reason FROM strategy_skip_stat "
                    "WHERE version_id = 21 AND reason = 'fill_rejected'"
                )
            )
        ).one()
        assert int(row[0]) == 1 and row[1] == "fill_rejected"

        # 开关关闭后 paused（人工 drain-only）恢复放行
        await session.execute(
            sa.text("DELETE FROM strategy_account_switch WHERE account_id = :acc"),
            {"acc": ACCOUNT_ID},
        )
        await session.commit()
        guard2 = SqlStrategyExecutionGuard(session, protection_enabled=False)
        assert (
            await guard2.allow_buy_settlement(
                repo=None, order=order, account=None, position=None, now=NOW
            )
            is True
        )

        # active + 开关启用：新 BUY 拒 + 成交前 fail-closed
        await session.execute(
            sa.text("UPDATE strategy_rule_version SET status = 'active' WHERE id = 21")
        )
        await session.execute(
            sa.text(
                "INSERT INTO strategy_account_switch "
                "(account_id, enabled, reason, by_type, by_actor_id, updated_at) "
                "VALUES (:acc, true, NULL, 'owner', 'user:x', now())"
            ),
            {"acc": ACCOUNT_ID},
        )
        await session.commit()
        guard3 = SqlStrategyExecutionGuard(session, protection_enabled=False)
        with pytest.raises(Conflict) as exc2:
            await guard3.authorize_order(
                account_id=ACCOUNT_ID,
                agent_id=AGENT_ID,
                side="buy",
                code="600000",
                strategy_rule_id=11,
                strategy_version_id=21,
                strategy_signal_id=90,
                now=NOW,
            )
        assert exc2.value.code == "strategy.account_switch_enabled"
        cancelled.clear()
        guard3.cancel_open_buy_orders = fake_cancel  # type: ignore[method-assign]
        assert (
            await guard3.allow_buy_settlement(
                repo=None, order=order, account=None, position=None, now=NOW
            )
            is False
        )
        assert cancelled and cancelled[0]["strategy_version_id"] == 21


@pytest.mark.asyncio(loop_scope="session")
async def test_single_version_retire_keeps_rule_active_and_next_version() -> None:
    """复核 #2：单版本退役最大版本不搁死旧 active 版本；全部退役才 rule retired。"""
    async with _seeded_schema() as (session, _engine, _schema):
        repo = SqlRuleRepository(session)
        await session.execute(
            sa.text(
                "INSERT INTO strategy_rule_version "
                "(id, rule_id, version, status, spec, spec_hash, trial_budget_id, "
                "playbook_key, playbook_version, created_at, updated_at) "
                "VALUES (22, 11, 2, 'paused', '{}'::jsonb, :h, 7, 'daban', 2, now(), now())"
            ),
            {"h": "d" * 64},
        )
        await session.commit()
        rule = await repo.update_rule_mirror(11, now=NOW)
        await session.commit()
        assert rule.current_version == 2 and rule.status == "paused"

        rule2, retired = await repo.retire_versions(rule_id=11, version=2, now=NOW)
        await session.commit()
        assert [item.version for item in retired] == [2]
        assert retired[0].status == "retired"
        assert rule2.current_version == 1
        assert rule2.status == "active"
        assert rule2.retired_at is None

        active = await repo.list_active_versions()
        assert [(r.id, v.id) for r, v in active] == [(11, 21)]

        # 旧 active 版本仍可被守卫放行成交
        guard = SqlStrategyExecutionGuard(session, protection_enabled=False)
        attribution = await guard.authorize_order(
            account_id=ACCOUNT_ID,
            agent_id=AGENT_ID,
            side="buy",
            code="600000",
            strategy_rule_id=11,
            strategy_version_id=21,
            strategy_signal_id=90,
            now=NOW,
        )
        assert attribution["strategy_version_id"] == 21

        # 新版本编号按最大版本（含 retired）+1 → v3
        v3 = await repo.insert_version(
            rule_id=11, version=3, spec={}, spec_hash="e" * 64, now=NOW
        )
        await session.commit()
        assert v3.version == 3 and v3.status == "draft"
        rule3 = await repo.fetch_rule(11)
        assert rule3 is not None
        assert rule3.current_version == 3 and rule3.status == "draft"
        # v3 draft 不影响 v1 仍被 runner 评估
        active2 = await repo.list_active_versions()
        assert [(r.id, v.id) for r, v in active2] == [(11, 21)]

        # 整规则退役（version=None）→ 其余非 retired 全部 retired，rule 终态
        rule4, retired_all = await repo.retire_versions(
            rule_id=11, version=None, now=NOW
        )
        await session.commit()
        assert rule4.status == "retired" and rule4.retired_at is not None
        assert sorted(v.version for v in retired_all) == [1, 3]
        assert all(v.status == "retired" for v in retired_all)
        assert await repo.list_active_versions() == []
        guard2 = SqlStrategyExecutionGuard(session, protection_enabled=False)
        with pytest.raises(Conflict) as exc:
            await guard2.authorize_order(
                account_id=ACCOUNT_ID,
                agent_id=AGENT_ID,
                side="buy",
                code="600000",
                strategy_rule_id=11,
                strategy_version_id=21,
                strategy_signal_id=90,
                now=NOW,
            )
        assert exc.value.code == "strategy.version_inactive"


@pytest.mark.asyncio(loop_scope="session")
async def test_guard_settlement_locks_race_auto_stop_and_switch() -> None:
    """复核 B：成交前守卫行锁与 auto_stop / 账户开关竞态，切换后 fail-closed。"""
    async with _seeded_schema() as (session, _engine, _schema):
        factory = async_sessionmaker(session.bind, expire_on_commit=False)

        # 1) auto_stop 未提交（持 rule+version 行锁）→ 守卫 FOR SHARE 等待；提交后拒成交
        async with factory() as s1, factory() as s2:
            repo1 = SqlRuleRepository(s1)
            stopped = await repo1.auto_stop_version(
                version_id=21, reason="order_error", detail={"x": 1}, now=NOW
            )
            assert stopped is not None
            guard2 = SqlStrategyExecutionGuard(s2, protection_enabled=False)
            cancelled: list[dict[str, Any]] = []

            async def fake_cancel(**kwargs: Any) -> list[int]:
                cancelled.append(kwargs)
                return []

            guard2.cancel_open_buy_orders = fake_cancel  # type: ignore[method-assign]
            order = _order()
            task = asyncio.create_task(
                guard2.allow_buy_settlement(
                    repo=None, order=order, account=None, position=None, now=NOW
                )
            )
            await asyncio.sleep(0.25)
            assert not task.done()
            await s1.commit()
            assert await task is False
            assert cancelled and cancelled[0]["strategy_version_id"] == 21
            await s2.commit()

        # 2) 账户开关 UPDATE 未提交 → 守卫等待；提交后 account_switch fail-closed
        async with factory() as s0:
            await s0.execute(
                sa.text("UPDATE strategy_rule_version SET status = 'paused' WHERE id = 21")
            )
            await s0.execute(
                sa.text(
                    "INSERT INTO strategy_account_switch "
                    "(account_id, enabled, reason, by_type, by_actor_id, updated_at) "
                    "VALUES (:acc, false, NULL, 'owner', 'user:x', now())"
                ),
                {"acc": ACCOUNT_ID},
            )
            await s0.commit()
        async with factory() as s1, factory() as s2:
            await s1.execute(
                sa.text(
                    "UPDATE strategy_account_switch SET enabled = true "
                    "WHERE account_id = :acc"
                ),
                {"acc": ACCOUNT_ID},
            )
            guard3 = SqlStrategyExecutionGuard(s2, protection_enabled=False)
            cancelled2: list[dict[str, Any]] = []

            async def fake_cancel2(**kwargs: Any) -> list[int]:
                cancelled2.append(kwargs)
                return []

            guard3.cancel_open_buy_orders = fake_cancel2  # type: ignore[method-assign]
            order = _order()
            task2 = asyncio.create_task(
                guard3.allow_buy_settlement(
                    repo=None, order=order, account=None, position=None, now=NOW
                )
            )
            await asyncio.sleep(0.25)
            assert not task2.done()
            await s1.commit()
            assert await task2 is False
            assert cancelled2 and cancelled2[0]["strategy_version_id"] == 21
            await s2.commit()
        async with factory() as s3:
            stats = (
                await s3.execute(
                    sa.text(
                        "SELECT count FROM strategy_skip_stat "
                        "WHERE version_id = 21 AND reason = 'fill_rejected'"
                    )
                )
            ).one()
            assert int(stats[0]) >= 2


@pytest.mark.asyncio(loop_scope="session")
async def test_concurrent_resume_same_rule_keeps_single_active() -> None:
    """复核 #5：两连接并发 resume 同规则两版本 → 恰一个 active，另一个 standby。"""
    async with _seeded_schema() as (session, _engine, _schema):
        await session.execute(
            sa.text("UPDATE strategy_rule_version SET status = 'paused' WHERE id = 21")
        )
        await session.execute(
            sa.text(
                "INSERT INTO strategy_rule_version "
                "(id, rule_id, version, status, spec, spec_hash, trial_budget_id, "
                "playbook_key, playbook_version, created_at, updated_at) "
                "VALUES (22, 11, 2, 'paused', '{}'::jsonb, :h, 7, 'daban', 2, now(), now())"
            ),
            {"h": "d" * 64},
        )
        await session.commit()
        factory = async_sessionmaker(session.bind, expire_on_commit=False)

        async def _resume(version_id: int) -> str:
            async with factory() as s:
                repo = SqlRuleRepository(s)
                row = await repo.resume_version(version_id=version_id, now=NOW)
                await s.commit()
                return row.status

        statuses = await asyncio.gather(_resume(21), _resume(22))
        assert sorted(statuses) == ["active", "standby"]
        async with factory() as s:
            rows = (
                await s.execute(
                    sa.text(
                        "SELECT version, status FROM strategy_rule_version "
                        "WHERE rule_id = 11 ORDER BY version"
                    )
                )
            ).all()
            mirror = (
                await s.execute(
                    sa.text(
                        "SELECT status, current_version FROM strategy_rule WHERE id = 11"
                    )
                )
            ).one()
        assert [(int(r[0]), r[1]) for r in rows] == [(1, statuses[0]), (2, statuses[1])]
        assert sum(1 for r in rows if r[1] == "active") == 1
        # 镜像恒等：current_version 指向数值最大未 retired 版本（v2），status 随其状态
        assert mirror[0] == statuses[1] and int(mirror[1]) == 2


@pytest.mark.asyncio(loop_scope="session")
async def test_active_limit_advisory_lock_cross_rule() -> None:
    """复核 #5：全局 active 上限用事务级 advisory lock 跨规则串行化。"""
    async with _seeded_schema() as (session, _engine, _schema):
        factory = async_sessionmaker(session.bind, expire_on_commit=False)
        async with factory() as s1, factory() as s2:
            repo1 = SqlRuleRepository(s1)
            await repo1._lock_rule_row(11)
            await repo1.acquire_active_limit_lock()
            locked = (
                await s2.execute(
                    sa.text(
                        "SELECT pg_try_advisory_xact_lock(hashtext('strategy-rule-active-limit'))"
                    )
                )
            ).scalar_one()
            assert locked is False
            await s1.commit()
            free = (
                await s2.execute(
                    sa.text(
                        "SELECT pg_try_advisory_xact_lock(hashtext('strategy-rule-active-limit'))"
                    )
                )
            ).scalar_one()
            assert free is True
            await s2.rollback()


@pytest.mark.asyncio(loop_scope="session")
async def test_release_live_claim_restores_counters_for_retry() -> None:
    """复核 C：account.busy 可重试 → 释放认领回滚 fire_seq/orders 并删信号。"""
    async with _seeded_schema() as (session, _engine, _schema):
        repo = SqlRuleRepository(session)
        signal, reason = await repo.claim_live_trigger(**_claim_kwargs(leg="b"))
        assert reason is None and signal is not None
        await session.commit()
        assert signal.idempotency_key.startswith("srule:21:600000:")
        req_row = (
            await session.execute(
                sa.text("SELECT fire_seq FROM strategy_code_state WHERE version_id = 21")
            )
        ).one()
        assert int(req_row[0]) == 1
        daily = await repo.fetch_daily_state(21, TRADE_DATE)
        assert daily is not None and int(daily.orders) == 1

        released = await repo.release_live_claim(
            version_id=21, signal_id=signal.id, now=NOW
        )
        assert released is True
        await session.commit()
        assert await repo.fetch_signal(signal.id) is None
        req_after = (
            await session.execute(
                sa.text("SELECT fire_seq FROM strategy_code_state WHERE version_id = 21")
            )
        ).one()
        assert int(req_after[0]) == 0
        daily_after = await repo.fetch_daily_state(21, TRADE_DATE)
        assert daily_after is not None and int(daily_after.orders) == 0

        # 释放后可重新认领（下一拍重发）
        signal2, reason2 = await repo.claim_live_trigger(**_claim_kwargs(leg="b"))
        assert reason2 is None and signal2 is not None
        await session.commit()
        assert signal2.id != signal.id
        # fire_seq 已回退 → 同一幂等键口径重发（前一拍未落单）
        assert signal2.idempotency_key == signal.idempotency_key
