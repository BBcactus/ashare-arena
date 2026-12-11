"""选股请求并发创建与状态机（审计 P2-2 / P2-3）：真库用例。

审计结论（`/tmp/audit-agent.md` P2-2 / P2-3）：

- P2-2：`CreateScreenRequest` 先查 `(user_id, client_request_id)` 再插入。并发下两个
  请求都查不到，第二条 INSERT 撞 `ux_screen_request_client` 唯一索引，`IntegrityError`
  未捕获 → 500。用例注释承诺「同一 key 重复提交返回原请求」，并发也必须成立。
- P2-3：`update_result` 无条件 UPDATE（不校验当前状态），迟到结果能把 `expired` 行改回
  `parsed/failed`；`expire_pending` 先 SELECT 再逐条 UPDATE，并发扫描重复处理同一行。

这里用真库（ASGITransport + 独立 session 的真并发）验证三条契约：

1. 12 并发提交同一 `client_request_id` → 全部 200、同一 request_id、恰好 1 行、
   `agent.screen_result` 之外只有一次 `human.screen_request` 事件（恰好一次副作用）；
2. `update_result` 对非 pending 行失效（条件更新 + rowcount），迟到结果返回「已过期」
   而不是覆盖（仓库层 + 用例层各一条）；
3. 两路并发 `expire_pending` → 每行只被处理一次（每行恰好一条过期审计）。

库不可用整个文件 skip（与 `tests/test_screen_requests_db.py` 同口径）。
"""
from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.agent.application.screen_requests import (
    MAX_PENDING_PER_AGENT,
    ExpireScreenRequests,
    SubmitScreenResult,
)
from app.agent.infrastructure.screen_request_repository import SqlScreenRequestRepository
from app.identity.api.deps import require_agent, require_user
from app.identity.application.users import UserContext
from app.identity.domain.models import UserAccount as DomainUser
from app.shared.events.application.publish import PublishEvent
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import Conflict
from app.shared.kernel.time import now_utc
from tests.identity_fixtures import principal_uuid, user_uuid

LOOP_SCOPE = "session"
OWNER_ID = user_uuid(994211)
BASE_PRINCIPAL = 99421100
ACTOR = "test-screen-race-db"
#: 审计原文用的「≥10 并发」。
CONCURRENCY = 12
#: item 105 复现用的并发数（PR #305 评审 R1 实测 20 个全部落库）。
LIMIT_CONCURRENCY = 20

_INSERT_PENDING_SQL = text(
    "insert into screen_request "
    "(request_id, user_id, agent_id, question, status, expires_at) "
    "values (:rid, :uid, :aid, :question, 'pending', :expires_at)"
)


class Env:
    def __init__(self, client: AsyncClient, agent_id: uuid.UUID) -> None:
        self.client = client
        self.agent_id = agent_id


