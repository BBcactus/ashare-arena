"""item 92 对抗回归套（首轮由对抗评审编写，随 PR #304 收编）。

专攻边界：类型变体/同形字、dedupe 命名空间互压、**并发竞态**（120/min 与
3/day 的首版实现是 check-then-insert，本套的并发用例在修复前真实失败——修复见
`PublishEvent`/路由的事务级 advisory lock）、**room 事件跨 agent 可见性**（修复前
非成员能列表 + 详情读到聊天全文）、非 dev 环境的匿名回落、chat role 变体。
"""
from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import NamedTuple

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

from app.core.config import settings
from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

OWNER_KEY = "ar92a-owner-key"
SERVICE_TOKEN = "ar92a-service-token"
PREFIX = "item92adv-"


class AgentFixture(NamedTuple):
    agent_id: uuid.UUID
    principal_id: uuid.UUID
    apikey: str


async def _create_agent() -> AgentFixture:
    from app.identity.application.agents import IssueApiKey
    from app.identity.infrastructure.sql_repository import SqlIdentityRepository

    tag = f"{PREFIX}{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('agent', :tag) RETURNING id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
        agent_id = (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, status) "
                    "VALUES (:pid, :name, '稳健打板手', :ns, 'active') RETURNING id"
                ),
                {"pid": principal_id, "name": tag, "ns": f"agent.{tag}"},
            )
        ).scalar_one()
        apikey, _key = await IssueApiKey(SqlIdentityRepository(session)).execute(
            agent_id=agent_id, name=tag, ttl_days=1
        )
        await session.commit()
    return AgentFixture(agent_id=agent_id, principal_id=principal_id, apikey=apikey)


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def fresh_agent(api_client: AsyncClient) -> AsyncIterator[AgentFixture]:
    created = await _create_agent()
    try:
        yield created
    finally:
        await _drop([created])


async def _drop(agents: list[AgentFixture]) -> None:
    params = {
        "prefix": f"%{PREFIX}%",
        "trace_prefix": f"{PREFIX}%",
        "aids": [agent.agent_id for agent in agents],
        "pids": [agent.principal_id for agent in agents],
    }
    async with session_scope() as session:
        event_ids = "SELECT id FROM event WHERE dedupe_key LIKE :prefix OR trace_id LIKE :trace_prefix"
        await session.execute(
            text(f"DELETE FROM subscription_skip WHERE event_id IN ({event_ids})"), params
        )
        await session.execute(
            text(f"DELETE FROM wake_queue WHERE event_id IN ({event_ids})"), params
        )
        await session.execute(text("DELETE FROM audit_log WHERE trace_id LIKE :trace_prefix"), params)
        await session.execute(text("DELETE FROM event WHERE dedupe_key LIKE :prefix OR trace_id LIKE :trace_prefix"), params)
        await session.execute(text("DELETE FROM apikey WHERE principal_id = ANY(:pids)"), params)
        await session.execute(text("DELETE FROM agent WHERE id = ANY(:aids)"), params)
        await session.execute(text("DELETE FROM principal WHERE id = ANY(:pids)"), params)
        await session.commit()


def _hdr(agent: AgentFixture) -> dict[str, str]:
    return {"Authorization": f"Bearer {agent.apikey}"}


def _body(*, type_: str, agent_id: uuid.UUID, **extra) -> dict:
    body = {
        "type": type_,
        "subject_type": "agent",
        "subject_id": str(agent_id),
        "payload": {"agent_id": str(agent_id)},
        "dedupe_key": f"{PREFIX}{uuid.uuid4().hex}",
        "trace_id": f"{PREFIX}t-{uuid.uuid4().hex[:12]}",
    }
    body.update(extra)
    return body


async def _count_where(sql: str, params: dict) -> int:
    async with session_scope() as session:
        return int((await session.execute(text(sql), params)).scalar_one())


# ---------------------------------------------------------------- 类型变体 / 编码

VARIANTS = [
    "HUMAN.DIRECTIVE",
    "human.DIRECTIVE",
    "Human.directive",
    "human.directive ",
    " human.directive",
    "human.directive\u200b",  # 零宽后缀
    "human.dirеctive",  # 西里尔 е 同形字
    "system.KILL_SWITCH",
    "agent.Self_Trigger",
]


