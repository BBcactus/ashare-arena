"""Owner changes the cadence and reads real SQL delivery receipts, inside a rolled-back transaction."""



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
from app.shared.kernel.time import CN_TZ, now_cn
from tests.identity_fixtures import user_uuid


@pytest.mark.asyncio(loop_scope="session")
async def test_owner_delivery_history_and_cadence(api_client, monkeypatch):
    tag = f"subscription-test-{uuid4().hex}"
    owner = SimpleNamespace(user=SimpleNamespace(id=user_uuid(500)), username=tag)
    async with get_engine().connect() as conn:
        transaction = await conn.begin()
        session = AsyncSession(bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False)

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
            identity = SimpleNamespace(agent=SimpleNamespace(id=agent, status=AgentStatus.ACTIVE))
            monkeypatch.setitem(app.dependency_overrides, require_agent, lambda: identity)
            config = {"subscribed": True, "cooldown_seconds": 900}
            saved = await api_client.put(url, json=config)
            assert saved.status_code == 200, saved.text
            assert saved.json()["data"]["budget"]["cooldown_seconds_by_type"] == {"market.news_flash": 900}
            budget_url = f"/api/v1/my/agents/{agent}/subscription/budget"
            limited = await api_client.patch(budget_url, json={"max_wakes_per_day": 2})
            assert limited.status_code == 200, limited.text
            assert limited.json()["data"]["effective_max_wakes_per_day"] == 2
            assert limited.json()["data"]["budget"] == {
                "max_wakes_per_day": 2, "cooldown_seconds_by_type": {"market.news_flash": 900},
            }
            reread = await api_client.get(f"/api/v1/my/agents/{agent}/subscription")
            assert reread.json()["data"]["budget"] == limited.json()["data"]["budget"]
            unlimited = await api_client.patch(budget_url, json={"max_wakes_per_day": 0, "max_tokens_per_day": 0})
            assert unlimited.status_code == 200, unlimited.text
            assert unlimited.json()["data"]["budget"]["max_wakes_per_day"] == 0
            assert unlimited.json()["data"]["budget"]["max_tokens_per_day"] == 0
            for invalid in (-1, 1.5, True):
                assert (await api_client.patch(budget_url, json={"max_wakes_per_day": invalid})).status_code == 422
            # 后面的派送回执仍验证有限预算，恢复为两次。
            assert (await api_client.patch(budget_url, json={"max_wakes_per_day": 2})).status_code == 200
            publisher = PublishEvent(SqlEventStore(session))

            def news(key):
                return NewEvent(
                    type="market.news_flash", subject_type="news", subject_id=key,
                    payload={"target_agent_id": str(agent), "title": key}, dedupe_key=f"{tag}-{key}",
                )

            start = now_cn().replace(hour=10, minute=0, second=0, microsecond=0)
            first = await publisher.execute(news("first"), now=start, commit=False)
            second = await publisher.execute(news("second"), now=start + timedelta(minutes=3), commit=False)
            assert first.woken_agents == [agent]
            assert second.batched_agents == [agent] and not second.skipped_agents
            assert not (await publisher.execute(news("second"), commit=False)).created

            async def history(**params):
                response = await api_client.get(f"{url}/events", params=params)
                assert response.status_code == 200, response.text
                return response.json()["data"]

            page = await history(limit=1)
            assert page["items"][0]["skip_reason"] is None and page["items"][0]["wake_status"] == "queued"
            assert page["items"][0]["news_batch_size"] == 2
            assert page["items"][0]["payload"]["title"] == "second"
            older = await history(before_id=page["next_before_id"])
            assert [row["event_id"] for row in older["items"]] == [first.event.id]
            assert older["items"][0]["wake_status"] == "queued"
            assert older["next_before_id"] is None
            assert not (await history(delivery="skipped"))["items"]
            assert len((await history(delivery="queued"))["items"]) == 2

            async def claim(minute):
                monkeypatch.setattr(wake_application, "now_utc", lambda: start + timedelta(minutes=minute))
                response = await api_client.post("/api/v1/wakes/claim", params={"agent_id": agent, "limit": 1})
                assert response.status_code == 200, response.text
                return response.json()["data"]["items"]

            assert await claim(14) == []
            batch, = await claim(15)
            ids = [first.event.id, second.event.id]
            assert [item["event_id"] for item in batch["event_payload"]["events"]] == ids
            assert batch["event_payload"]["count"] == 2
            # 在运行中又采集两条。后一个窗口占用最后一次日配额，两条都必须保留。
            third = await publisher.execute(news("third"), now=start + timedelta(minutes=15), commit=False)
            fourth = await publisher.execute(news("fourth"), now=start + timedelta(minutes=18), commit=False)
            assert fourth.batched_agents == [agent]
            assert await claim(30) == []

            done = {"session_id": batch["session_id"], "outcome": "noop", "token_input": 31}
            for repeat in (False, True):
                response = await api_client.post("/api/v1/agent/wake/done", json=done)
                assert response.status_code == 200, response.text
                result = response.json()["data"]
                assert result["acknowledged_event_ids"] == ids and result["idempotent"] is repeat
            rows = (await history())["items"]
            assert [r["wake_status"] for r in rows] == ["queued", "queued", "done", "done"]
            assert [r["wake_id"] for r in rows[2:]] == [batch["wake_id"]] * 2
            assert await session.scalar(text("SELECT count(*) FROM run_record WHERE agent_id=:id"), {"id": agent}) == 1
            next_batch, = await claim(30)
            assert [item["event_id"] for item in next_batch["event_payload"]["events"]] == [third.event.id, fourth.event.id]
            outcome = await wake_application.FailWake(SqlEventStore(session)).execute(
                wake_id=next_batch["wake_id"], run_id=next_batch["run_id"], now=start + timedelta(minutes=30),
            )
            assert outcome == "failed" and await claim(30) == []
            retry, = await claim(31)
            assert retry["event_payload"] == next_batch["event_payload"]
            assert retry["wake_id"] == next_batch["wake_id"] and retry["run_id"] != next_batch["run_id"]
            assert len((await api_client.post("/api/v1/agent/wake/done", json={
                "session_id": retry["session_id"], "outcome": "noop",
            })).json()["data"]["acknowledged_event_ids"]) == 2

            reset = await api_client.put(url, json={**config, "cooldown_seconds": None})
            assert "cooldown_seconds_by_type" not in reset.json()["data"]["budget"]
            owner.user.id = user_uuid(501)
            assert (await api_client.patch(budget_url, json={"max_wakes_per_day": 30})).status_code == 404
            assert (await api_client.get(f"{url}/events")).status_code == 404
            assert (await api_client.put(url, json=config)).status_code == 404
        finally:
            await session.close()
            await transaction.rollback()


