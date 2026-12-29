"""上游故障 vs agent 违约：没跑的一轮不许烧唤醒的重试额度（item 318）。

2026-11-30 出口 IP 不在上游白名单 → 认证失败 → listener 回调报「缺少逐事件回执」，
4 个新闻批各烧 4 次尝试进 `dead`，79 条新闻事件无回执。这里用一次性库验证两条语义：
没跑（auth/命令不存在）→ wake 回队列、attempts 回退；跑了没交回执 → 正常消耗额度。
"""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.identity.api.deps import require_agent, require_user
from app.identity.domain.models import AgentStatus
from app.main import app
from app.shared.events.api import routes, subscription_routes
from app.shared.events.application import wake as wake_application
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.models import NewEvent
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import get_engine
from app.shared.kernel.time import CN_TZ
from tests.identity_fixtures import user_uuid


@asynccontextmanager
async def _receipt_wake(api_client, monkeypatch):
    """建一个带逐事件回执的新闻批，认领一次，yield 出操作句柄。"""
    tag = f"untried-test-{uuid4().hex}"
    owner = SimpleNamespace(user=SimpleNamespace(id=user_uuid(500)), username=tag)
    async with get_engine().connect() as conn:
        transaction = await conn.begin()
        session = AsyncSession(
            bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False
        )

        @asynccontextmanager
        async def scope():
            yield session

        monkeypatch.setattr(subscription_routes, "session_scope", scope)
        monkeypatch.setattr(routes, "session_scope", scope)
        monkeypatch.setitem(app.dependency_overrides, require_user, lambda: owner)
        try:
            principal = await session.scalar(text(
                "INSERT INTO principal (kind, display_name) VALUES ('agent', :tag) RETURNING id"
            ), {"tag": tag})
            agent = await session.scalar(text(
                "INSERT INTO agent (principal_id, name, role, memory_namespace, owner_user_id, status) "
                "VALUES (:pid, :tag, '', :tag, :owner, 'active') RETURNING id"
            ), {"pid": principal, "tag": tag, "owner": owner.user.id})
            url = f"/api/v1/my/agents/{agent}/subscription/types/market.news_flash"
            identity = SimpleNamespace(
                agent=SimpleNamespace(id=agent, status=AgentStatus.ACTIVE)
            )
            monkeypatch.setitem(app.dependency_overrides, require_agent, lambda: identity)
            saved = await api_client.put(url, json={"subscribed": True, "cooldown_seconds": None})
            assert saved.status_code == 200, saved.text
            await session.execute(text(
                "INSERT INTO bridge_channel(agent_id,kind,capabilities) "
                """VALUES (:agent, 'listener', '["event_receipts"]'::jsonb)"""
            ), {"agent": agent})

            day = datetime(2026, 11, 27, 10, 0, tzinfo=CN_TZ)
            clock = [day]
            monkeypatch.setattr(wake_application, "now_utc", lambda: clock[0])
            publisher = PublishEvent(
                SqlEventStore(session), wake_cooldowns={"market.news_flash": 900}
            )
            published = await publisher.execute(NewEvent(
                type="market.news_flash", subject_type="news", subject_id=f"{tag}-1",
                dedupe_key=f"{tag}-1", as_of=day,
                payload={"target_agent_id": str(agent), "title": "headline"},
            ), now=day)
            assert published.woken_agents == [agent]
            clock[0] = day + timedelta(minutes=15)

            async def claim(*, advance_seconds: int = 0):
                clock[0] += timedelta(seconds=advance_seconds)
                response = await api_client.post(
                    "/api/v1/wakes/claim",
                    headers={"x-arena-event-receipts": "1"},
                    params={"agent_id": agent, "limit": 1},
                )
                assert response.status_code == 200, response.text
                return response.json()["data"]["items"]

            async def done(batch, **kwargs):
                return await api_client.post("/api/v1/agent/wake/done", json={
                    "session_id": batch["session_id"], "run_id": batch["run_id"], **kwargs,
                })

            async def done_unexecuted(batch, summary: str):
                return await api_client.post("/api/v1/agent/wake/done", json={
                    "session_id": batch["session_id"], "attempt_executed": False,
                    "outcome": "blocked", "summary": summary,
                })

            async def wake_row():
                return (await session.execute(text(
                    "SELECT status, attempts, run_after FROM wake_queue "
                    "WHERE agent_id=:agent ORDER BY id DESC LIMIT 1"
                ), {"agent": agent})).one()

            async def run_row(run_id: int):
                return (await session.execute(text(
                    "SELECT state, outcome, failure_reason, token_billed, token_measured, "
                    "usage_source FROM run_record WHERE id=:id"
                ), {"id": run_id})).one()

            async def expire_attempt(run_id: int, *, after_seconds: int = 121):
                """模拟租约到期被收尸：老 run 落 failed、唤醒回队列、时间推进到退避之后。"""
                clock[0] += timedelta(seconds=after_seconds)
                await session.execute(text(
                    "UPDATE run_record SET state='failed', outcome='timeout', "
                    "failure_reason='心跳超时' WHERE id=:id"
                ), {"id": run_id})
                await session.execute(text(
                    "UPDATE wake_queue SET status='queued', run_after=:now WHERE agent_id=:agent"
                ), {"now": clock[0], "agent": agent})
                await session.flush()

            batch, = await claim()
            assert len(batch["event_payload"]["events"]) == 1
            assert (await wake_row()).attempts == 1

            yield SimpleNamespace(
                agent=agent, batch=batch, claim=claim, done=done,
                done_unexecuted=done_unexecuted, wake_row=wake_row,
                run_row=run_row, expire_attempt=expire_attempt, clock=clock,
            )
        finally:
            await session.close()
            await transaction.rollback()