@pytest.mark.parametrize("variant", VARIANTS)
async def test_type_variants_never_publish(api_client, fresh_agent, variant):
    """大小写/空白/同形字变体：未注册 → 422；任何变体都不允许落库成人类/系统事件。"""
    body = _body(type_=variant, agent_id=fresh_agent.agent_id)
    r = await api_client.post("/api/v1/events", json=body, headers=_hdr(fresh_agent))
    assert r.status_code in (403, 422), r.text
    assert r.json()["data"]["code"] in ("invalid_argument", "event.type_forbidden")
    n = await _count_where("SELECT count(*) FROM event WHERE dedupe_key = :k", {"k": body["dedupe_key"]})
    assert n == 0


# ---------------------------------------------------------------- dedupe 命名空间

async def test_agent_cannot_preempt_owner_directive_slot(api_client, fresh_agent, monkeypatch):
    """agent 先用 `directive:X`，owner 再用同 key：必须两条都建（命名空间隔离）。"""
    monkeypatch.setattr(settings, "zt_owner_key", OWNER_KEY)
    shared = f"{PREFIX}directive-probe"
    b1 = _body(type_="agent.task_status", agent_id=fresh_agent.agent_id, dedupe_key=shared)
    r1 = await api_client.post("/api/v1/events", json=b1, headers=_hdr(fresh_agent))
    assert r1.status_code == 200, r1.text
    assert r1.json()["data"]["dedupe_key"] == f"agent:{fresh_agent.agent_id}:{shared}"
    b2 = _body(
        type_="human.directive", agent_id=fresh_agent.agent_id,
        subject_type="chat_message", dedupe_key=shared,
    )
    r2 = await api_client.post("/api/v1/events", json=b2, headers={"X-ZT-Key": OWNER_KEY})
    assert r2.status_code == 200, r2.text
    assert r2.json()["data"]["deduped"] is False, "owner 指令被 agent 预占槽位抑制"
    n = await _count_where(
        "SELECT count(*) FROM event WHERE dedupe_key LIKE :p", {"p": f"%{PREFIX}directive-probe"}
    )
    assert n == 2


async def test_two_agents_same_dedupe_key_independent(api_client, fresh_agent, monkeypatch):
    """两个 agent 用同一 raw dedupe_key：各自命名空间，互不抑制。"""
    other = await _create_agent()
    try:
        shared = f"{PREFIX}cross-agent"
        r1 = await api_client.post(
            "/api/v1/events",
            json=_body(type_="agent.task_status", agent_id=fresh_agent.agent_id, dedupe_key=shared),
            headers=_hdr(fresh_agent),
        )
        r2 = await api_client.post(
            "/api/v1/events",
            json=_body(type_="agent.task_status", agent_id=other.agent_id, dedupe_key=shared),
            headers=_hdr(other),
        )
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.json()["data"]["deduped"] is False
        assert r2.json()["data"]["deduped"] is False
        # agent1 伪造前缀也不行：raw = "agent:{other}:..." 会被再包一层
        r3 = await api_client.post(
            "/api/v1/events",
            json=_body(
                type_="agent.task_status", agent_id=fresh_agent.agent_id,
                dedupe_key=f"agent:{other.agent_id}:spoof",
            ),
            headers=_hdr(fresh_agent),
        )
        assert r3.status_code == 200
        assert r3.json()["data"]["dedupe_key"] == f"agent:{fresh_agent.agent_id}:agent:{other.agent_id}:spoof"
    finally:
        await _drop([other])


# ---------------------------------------------------------------- 凭证优先级 / 失败即拒

async def test_wrong_owner_key_does_not_downgrade_to_agent(api_client, fresh_agent, monkeypatch):
    monkeypatch.setattr(settings, "zt_owner_key", OWNER_KEY)
    body = _body(type_="agent.task_status", agent_id=fresh_agent.agent_id)
    r = await api_client.post(
        "/api/v1/events",
        json=body,
        headers={**_hdr(fresh_agent), "X-ZT-Key": OWNER_KEY + "-wrong"},
    )
    assert r.status_code == 403 and r.json()["data"]["code"] == "auth.owner_key_invalid"


