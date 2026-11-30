"""身份域事件的**派发**链路：`emit` 而不是 `append`（item 288 片2）。

为什么要真库：审计（`docs/design/event-catalog-audit.md` §2.3）的结论是「改了配置 / 停启 /
解绑 / 删除都不会叫醒任何 agent」。`append` 与 `emit` 在假桩里长得一样（都是「往仓储里
塞一条事件」），差别全在真实的 `PublishEvent` 上：只有它才匹配 `wake_policy`、写
`wake_queue`、跑旁路钩子。所以这里不吃假表，直接连 `backend/.env` 的库，看**真实的两张表**。

三条用例各自钉住一件事实：

1. 改配置（`UpdateAgentProfile`）→ `agent.config_changed` 落库 **且** 该 agent 的
   `wake_queue` 多一条待认领唤醒（`origin=user:{owner}`，不是 `agent:{id}`——后者会被
   `matching.is_reflow` 当成回灌，60 秒内不给它派唤醒）；
2. 停启（`SetAgentStatus`）→ 事件落库且进队列（暂停期间 `/wakes/claim` 按 status 扣着，
   恢复后补送，所以暂停也要入队）；
3. 删除（`DeleteAgent`）→ `agent.deleted` 落库（P0、四要素齐全），但**不留唤醒行**：
   同一事务里 `purge_runtime` 就把 `wake_queue` 清了，listener 真正的下线信号是下一次
   轮询的 401（`app/agent/listener/daemon.py` 的 `_retire`）。这条用例把这层机制写死，
   免得下次有人以为「先发后清」能把删除通知送到 listener 手里。

DB 不可用时整个文件 skip（与 `tests/test_agent_delete_db.py` 同口径）。
"""
from __future__ import annotations

import json
import uuid
from typing import NamedTuple

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.identity.application.agents import (
    DeleteAgent,
    SetAgentStatus,
    UpdateAgentProfile,
)
from app.identity.infrastructure.account_rules import SqlAgentAccountRules
from app.identity.infrastructure.role_catalog import SqlRoleCatalog
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.agent_purge.sql_store import SqlAgentPurge
from app.shared.infra.db import session_scope
from tests.identity_fixtures import user_uuid

LOOP_SCOPE = "session"
OWNER_ID = user_uuid(999152)


class TempAgent(NamedTuple):
    """一次用例造的临时数据：teardown 只靠这两个 id。"""

    agent_id: int
    principal_id: int


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def real_db() -> None:
    """探活：连不上就 skip（本机没起中间件时不该红）。"""
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
        pytest.skip(f"身份域派发用例需要 backend/.env 的 DATABASE_URL：{exc}")


async def _seed(*, subscribe_on: list[str], priority: int = 2) -> TempAgent:
    """造一个 active agent + 一条订阅；`budget={}` 表示不设静默时段/日限额覆盖。"""
    tag = f"evt288-{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        principal_id = (
            (
                await session.execute(
                    text(
                        "INSERT INTO principal (kind, display_name) "
                        "VALUES ('agent', :tag) RETURNING id"
                    ),
                    {"tag": tag},
                )
            ).scalar_one()
        )
        agent_id = (
            (
                await session.execute(
                    text(
                        "INSERT INTO agent (principal_id, name, role, memory_namespace, "
                        "owner_user_id, status) "
                        "VALUES (:pid, :name, '稳健打板手', :ns, :owner, 'active') RETURNING id"
                    ),
                    {
                        "pid": principal_id,
                        "name": tag,
                        "ns": f"agent.{tag}",
                        "owner": OWNER_ID,
                    },
                )
            ).scalar_one()
        )
        await session.execute(
            text("INSERT INTO apikey (principal_id, key_hash, name) VALUES (:pid, :h, '288')"),
            {"pid": principal_id, "h": f"hash-{tag}"},
        )
        await session.execute(
            text(
                "INSERT INTO wake_policy (agent_id, \"on\", \"where\", priority, budget) "
                "VALUES (:aid, CAST(:on AS jsonb), '{}'::jsonb, :prio, '{}'::jsonb)"
            ),
            {"aid": agent_id, "on": json.dumps(subscribe_on), "prio": priority},
        )
    return TempAgent(agent_id=agent_id, principal_id=principal_id)


async def _cleanup(temp: TempAgent) -> None:
    """按外键顺序清干净；agent 可能已被硬删（DELETE 命中 0 行也没关系）。"""
    async with session_scope() as session:
        for statement in (
            "DELETE FROM wake_queue WHERE agent_id = :aid",
            "DELETE FROM wake_policy WHERE agent_id = :aid",
            # 事件的 dedupe_key 唯一：不清掉第二轮就撞键
            "DELETE FROM event WHERE dedupe_key = :deleted",
            "DELETE FROM event WHERE dedupe_key LIKE :cfg",
            "DELETE FROM event WHERE dedupe_key LIKE :status",
            "DELETE FROM apikey WHERE principal_id = :pid",
            "DELETE FROM agent WHERE id = :aid",
            "DELETE FROM principal WHERE id = :pid",
        ):
            await session.execute(
                text(statement),
                {
                    "aid": temp.agent_id,
                    "pid": temp.principal_id,
                    "deleted": f"agent.deleted:{temp.agent_id}",
                    "cfg": f"agentcfg:{temp.agent_id}:%",
                    "status": f"agent.status_changed:{temp.agent_id}:%",
                },
            )