@pytest.mark.asyncio(loop_scope="session")
async def test_unexecuted_upstream_failure_requeues_without_burning_attempt(
    api_client, monkeypatch
):
    async with _receipt_wake(api_client, monkeypatch) as env:
        response = await env.done_unexecuted(
            env.batch,
            "上游拒绝：adapter 未登录或认证失败：Authentication required；本轮未执行",
        )
        assert response.status_code == 200, response.text
        fact = response.json()["data"]
        assert fact["run_closed"] is True
        assert fact["untried"] is True and fact["requeued"] is True
        assert fact["outcome"] == "blocked"

        wake = await env.wake_row()
        assert wake.status == "queued"
        assert wake.attempts == 0, "上游故障不消耗尝试额度"
        assert wake.run_after >= env.clock[0] + timedelta(seconds=120), "按租约节奏回队列"

        run = await env.run_row(env.batch["run_id"])
        assert run.state == "failed" and run.outcome == "blocked"
        assert "Authentication required" in run.failure_reason
        assert run.token_billed == 0 and run.token_measured is True, "未执行按 0 入账，不估 5 万"
        assert run.usage_source == "unexecuted"

        # 过了租约可以再认领：新 run，额度仍只算这一次真跑
        retry, = await env.claim(advance_seconds=121)
        assert retry["wake_id"] == env.batch["wake_id"]
        assert retry["run_id"] != env.batch["run_id"]
        assert (await env.wake_row()).attempts == 1


@pytest.mark.asyncio(loop_scope="session")
async def test_unexecuted_without_run_id_only(api_client, monkeypatch):
    """未执行收尾带上 run_id 直接拒：带了就等于是「跑过并交回执」。"""
    async with _receipt_wake(api_client, monkeypatch) as env:
        response = await env.done(
            env.batch, attempt_executed=False, summary="上游拒绝：认证失败；本轮未执行"
        )
        assert response.status_code == 422


@pytest.mark.asyncio(loop_scope="session")
async def test_missing_receipts_still_consumes_attempt_and_keeps_reason(
    api_client, monkeypatch
):
    """回归：真跑了却没交回执仍按违约处理，原因带原话而不是模板文案。"""
    async with _receipt_wake(api_client, monkeypatch) as env:
        summary = "CLI 退出码 3：模型服务不可用"
        response = await env.done(env.batch, finish_attempt=True, summary=summary)
        assert response.status_code == 200, response.text
        fact = response.json()["data"]
        assert fact["run_closed"] is False and fact["attempt_finished"] is True
        assert fact["pending_event_ids"] == [env.batch["event_payload"]["events"][0]["event_id"]]

        wake = await env.wake_row()
        assert wake.status == "queued" and wake.attempts == 1, "违约照常耗额度"

        run = await env.run_row(env.batch["run_id"])
        assert run.state == "failed"
        assert run.failure_reason == summary, "带出 listener 的原始原因"

        retry, = await env.claim(advance_seconds=10)
        assert retry["run_id"] != env.batch["run_id"]
        assert (await env.wake_row()).attempts == 2


@pytest.mark.asyncio(loop_scope="session")
async def test_failure_reason_truncates_summary_to_200(api_client, monkeypatch):
    async with _receipt_wake(api_client, monkeypatch) as env:
        summary = "上游 403：" + "x" * 400
        response = await env.done(env.batch, finish_attempt=True, summary=summary)
        assert response.status_code == 200, response.text

        run = await env.run_row(env.batch["run_id"])
        assert run.failure_reason == summary[:200]
        assert len(run.failure_reason) == 200


@pytest.mark.asyncio(loop_scope="session")
async def test_empty_summary_falls_back_to_missing_receipts(api_client, monkeypatch):
    async with _receipt_wake(api_client, monkeypatch) as env:
        response = await env.done(env.batch, finish_attempt=True, summary="")
        assert response.status_code == 200, response.text

        run = await env.run_row(env.batch["run_id"])
        assert run.failure_reason == "缺少逐事件回执"


@pytest.mark.asyncio(loop_scope="session")
async def test_expired_batch_receipt_is_idempotent_and_spares_new_round(
    api_client, monkeypatch
):
    """item 398 现场：旧 listener 回调过期 run 的批次回执，原来报 422「运行编号已失效」。

    现在按 run_id 幂等拒绝：不关当前 run、不把唤醒落 done、不写逐项回执；
    当前这一轮自己交回执时照常落终态。
    """
    async with _receipt_wake(api_client, monkeypatch) as env:
        old_run = env.batch["run_id"]
        await env.expire_attempt(old_run)
        retry, = await env.claim()
        assert retry["session_id"] == env.batch["session_id"]
        assert retry["run_id"] != old_run

        response = await env.done(
            env.batch, outcome="partial", summary="旧一轮的迟到回执", finish_attempt=True
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"] == {
            "run_closed": False,
            "idempotent": True,
            "run_expired": True,
            "reason": "expired",
        }

        current = await env.run_row(retry["run_id"])
        assert current.state == "running", "过期回执不许关当前 run"
        assert (await env.wake_row()).status == "running", "过期回执不许把唤醒落终态"

        events = retry["event_payload"]["events"]
        settled = await env.done(
            retry,
            outcome="acted",
            event_results=[
                {"event_id": e["event_id"], "outcome": "acted", "summary": "看过了"}
                for e in events
            ],
        )
        assert settled.status_code == 200, settled.text
        settled_fact = settled.json()["data"]
        assert settled_fact["run_closed"] is True
        assert settled_fact["idempotent"] is False
        assert (await env.run_row(retry["run_id"])).state == "ok"
        assert (await env.wake_row()).status == "done"
        assert (await env.run_row(old_run)).state == "failed", "历史 run 原样保留"