async def test_user_jwt_rejected_on_publish(api_client, fresh_agent):
    r = await api_client.post(
        "/api/v1/events",
        json=_body(type_="agent.task_status", agent_id=fresh_agent.agent_id),
        headers={"Authorization": "Bearer eyJhbGci.eyJ1aWQ".ljust(40, "x").replace(".", ".")},
    )
    # 不是合法 JWT 也算 Bearer：非空、两个点 → JWT 分支 → 401（不接受 JWT）或解码失败 401
    assert r.status_code == 401, r.text


async def test_service_token_variants(api_client, fresh_agent, monkeypatch):
    # 未配置服务 token：带任何 X-Arena-Service-Token → 401（通道关闭）
    r = await api_client.post(
        "/api/v1/events",
        json=_body(type_="agent.task_status", agent_id=fresh_agent.agent_id),
        headers={"X-Arena-Service-Token": "whatever"},
    )
    assert r.status_code == 401 and r.json()["data"]["code"] == "auth.service_token_unconfigured"
    monkeypatch.setattr(settings, "arena_service_token", SERVICE_TOKEN)
    # 错 token → 403
    r = await api_client.post(
        "/api/v1/events",
        json=_body(type_="agent.task_status", agent_id=fresh_agent.agent_id),
        headers={"X-Arena-Service-Token": "nope"},
    )
    assert r.status_code == 403
    # 对 token：agent./human. 前缀一律 403
    for t in ("agent.self_trigger", "agent.reply", "human.directive", "room.mention"):
        r = await api_client.post(
            "/api/v1/events",
            json=_body(type_=t, agent_id=fresh_agent.agent_id, subject_type="room", subject_id="1"),
            headers={"X-Arena-Service-Token": SERVICE_TOKEN},
        )
        assert r.status_code == 403, (t, r.text)
    # 对 token + 内部类型 → 200，origin 按目录，dedupe 前缀 service:
    body = _body(type_="market.limit_up", agent_id=fresh_agent.agent_id,
                 subject_type="stock", subject_id="600000", dedupe_key=f"{PREFIX}svc-d")
    r = await api_client.post(
        "/api/v1/events", json=body, headers={"X-Arena-Service-Token": SERVICE_TOKEN}
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["origin"] == "rule"
    assert data["dedupe_key"] == f"service:{PREFIX}svc-d"
    # 服务身份自报 origin 不一致 → 403
    body2 = _body(type_="market.limit_up", agent_id=fresh_agent.agent_id,
                  subject_type="stock", subject_id="600000", origin="human:attacker")
    r = await api_client.post(
        "/api/v1/events", json=body2, headers={"X-Arena-Service-Token": SERVICE_TOKEN}
    )
    assert r.status_code == 403 and r.json()["data"]["code"] == "event.origin_forbidden"
    # 服务 token 审计 actor_type=system（受 ck 约束）
    async with session_scope() as session:
        rows = (
            await session.execute(
                text("SELECT actor_type, actor_id FROM audit_log WHERE trace_id = :t"),
                {"t": body["trace_id"]},
            )
        ).all()
    assert rows and all(r_[0] == "system" and r_[1] == "service" for r_ in rows)


# ---------------------------------------------------------------- severity 边界

async def test_agent_severity_zero_blocked_for_every_type(api_client, fresh_agent):
    for t in ("agent.self_trigger", "agent.task_status", "agent.reply"):
        r = await api_client.post(
            "/api/v1/events",
            json=_body(type_=t, agent_id=fresh_agent.agent_id, severity=0),
            headers=_hdr(fresh_agent),
        )
        assert r.status_code == 403 and r.json()["data"]["code"] == "event.severity_forbidden", t
        r = await api_client.post(
            "/api/v1/events",
            json=_body(type_=t, agent_id=fresh_agent.agent_id, severity=2),
            headers=_hdr(fresh_agent),
        )
        assert r.status_code == 200, t
    # 自报 severity 高于目录（P2 → P1/0）一律 403（item 92 P3 收紧：不得抬升优先级）
    r = await api_client.post(
        "/api/v1/events",
        json=_body(type_="agent.reply", agent_id=fresh_agent.agent_id, severity=1),
        headers=_hdr(fresh_agent),
    )
    assert r.status_code == 403 and r.json()["data"]["code"] == "event.severity_forbidden"


# ---------------------------------------------------------------- 配额竞态（重点）

async def test_self_trigger_quota_race_parallel(api_client, fresh_agent):
    """10 个并发 self_trigger（各自唯一 dedupe）：无锁 check-then-insert 是否击穿 3/日。"""
    reqs = [
        api_client.post(
            "/api/v1/events",
            json=_body(type_="agent.self_trigger", agent_id=fresh_agent.agent_id,
                       dedupe_key=f"{PREFIX}st-{i}"),
            headers=_hdr(fresh_agent),
        )
        for i in range(10)
    ]
    results = await asyncio.gather(*reqs)
    created = sum(
        1 for r in results if r.status_code == 200 and not r.json()["data"]["deduped"]
    )
    stored = await _count_where(
        "SELECT count(*) FROM event WHERE type='agent.self_trigger' AND origin=:o",
        {"o": f"agent:{fresh_agent.agent_id}"},
    )
    # 断言「期望的正确行为」：无论并发多高，当天最多 3 条
    assert created <= 3, f"并发击穿每日 3 条自激配额：created={created}, stored={stored}"
    assert stored <= 3, f"落库超过配额：{stored}"


async def test_self_trigger_dedicated_endpoint_race(api_client, fresh_agent):
    """专用端点 `/events/self-trigger` 同样 check-then-insert：并发是否击穿。"""
    reqs = [
        api_client.post(
            "/api/v1/events/self-trigger",
            json={
                "subject_type": "stock",
                "subject_id": f"{PREFIX}s",
                "payload": {"probe": i},
                "reason": f"{PREFIX}r",
            },
            headers=_hdr(fresh_agent),
        )
        for i in range(8)
    ]
    results = await asyncio.gather(*reqs)
    ok = sum(1 for r in results if r.status_code == 200)
    stored = await _count_where(
        "SELECT count(*) FROM event WHERE type='agent.self_trigger' AND origin=:o",
        {"o": f"agent:{fresh_agent.agent_id}"},
    )
    assert ok <= 3, f"专用端点并发击穿：ok={ok}, stored={stored}"


async def test_rate_limit_race_parallel(api_client, fresh_agent, monkeypatch):
    monkeypatch.setattr(settings, "agent_event_publish_rate_per_min", 5)
    reqs = [
        api_client.post(
            "/api/v1/events",
            json=_body(type_="agent.task_status", agent_id=fresh_agent.agent_id,
                       dedupe_key=f"{PREFIX}rl-{i}"),
            headers=_hdr(fresh_agent),
        )
        for i in range(12)
    ]
    results = await asyncio.gather(*reqs)
    ok = sum(1 for r in results if r.status_code == 200)
    limited = sum(1 for r in results if r.status_code == 429)
    assert ok <= 5, f"并发击穿 5/min 限流：ok={ok} limited={limited}"


async def test_dedupe_hit_does_not_consume_rate_budget(api_client, fresh_agent, monkeypatch):
    """限流只数落库事件：dedupe 命中的请求不计数 → 可以无限量打请求（DoS 面备注）。"""
    monkeypatch.setattr(settings, "agent_event_publish_rate_per_min", 3)
    shared = f"{PREFIX}rate-dedup"
    first = await api_client.post(
        "/api/v1/events",
        json=_body(type_="agent.task_status", agent_id=fresh_agent.agent_id, dedupe_key=shared),
        headers=_hdr(fresh_agent),
    )
    assert first.status_code == 200
    # 之后全部 dedupe 命中（不新建行）：限流按已建事件数计，命中请求不增长 → 永远不 429
    statuses = []
    for _ in range(10):
        r = await api_client.post(
            "/api/v1/events",
            json=_body(type_="agent.task_status", agent_id=fresh_agent.agent_id, dedupe_key=shared),
            headers=_hdr(fresh_agent),
        )
        statuses.append(r.status_code)
    assert all(s == 200 for s in statuses), statuses  # 记录当前行为：限流数的是事件不是请求


# ---------------------------------------------------------------- 读通道 IDOR / room 泄漏


async def test_detail_idor_and_trace_chain(api_client, fresh_agent):
    a, b = fresh_agent, await _create_agent()
    try:
        trace = f"{PREFIX}trace-shared"
        # A 两条 + B 一条，同 trace
        for _ in range(2):
            body = _body(type_="agent.task_status", agent_id=a.agent_id, trace_id=trace)
            r = await api_client.post("/api/v1/events", json=body, headers=_hdr(a))
            assert r.status_code == 200
        body_b = _body(type_="agent.task_status", agent_id=b.agent_id, trace_id=trace)
        r = await api_client.post("/api/v1/events", json=body_b, headers=_hdr(b))
        assert r.status_code == 200
        b_id = r.json()["data"]["event_id"]
        r = await api_client.get(f"/api/v1/events/{b_id}", headers=_hdr(b))
        assert r.status_code == 200
        chain = r.json()["data"].get("chain", [])
        chain_ids = {item["id"] for item in chain}
        assert b_id in chain_ids
        # A 的两条不能出现在 B 的链路里
        async with session_scope() as session:
            rows = (
                await session.execute(
                    text("SELECT id FROM event WHERE trace_id=:t AND origin=:o"),
                    {"t": trace, "o": f"agent:{a.agent_id}"},
                )
            ).all()
        a_ids = {row[0] for row in rows}
        assert a_ids, "seed failed"
        assert not (chain_ids & a_ids), f"B 借 trace 链路看到了 A 的事件: {chain_ids & a_ids}"
        # 直接拿 A 的事件 id
        a_first = next(iter(a_ids))
        r = await api_client.get(f"/api/v1/events/{a_first}", headers=_hdr(b))
        assert r.status_code == 404, r.text
    finally:
        await _drop([b])


async def test_room_events_visible_to_non_member(api_client, fresh_agent):
    """room.message / room.mention / room.digest 的 subject_type=room、payload 不带 agent_id：
    任何 agent 都能列表 + 详情读到别人房间的聊天内容（跨租户泄漏）。"""
    other_room = 999001 + uuid.uuid4().int % 999
    content = f"秘密作战计划-{uuid.uuid4().hex[:8]}"
    async with session_scope() as session:
        eid = (
            await session.execute(
                text(
                    "INSERT INTO event (type, severity, subject_type, subject_id, payload,"
                    " dedupe_key, origin, trace_id, as_of, created_at)"
                    " VALUES ('room.message', 2, 'room', :rid,"
                    " CAST(:p AS jsonb), :k, 'agent:00000000-0000-0000-0000-000000000000',"
                    " :t, now(), now()) RETURNING id"
                ),
                {
                    "rid": str(other_room),
                    "p": f'{{"room_id": {other_room}, "content": "{content}", "from_agent_id": "00000000-0000-0000-0000-000000000000"}}',
                    "k": f"{PREFIX}room-{other_room}",
                    "t": f"{PREFIX}room-trace",
                },
            )
        ).scalar_one()
        await session.commit()
    try:
        r = await api_client.get(
            f"/api/v1/events/{eid}", headers=_hdr(fresh_agent)
        )
        leaked_by_detail = r.status_code == 200
        r2 = await api_client.get("/api/v1/events", params={"types": "room.message"}, headers=_hdr(fresh_agent))
        leaked_by_list = content in r2.text
        # 正确行为应是 404/不可见；此处若绿说明泄漏存在
        assert not (leaked_by_detail or leaked_by_list), (
            f"跨 agent 房间事件泄漏: detail={leaked_by_detail} list={leaked_by_list}"
        )
    finally:
        async with session_scope() as session:
            await session.execute(text("DELETE FROM event WHERE id=:i"), {"i": eid})
            await session.commit()


# ---------------------------------------------------------------- 非 dev 匿名面

async def test_prod_env_no_anonymous_anywhere(api_client, fresh_agent, monkeypatch):
    monkeypatch.setattr(settings, "app_env", "prod")
    monkeypatch.setattr(settings, "api_auth_required", False)  # 故意保留误配，验证仍 fail-closed
    r = await api_client.get("/api/v1/wakes")
    assert r.status_code == 401, ("wakes", r.text)
    r = await api_client.get("/api/v1/events")
    assert r.status_code == 401, ("events", r.text)
    r = await api_client.post("/api/v1/wakes/reap")
    assert r.status_code == 401, ("reap", r.text)
    r = await api_client.post(
        "/api/v1/chat/messages/agent", json={"content": f"{PREFIX}hi", "role": "agent"}
    )
    assert r.status_code == 401, ("chat agent reply", r.text)
    r = await api_client.post(
        "/api/v1/agents", json={"name": f"{PREFIX}anon-agent"}
    )
    assert r.status_code in (401, 403), ("create agent anonymous", r.text)
    r = await api_client.get("/api/v1/events/1")
    assert r.status_code == 401


async def test_prod_env_weak_owner_key_still_403_without_dev_fallback(api_client, monkeypatch):
    monkeypatch.setattr(settings, "app_env", "prod")
    monkeypatch.setattr(settings, "zt_owner_key", "")
    r = await api_client.post("/api/v1/wakes/reap", headers={"X-ZT-Key": "anything"})
    assert r.status_code == 403, r.text


# ---------------------------------------------------------------- wakes 通道细节

async def test_wakes_status_param_and_owner_key_view(api_client, fresh_agent, monkeypatch):
    other = await _create_agent()
    try:
        r = await api_client.get(
            "/api/v1/wakes", params={"agent_id": str(other.agent_id)}, headers=_hdr(fresh_agent)
        )
        assert r.status_code == 404, r.text
        assert r.json()["data"]["code"] == "agent.not_found"
        # 不带 agent_id：只回自己
        r = await api_client.get("/api/v1/wakes", headers=_hdr(fresh_agent))
        assert r.status_code == 200
        rows = r.json()["data"]["items"]
        assert all(x["agent_id"] == str(fresh_agent.agent_id) for x in rows)
        # 任意 status 字符串不能变成 SQL 注入面/别的 agent
        r = await api_client.get(
            "/api/v1/wakes", params={"status": "' OR 1=1 --"}, headers=_hdr(fresh_agent)
        )
        assert r.status_code == 200
        assert all(x["agent_id"] == str(fresh_agent.agent_id) for x in r.json()["data"]["items"])
        monkeypatch.setattr(settings, "zt_owner_key", OWNER_KEY)
        r = await api_client.get(
            "/api/v1/wakes", params={"agent_id": str(other.agent_id)},
            headers={"X-ZT-Key": OWNER_KEY},
        )
        assert r.status_code == 200, r.text
    finally:
        await _drop([other])


async def test_reap_channels(api_client, fresh_agent, monkeypatch):
    # agent apikey → 403
    r = await api_client.post("/api/v1/wakes/reap", headers=_hdr(fresh_agent))
    assert r.status_code == 403 and r.json()["data"]["code"] == "auth.forbidden", r.text
    monkeypatch.setattr(settings, "arena_service_token", SERVICE_TOKEN)
    r = await api_client.post(
        "/api/v1/wakes/reap", headers={"X-Arena-Service-Token": SERVICE_TOKEN}
    )
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------- chat role / 控制路由

async def test_chat_agent_role_variants(api_client, fresh_agent):
    r = await api_client.post(
        "/api/v1/chat/messages/agent",
        json={"content": f"{PREFIX}u1", "role": "user"},
        headers=_hdr(fresh_agent),
    )
    assert r.status_code == 403 and r.json()["data"]["code"] == "chat.role_forbidden", r.text
    r = await api_client.post(
        "/api/v1/chat/messages/agent",
        json={"content": f"{PREFIX}u2", "role": "User"},
        headers=_hdr(fresh_agent),
    )
    assert r.status_code == 422, r.text  # 枚举大小写变体：模式校验拒
    async with session_scope() as session:
        n = (
            await session.execute(
                text("SELECT count(*) FROM chat_message WHERE content LIKE :p"),
                {"p": f"{PREFIX}u%"},
            )
        ).scalar_one()
    assert n == 0


async def test_chat_control_routes_reject_agent_key(api_client, fresh_agent):
    r = await api_client.put(
        "/api/v1/chat/acp-reuse", json={"enabled": False}, headers=_hdr(fresh_agent)
    )
    assert r.status_code == 403 and r.json()["data"]["code"] == "auth.forbidden", r.text
    r = await api_client.post(
        "/api/v1/chat/commands", json={"text": "/new"}, headers=_hdr(fresh_agent)
    )
    assert r.status_code == 403, r.text
    r = await api_client.post(
        f"/api/v1/turns/{PREFIX}batch-1/cancel", headers=_hdr(fresh_agent)
    )
    assert r.status_code == 403, r.text
