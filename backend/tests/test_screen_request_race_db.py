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
        async with session_scope() as session:
            await session.execute(
                text(
                    "delete from wake_queue where event_id in "
                    "(select id from event where dedupe_key like 'screen-%')"
                )
            )
            await session.execute(
                text("delete from event where dedupe_key like 'screen-%'")
            )
            await session.execute(
                text("delete from audit_log where action like 'screen.%'")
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