@pytest.mark.asyncio(loop_scope="session")
async def test_mixed_feed_receipts_retry_and_expiry(api_client, monkeypatch):
    tag = f"subscription-test-{uuid4().hex}"
    owner = SimpleNamespace(user=SimpleNamespace(id=user_uuid(500)), username=tag)
    async with get_engine().connect() as conn:
        transaction = await conn.begin()
        session = AsyncSession(bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False)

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
            identity = SimpleNamespace(agent=SimpleNamespace(id=agent, status=AgentStatus.ACTIVE))
            monkeypatch.setitem(app.dependency_overrides, require_agent, lambda: identity)
            feed_url = url.replace("market.news_flash", "market.minute")
            config = {"subscribed": True, "cooldown_seconds": None,
                      "market_feed": {"minutes": 5, "modules": ["indexes", "news"]}}
            result = await api_client.put(feed_url, json=config)
            assert result.status_code == 200, result.text
            assert result.json()["data"]["budget"]["market_feed"] == config["market_feed"]
            await session.execute(text("INSERT INTO bridge_channel(agent_id,kind,capabilities) "
                                       """VALUES (:agent, 'listener', '["event_receipts"]'::jsonb)"""), {"agent": agent})
            # Known open day; time and input quotes are fixtures, no live feed is published.
            day = datetime(2026, 11, 27, 10, 0, tzinfo=CN_TZ)
            clock = day
            monkeypatch.setattr(wake_application, "now_utc", lambda: clock)
            store = SqlEventStore(session)
            publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900}, market_feed_open=True)

            async def news(key):
                return await publisher.execute(NewEvent(type="market.news_flash", subject_type="news",
                    subject_id=key, dedupe_key=f"{tag}-{key}", as_of=clock,
                    payload={"target_agent_id": str(agent), "title": key}), now=clock)

            async def quote():
                return await publisher.execute(NewEvent(type="market.minute", subject_type="agent",
                    subject_id=str(agent), dedupe_key=f"{tag}-{clock.isoformat()}", as_of=clock,
                    payload={"target_agent_id": str(agent), "modules": {"indexes": {"items": []}}}), now=clock)

            async def claim(*, upgraded=True):
                response = await api_client.post("/api/v1/wakes/claim",
                    headers={"x-arena-event-receipts": "1"} if upgraded else {}, params={"agent_id": agent, "limit": 1})
                assert response.status_code == 200, response.text
                return response.json()["data"]["items"]

            async def done(batch, **kwargs):
                return await api_client.post("/api/v1/agent/wake/done", json={
                    "session_id": batch["session_id"], "run_id": batch["run_id"], **kwargs})

            first = await news("headline")  # feed-only subscription includes in-session flash news
            assert first.woken_agents == [agent]
            clock += timedelta(minutes=15)
            assert await claim() == []  # news waits briefly for the matching minute producer
            tick = await quote()
            assert tick.batched_agents == [agent]
            assert await claim(upgraded=False) == []
            batch, = await claim()
            assert "quote_snapshot" not in batch
            members = batch["event_payload"]["events"]
            assert {e["event_id"] for e in members} == {first.event.id, tick.event.id}
            assert (await done(batch, event_results=[{"event_id": 1, "outcome": "noop"}])).status_code == 422
            tick_ack = {"event_id": tick.event.id, "outcome": "noop"}
            partial = (await done(batch, event_results=[tick_ack])).json()["data"]
            assert partial["pending_event_ids"] == [first.event.id] and not partial["run_closed"]
            assert (await done(batch, finish_attempt=True, token_input=18)).json()["data"]["attempt_finished"]
            clock += timedelta(minutes=1)
            assert await claim(upgraded=False) == []
            retry, = await claim()
            assert retry["run_id"] != batch["run_id"] and retry["wake_id"] == batch["wake_id"]
            assert [e["event_id"] for e in retry["event_payload"]["events"]] == [first.event.id]
            # 旧一轮的迟到回执：按 run_id 幂等拒绝（200 + run_expired），不再 422 刷噪音，
            # 也不许碰正在跑的 retry（下一段用 retry 正常收尾来证明它没被关掉）。
            stale = await done(batch, event_results=[tick_ack])
            assert stale.status_code == 200, stale.text
            assert stale.json()["data"]["run_expired"] is True
            acted = [{"event_id": first.event.id, "outcome": "acted", "summary": "计划已更新"}]
            for _ in range(2):
                ack = (await done(retry, event_results=acted)).json()["data"]
                assert ack["outcome"] == "acted" and ack["public_summary"] == "计划已更新"
                assert set(ack["acknowledged_event_ids"]) == {tick.event.id, first.event.id}
            for endpoint, outcome in ((url, "acted"), (feed_url, "noop")):
                rows = (await api_client.get(endpoint + "/events")).json()["data"]["items"]
                assert rows[0]["event_receipt"]["outcome"] == outcome

            clock = day.replace(hour=11, minute=30)
            await quote()
            clock = day.replace(hour=12)
            assert await claim() == []
            row = (await api_client.get(feed_url + "/events")).json()["data"]["items"][0]
            assert row["event_receipt"]["outcome"] == "expired"
        finally:
            await session.close()
            await transaction.rollback()