def _user_ctx() -> UserContext:
    return UserContext(
        user=DomainUser(
            id=OWNER_ID,
            principal_id=OWNER_ID,
            username=ACTOR,
            display_name=ACTOR,
            status="active",
            last_login_at=None,
            created_at=None,  # type: ignore[arg-type]
        ),
        principal_id=OWNER_ID,
    )


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def env() -> AsyncIterator[Env]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1 from screen_request limit 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库/没迁移都只表示本机跑不了真库用例
        pytest.skip(f"选股请求并发用例需要 Postgres + alembic head：{exc}")

    from app.main import app

    async with session_scope() as session:
        inserted = await session.execute(
            text(
                "insert into agent (principal_id, name, role, memory_namespace, "
                "owner_user_id, status) "
                "values (:principal, :name, 'tester', :ns, :owner, 'active') "
                "returning id"
            ),
            {
                "principal": principal_uuid(BASE_PRINCIPAL + uuid.uuid4().int % 1_000_000),
                "name": f"screen-race-{uuid.uuid4().hex[:8]}",
                "ns": f"screen-race-{uuid.uuid4().hex[:8]}",
                "owner": OWNER_ID,
            },
        )
        agent_id = inserted.scalar_one()
        await session.execute(
            text(
                'insert into wake_policy (agent_id, "on", priority) '
                "values (:agent_id, '[\"human.screen_request\"]'::jsonb, 0) "
                'on conflict (agent_id) do update set "on" = excluded."on"'
            ),
            {"agent_id": agent_id},
        )

    holder: dict[str, Any] = {"agent_id": agent_id}
    app.dependency_overrides[require_agent] = lambda: SimpleNamespace(
        agent=SimpleNamespace(id=holder["agent_id"]), principal=SimpleNamespace(id=1)
    )
    app.dependency_overrides[require_user] = _user_ctx
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield Env(client, agent_id)
    finally:
        app.dependency_overrides.pop(require_agent, None)
        app.dependency_overrides.pop(require_user, None)
        # 只清本 fixture 的 agent / request 关联行（评审 P3-2）：按 `screen-%` 全局删
        # 会误伤其它用例的残留，也让并行/重排执行时互相耦合。
        async with session_scope() as session:
            request_ids = (
                await session.execute(
                    text(
                        "select request_id::text from screen_request "
                        "where agent_id = :agent"
                    ),
                    {"agent": agent_id},
                )
            ).scalars().all()
            event_keys = [
                key
                for request_id in request_ids
                for key in (
                    f"screen-request:{request_id}",
                    f"screen-result:{request_id}",
                )
            ]
            if event_keys:
                await session.execute(
                    text(
                        "delete from wake_queue where event_id in "
                        "(select id from event where dedupe_key = any(:keys))"
                    ),
                    {"keys": event_keys},
                )
                await session.execute(
                    text("delete from event where dedupe_key = any(:keys)"),
                    {"keys": event_keys},
                )
                await session.execute(
                    text(
                        "delete from audit_log where action like 'screen.%' "
                        "and subject_id = any(:rids)"
                    ),
                    {"rids": request_ids},
                )
            await session.execute(
                text("delete from screen_request where agent_id = :agent"),
                {"agent": agent_id},
            )
            await session.execute(
                text("delete from wake_queue where agent_id = :agent"),
                {"agent": agent_id},
            )
            await session.execute(
                text("delete from wake_policy where agent_id = :agent"),
                {"agent": agent_id},
            )
            await session.execute(
                text("delete from agent where id = :agent"), {"agent": agent_id}
            )


async def _scalar(sql: str, **params: Any) -> Any:
    async with session_scope() as session:
        return await session.scalar(text(sql), params)


async def _first_row(sql: str, **params: Any) -> Any:
    async with session_scope() as session:
        return (await session.execute(text(sql), params)).first()


async def _insert_pending(
    *, agent_id: uuid.UUID, question: str, expires_at: datetime
) -> uuid.UUID:
    request_id = uuid.uuid4()
    async with session_scope() as session:
        await session.execute(
            _INSERT_PENDING_SQL,
            {
                "rid": request_id,
                "uid": OWNER_ID,
                "aid": agent_id,
                "question": question,
                "expires_at": expires_at,
            },
        )
    return request_id


# ---------------------------------------------------------------- P2-2


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_concurrent_create_same_client_request_id_is_idempotent(env: Env) -> None:
    """12 并发同 `client_request_id`：全 200、同一 request_id、恰好 1 行 1 事件。"""
    client_request_id = f"race-{uuid.uuid4().hex[:8]}"
    body = {
        "agent_id": str(env.agent_id),
        "question": "并发提交同一句话选股",
        "client_request_id": client_request_id,
    }
    responses = await asyncio.gather(
        *(
            env.client.post("/api/v1/screen/requests", json=body)
            for _ in range(CONCURRENCY)
        )
    )

    failures = [
        response.json() for response in responses if response.status_code != 200
    ]
    assert not failures, f"并发提交出现非 200（P2-2 基线是 IntegrityError → 500）：{failures[:3]}"

    datas = [response.json()["data"] for response in responses]
    request_ids = {data["fact"]["request_id"] for data in datas}
    assert len(request_ids) == 1, f"同一幂等键返回了不同请求：{request_ids}"

    rows = await _scalar(
        "select count(*) from screen_request "
        "where user_id = :uid and client_request_id = :key",
        uid=OWNER_ID,
        key=client_request_id,
    )
    assert rows == 1, f"并发提交落库了 {rows} 行（唯一索引本应只允许 1 行）"

    # 只有真正创建的那一次可以发事件 / 入唤醒队列；其余按幂等回执。
    created = [data for data in datas if data["deduped"] is False]
    assert len(created) == 1, f"并发下「真正创建」应恰好一次：{len(created)}"
    request_id = next(iter(request_ids))
    events = await _scalar(
        "select count(*) from event where dedupe_key = :key",
        key=f"screen-request:{request_id}",
    )
    assert events == 1, f"human.screen_request 事件重复：{events}"
    wakes = await _scalar(
        "select count(*) from wake_queue where event_id in "
        "(select id from event where dedupe_key = :key)",
        key=f"screen-request:{request_id}",
    )
    assert wakes == 1, f"唤醒队列重复入队：{wakes}"