async def _events(*, prefix: str) -> list[dict[str, object]]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT id, type, severity, origin, payload FROM event "
                    "WHERE dedupe_key LIKE :p ORDER BY id"
                ),
                {"p": prefix},
            )
        ).mappings().all()
    return [dict(row) for row in rows]


async def _wakes(agent_id: int) -> list[dict[str, object]]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT event_id, priority, status FROM wake_queue "
                    "WHERE agent_id = :aid ORDER BY id"
                ),
                {"aid": agent_id},
            )
        ).mappings().all()
    return [dict(row) for row in rows]


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_profile_update_dispatches_wake(real_db: None) -> None:
    """改一个配置项 → 事件落库 **且** 该 agent 有一条待认领唤醒。"""
    temp = await _seed(subscribe_on=["agent.config_changed"])
    try:
        async with session_scope() as session:
            repo = SqlIdentityRepository(session)
            agent = await repo.get_agent(temp.agent_id)
            assert agent is not None
            # 取一个「一定和现价不同」的目标值，避免默认值恰好等于它导致没有 diff
            current = agent.mandate.max_trades_per_day
            target = 3 if current != 3 else 4
            await UpdateAgentProfile(
                repo, SqlRoleCatalog(session), SqlAgentAccountRules(session)
            ).execute(
                agent_id=temp.agent_id,
                max_trades_per_day=target,
                viewer_user_id=OWNER_ID,
            )

        events = await _events(prefix=f"agentcfg:{temp.agent_id}:%")
        assert len(events) == 1, events
        event = events[0]
        assert event["type"] == "agent.config_changed"
        assert int(event["severity"]) == 2  # 目录 P2，producer 与目录一致
        # 关键的半个 bug：写 `agent:{id}` 会被 matching.is_reflow 挡在门外
        assert event["origin"] == f"user:{OWNER_ID}"

        wakes = await _wakes(temp.agent_id)
        assert len(wakes) == 1, wakes
        assert wakes[0]["event_id"] == event["id"]
        assert wakes[0]["status"] == "queued"
        assert int(wakes[0]["priority"]) == 0  # 2 - min(policy.priority=2, severity=2)
    finally:
        await _cleanup(temp)


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_status_change_dispatches_wake(real_db: None) -> None:
    """暂停 → 事件进队列（认领侧按 status 扣着）；恢复 → 合并，不再多一条。"""
    temp = await _seed(subscribe_on=["agent.status_changed"])
    try:
        async with session_scope() as session:
            await SetAgentStatus(SqlIdentityRepository(session)).execute(
                agent_id=temp.agent_id, status="paused"
            )
        events = await _events(prefix=f"agent.status_changed:{temp.agent_id}:%")
        assert len(events) == 1, events
        assert int(events[0]["severity"]) == 1  # 目录 P1
        assert events[0]["origin"] == f"user:{OWNER_ID}"
        wakes = await _wakes(temp.agent_id)
        assert len(wakes) == 1, wakes
        assert int(wakes[0]["priority"]) == 1  # 2 - min(2, 1)

        async with session_scope() as session:
            await SetAgentStatus(SqlIdentityRepository(session)).execute(
                agent_id=temp.agent_id, status="active"
            )
        events = await _events(prefix=f"agent.status_changed:{temp.agent_id}:%")
        assert len(events) == 2, events  # 两条事件都留痕
        # 同类待认领唤醒已存在 → 第二条合流，不重复占唤醒预算
        assert len(await _wakes(temp.agent_id)) == 1
    finally:
        await _cleanup(temp)


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_delete_emits_event_but_leaves_no_wake(real_db: None) -> None:
    """删除 → `agent.deleted` 落库（P0），唤醒行被同一事务的 purge 清掉。"""
    temp = await _seed(subscribe_on=["agent.*"])
    try:
        async with session_scope() as session:
            result = await DeleteAgent(
                SqlIdentityRepository(session), SqlAgentPurge(session)
            ).execute(agent_id=temp.agent_id)
        assert result.mode == "hard"  # 没历史 → 硬删

        events = await _events(prefix=f"agent.deleted:{temp.agent_id}")
        assert len(events) == 1, events
        event = events[0]
        assert event["type"] == "agent.deleted"
        assert int(event["severity"]) == 0  # 目录 P0
        assert event["origin"] == f"user:{OWNER_ID}"
        payload = event["payload"]
        assert isinstance(payload, dict)
        assert payload["mode"] == "hard"
        assert payload["target_agent_id"] == str(temp.agent_id)

        # 派发确实跑过（订阅 `agent.*` 且 origin 不再是 agent:{id}，匹配这一关能过），
        # 但 purge_runtime 在同一事务里把 wake_policy / wake_queue 一起清了。
        assert await _wakes(temp.agent_id) == []
        async with session_scope() as session:
            assert (
                await session.execute(
                    text("SELECT count(*) FROM wake_policy WHERE agent_id = :aid"),
                    {"aid": temp.agent_id},
                )
            ).scalar_one() == 0
            assert (
                await session.execute(
                    text("SELECT count(*) FROM agent WHERE id = :aid"),
                    {"aid": temp.agent_id},
                )
            ).scalar_one() == 0
    finally:
        await _cleanup(temp)