# ---------------------------------------------------------------- P2-3


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_update_result_does_not_overwrite_expired_row(env: Env) -> None:
    """仓库层：已 expired 的行，`update_result` 条件更新失效、状态与结果不被覆盖。"""
    request_id = await _insert_pending(
        agent_id=env.agent_id,
        question="过期后迟到结果",
        expires_at=now_utc() - timedelta(minutes=1),
    )
    async with session_scope() as session:
        await session.execute(
            text("update screen_request set status = 'expired' where request_id = :rid"),
            {"rid": request_id},
        )

    async with session_scope() as session:
        updated = await SqlScreenRequestRepository(session).update_result(
            request_id,
            status="parsed",
            parsed={"status": "parsed", "note": "agent 迟到结果"},
            parse_error=None,
        )
    assert updated is None, "非 pending 行不允许被 update_result 改写，应返回 None"

    row = await _first_row(
        "select status, parsed from screen_request where request_id = :rid",
        rid=request_id,
    )
    assert row is not None
    assert row[0] == "expired", f"expired 行被改回：{row[0]}"
    assert row[1] is None, f"expired 行被写入结果：{row[1]}"


class _ScannerRaceRepository(SqlScreenRequestRepository):
    """模拟并发过期扫描：在条件更新前，另一个事务已把行置 expired 并提交。"""

    race_hook: Callable[[], Awaitable[None]] | None = None

    async def update_result(
        self,
        request_id: uuid.UUID,
        *,
        status: str,
        parsed: dict,
        parse_error: dict | None,
    ):
        hook, self.race_hook = self.race_hook, None
        if hook is not None:
            await hook()
        return await super().update_result(
            request_id, status=status, parsed=parsed, parse_error=parse_error
        )


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_late_result_after_concurrent_expiry_is_rejected(env: Env) -> None:
    """用例层：结果在过期扫描提交后到达 → 409 `screen.request_expired`，不覆盖不产事件。"""
    expires_at = now_utc() - timedelta(seconds=1)
    submitted_at = expires_at - timedelta(seconds=1)  # 提交时还没过期（钳住用例时钟）
    request_id = await _insert_pending(
        agent_id=env.agent_id,
        question="扫描先到、结果后到",
        expires_at=expires_at,
    )

    async def expire_in_other_transaction() -> None:
        async with session_scope() as other:
            await other.execute(
                text(
                    "update screen_request set status = 'expired' "
                    "where request_id = :rid"
                ),
                {"rid": request_id},
            )
            await other.commit()

    conflict: Conflict | None = None
    async with session_scope() as session:
        repo = _ScannerRaceRepository(session)
        repo.race_hook = expire_in_other_transaction
        use_case = SubmitScreenResult(
            repo, publish=PublishEvent(SqlEventStore(session))
        )
        with pytest.raises(Conflict) as excinfo:
            await use_case.execute(
                agent_id=env.agent_id,
                request_id=request_id,
                status="rejected",
                unparsed=["看不懂"],
                now=submitted_at,
            )
        conflict = excinfo.value
    assert conflict.code == "screen.request_expired"

    row = await _first_row(
        "select status, parsed from screen_request where request_id = :rid",
        rid=request_id,
    )
    assert row[0] == "expired"
    assert row[1] is None
    events = await _scalar(
        "select count(*) from event where dedupe_key = :key",
        key=f"screen-result:{request_id}",
    )
    assert events == 0, "被过期拒绝的结果不允许发 agent.screen_result"
    audits = await _scalar(
        "select count(*) from audit_log where action = 'screen.result.submit' "
        "and subject_id = :rid",
        rid=str(request_id),
    )
    assert audits == 0, "被过期拒绝的结果不允许落「提交成功」审计"


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_concurrent_expire_scans_process_each_row_once(env: Env) -> None:
    """两路并发过期扫描：同一行只被处理一次（状态迁移 + 审计都只发生一次）。"""
    # 历史遗留的过期 pending 先收掉，本轮计数只反映自己造的行。
    async with session_scope() as session:
        await session.execute(
            text(
                "update screen_request set status = 'expired' "
                "where status = 'pending' and expires_at <= now()"
            )
        )

    request_ids: list[uuid.UUID] = []
    for _round in range(3):
        async with session_scope() as session:
            for index in range(2):
                request_id = uuid.uuid4()
                request_ids.append(request_id)
                await session.execute(
                    _INSERT_PENDING_SQL,
                    {
                        "rid": request_id,
                        "uid": OWNER_ID,
                        "aid": env.agent_id,
                        "question": f"并发扫描 {_round}-{index}",
                        "expires_at": now_utc() - timedelta(minutes=1),
                    },
                )

        async def scan() -> int:
            async with session_scope() as session:
                return await ExpireScreenRequests(
                    SqlScreenRequestRepository(session)
                ).execute(now=now_utc())

        counts = await asyncio.gather(scan(), scan())
        assert sum(counts) == 2, (
            f"两路扫描合计处理 {sum(counts)} 行（每轮只有 2 行过期 pending）：{counts}"
        )

    statuses = (
        await _scalar(
            "select count(*) from screen_request "
            "where request_id = any(:rids) and status = 'expired'",
            rids=request_ids,
        )
    )
    assert statuses == len(request_ids)

    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "select subject_id, count(*) from audit_log "
                    "where action = 'screen.request.expire' "
                    "and subject_id = any(:rids) group by subject_id"
                ),
                {"rids": [str(item) for item in request_ids]},
            )
        ).all()
    expected_ids = {str(item) for item in request_ids}
    counts_by_id = {row[0]: int(row[1]) for row in rows}
    assert set(counts_by_id) == expected_ids, (
        f"有行没被扫描到：{expected_ids - set(counts_by_id)}"
    )
    assert all(count == 1 for count in counts_by_id.values()), (
        f"同一行被重复处理（P2-3 基线：两路扫描各处理一次）：{counts_by_id}"
    )


# ---------------------------------------------------------------- 评审 P3：F1 / F2


class _ConcurrentWinnerRepository(SqlScreenRequestRepository):
    """模拟 F1：提交方 L 进入过期预检时，并发提交 W 已把行改成 parsed 并提交。"""

    race_hook: Callable[[], Awaitable[None]] | None = None

    async def mark_expired(self, request_id: uuid.UUID):
        hook, self.race_hook = self.race_hook, None
        if hook is not None:
            await hook()
        return await super().mark_expired(request_id)


def _winner_parsed(note: str) -> dict[str, Any]:
    """并发赢家 W 落库的结果签名（与失败态提交的结构逐键一致）。"""
    return {
        "status": "failed",
        "query": None,
        "conditions": [],
        "unparsed": [],
        "confidence": None,
        "note": note,
        "responded_at": "2026-12-11T09:00:00+08:00",
    }


async def _submit_into_expired_precheck(
    env: Env, *, winner_note: str, loser_note: str
) -> tuple[Any, uuid.UUID]:
    """行已过期待预检；预检的 mark_expired 之前，另一事务提交了失败态结果。"""
    request_id = await _insert_pending(
        agent_id=env.agent_id,
        question="过期预检撞并发提交",
        expires_at=now_utc() - timedelta(minutes=1),
    )

    async def winner_commit() -> None:
        async with session_scope() as other:
            await SqlScreenRequestRepository(other).update_result(
                request_id,
                status="failed",
                parsed=_winner_parsed(winner_note),
                parse_error=None,
            )
            await other.commit()

    async with session_scope() as session:
        repo = _ConcurrentWinnerRepository(session)
        repo.race_hook = winner_commit
        use_case = SubmitScreenResult(
            repo, publish=PublishEvent(SqlEventStore(session))
        )
        try:
            return (
                await use_case.execute(
                    agent_id=env.agent_id,
                    request_id=request_id,
                    status="failed",
                    note=loser_note,
                ),
                request_id,
            )
        except Conflict as exc:
            return exc, request_id


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_expired_precheck_defers_to_concurrent_winner_same_content(env: Env) -> None:
    """F1：预检想写 expired 时行已被并发提交成 failed（同内容）→ 幂等回执，不谎报过期。"""
    outcome, _request_id = await _submit_into_expired_precheck(
        env, winner_note="并发赢家", loser_note="并发赢家"
    )
    assert not isinstance(outcome, Conflict), (
        f"库内已是 failed，过期预检不能仍回 409 expired：{outcome.code}"
    )
    assert outcome.deduped is True
    assert outcome.fact["status"] == "failed"


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_expired_precheck_defers_to_concurrent_winner_different_content(
    env: Env,
) -> None:
    """F1：并发赢家内容不同 → 409 `already_parsed`（库内事实），不是 409 expired。"""
    outcome, _request_id = await _submit_into_expired_precheck(
        env, winner_note="赢家的结果", loser_note="迟到者的结果"
    )
    assert isinstance(outcome, Conflict), "不同内容应冲突，而不是静默成功"
    assert outcome.code == "screen.request_already_parsed"


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_submit_path_race_miss_defers_to_committed_winner(env: Env) -> None:
    """F1 同族：条件更新落空后的重读必须拿到库内最新行（绕过 identity map旧值）。"""
    winner_result = _winner_parsed("赢家的结果")
    request_id = await _insert_pending(
        agent_id=env.agent_id,
        question="并发同内容提交",
        expires_at=now_utc() + timedelta(minutes=10),
    )

    async def winner_commit() -> None:
        async with session_scope() as other:
            await SqlScreenRequestRepository(other).update_result(
                request_id,
                status="failed",
                parsed=winner_result,
                parse_error=None,
            )
            await other.commit()

    outcome: Any
    async with session_scope() as session:
        repo = _ScannerRaceRepository(session)
        repo.race_hook = winner_commit
        use_case = SubmitScreenResult(
            repo, publish=PublishEvent(SqlEventStore(session))
        )
        try:
            # 与赢家同内容 → 应幂等回执
            outcome = await use_case.execute(
                agent_id=env.agent_id,
                request_id=request_id,
                status="failed",
                note="赢家的结果",
            )
        except Conflict as exc:
            outcome = exc
    assert not isinstance(outcome, Conflict), (
        f"库内已是 failed（同内容），落空重读不能回 {outcome.code}"
    )
    assert outcome.deduped is True
    assert outcome.fact["status"] == "failed"


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_submit_expired_pending_writes_exactly_one_expire_audit(env: Env) -> None:
    """F2：提交路径把 pending 置 expired 时，与扫描路径写同样的过期审计且只写一次。"""
    request_id = await _insert_pending(
        agent_id=env.agent_id,
        question="提交路径过期也要审计",
        expires_at=now_utc() - timedelta(minutes=1),
    )

    async with session_scope() as session:
        use_case = SubmitScreenResult(
            SqlScreenRequestRepository(session),
            publish=PublishEvent(SqlEventStore(session)),
        )
        with pytest.raises(Conflict) as excinfo:
            await use_case.execute(
                agent_id=env.agent_id,
                request_id=request_id,
                status="rejected",
                unparsed=["看不懂"],
            )
    assert excinfo.value.code == "screen.request_expired"

    row = await _first_row(
        "select status from screen_request where request_id = :rid", rid=request_id
    )
    assert row[0] == "expired"
    audits = await _scalar(
        "select count(*) from audit_log where action = 'screen.request.expire' "
        "and subject_id = :rid",
        rid=str(request_id),
    )
    assert audits == 1, f"提交路径的过期迁移必须写恰好 1 条过期审计（实际 {audits}）"

    # 扫描路径随后再跑：行已 expired，不允许补写第二条审计。
    async with session_scope() as session:
        await ExpireScreenRequests(SqlScreenRequestRepository(session)).execute()
    audits = await _scalar(
        "select count(*) from audit_log where action = 'screen.request.expire' "
        "and subject_id = :rid",
        rid=str(request_id),
    )
    assert audits == 1, f"扫描路径与提交路径重复写审计（{audits} 条）"


# ---------------------------------------------------------------- item 105：pending 上限并发


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_concurrent_create_distinct_keys_respects_pending_limit(env: Env) -> None:
    """20 并发不同幂等键（同一 user+agent）：pending 上限仍是 5，副作用数与落库数一致。

    基线（bcb7bd05）：`count_pending` → `add` 之间无锁，20 个请求各自数到旧值后一起
    插入（PR #305 评审 R1 实测 20/20 落库），`MAX_PENDING_PER_AGENT` 只在串行时生效。
    修复后「计数 + 插入」由事务级 advisory lock 串行化：前 5 个 200，其余 429。
    """
    keys = [
        f"limit-{index}-{uuid.uuid4().hex[:8]}" for index in range(LIMIT_CONCURRENCY)
    ]
    responses = await asyncio.gather(
        *(
            env.client.post(
                "/api/v1/screen/requests",
                json={
                    "agent_id": str(env.agent_id),
                    "question": f"并发限流 {index}",
                    "client_request_id": key,
                },
            )
            for index, key in enumerate(keys)
        )
    )

    statuses = [response.status_code for response in responses]
    assert set(statuses) <= {200, 429}, f"并发创建出现意外状态码：{statuses}"
    created = [
        response.json()["data"] for response in responses if response.status_code == 200
    ]
    limited = [
        response.json()["data"] for response in responses if response.status_code == 429
    ]
    assert len(created) == MAX_PENDING_PER_AGENT, (
        f"20 并发落库 {len(created)} 条（上限 {MAX_PENDING_PER_AGENT}）："
        f"{[data['fact']['request_id'] for data in created]}"
    )
    assert len(limited) == LIMIT_CONCURRENCY - MAX_PENDING_PER_AGENT
    assert {data["code"] for data in limited} == {"screen.too_many_pending"}
    assert all(
        data["detail"]["max_pending"] == MAX_PENDING_PER_AGENT for data in limited
    )

    pending = await _scalar(
        "select count(*) from screen_request "
        "where user_id = :uid and agent_id = :aid and status = 'pending'",
        uid=OWNER_ID,
        aid=env.agent_id,
    )
    assert pending == MAX_PENDING_PER_AGENT, f"库内 pending={pending}，上限失守"

    request_ids = [data["fact"]["request_id"] for data in created]
    event_keys = [f"screen-request:{request_id}" for request_id in request_ids]
    events = await _scalar(
        "select count(*) from event where dedupe_key = any(:keys)", keys=event_keys
    )
    assert events == len(request_ids), (
        f"事件数 {events} 与落库数 {len(request_ids)} 不一致（每次创建恰好 1 条）"
    )
    wakes = await _scalar(
        "select count(*) from wake_queue where agent_id = :aid and event_id in "
        "(select id from event where dedupe_key = any(:keys))",
        aid=env.agent_id,
        keys=event_keys,
    )
    assert wakes == len(request_ids), (
        f"唤醒数 {wakes} 与落库数 {len(request_ids)} 不一致（每次创建恰好唤醒一次）"
    )
    audits = await _scalar(
        "select count(*) from audit_log where action = 'screen.request.create' "
        "and subject_id = any(:rids)",
        rids=request_ids,
    )
    assert audits == len(request_ids), (
        f"创建审计数 {audits} 与落库数 {len(request_ids)} 不一致"
    )


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_concurrent_same_key_at_pending_limit_is_still_deduped(env: Env) -> None:
    """pending 已 4 条时 12 并发同 key：幂等回执优先于限流，不能把重试判成 429。

    这条锁死修复的边界：串行化后后来者会先数到赢家刚提交的那条（pending=5），
    必须在限流判定之前重查幂等键——已存在的请求无论如何都返回原请求（§6.4）。
    """
    for index in range(MAX_PENDING_PER_AGENT - 1):
        await _insert_pending(
            agent_id=env.agent_id,
            question=f"限流占位 {index}",
            expires_at=now_utc() + timedelta(minutes=10),
        )
    client_request_id = f"limit-same-{uuid.uuid4().hex[:8]}"
    body = {
        "agent_id": str(env.agent_id),
        "question": "满额时重试同一句话选股",
        "client_request_id": client_request_id,
    }
    responses = await asyncio.gather(
        *(env.client.post("/api/v1/screen/requests", json=body) for _ in range(CONCURRENCY))
    )

    failures = [
        response.json() for response in responses if response.status_code != 200
    ]
    assert not failures, f"已满额时同 key 并发重试被拒（幂等回执应优先于限流）：{failures[:3]}"
    datas = [response.json()["data"] for response in responses]
    request_ids = {data["fact"]["request_id"] for data in datas}
    assert len(request_ids) == 1, f"同一幂等键返回了不同请求：{request_ids}"
    assert sum(1 for data in datas if data["deduped"] is False) == 1

    request_id = next(iter(request_ids))
    rows = await _scalar(
        "select count(*) from screen_request where user_id = :uid "
        "and client_request_id = :key",
        uid=OWNER_ID,
        key=client_request_id,
    )
    assert rows == 1
    pending = await _scalar(
        "select count(*) from screen_request "
        "where user_id = :uid and agent_id = :aid and status = 'pending'",
        uid=OWNER_ID,
        aid=env.agent_id,
    )
    assert pending == MAX_PENDING_PER_AGENT, f"并发重试多落了行：pending={pending}"
    events = await _scalar(
        "select count(*) from event where dedupe_key = :key",
        key=f"screen-request:{request_id}",
    )
    assert events == 1
    wakes = await _scalar(
        "select count(*) from wake_queue where event_id in "
        "(select id from event where dedupe_key = :key)",
        key=f"screen-request:{request_id}",
    )
    assert wakes == 1
