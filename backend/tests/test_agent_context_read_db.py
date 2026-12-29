"""上下文读接口（item 243 S2）的真库契约：会话分组 / 未分组桶 / 游标分页。

为什么要真库：分组是 `GROUP BY context_session_id` + `count(distinct coalesce(run_id, session_id))`
的 SQL 语义，`NULL` 那一组的行为（`IS NULL` 是一个组，不是一个错误）只有 Postgres 能给答案；
假仓储只能验证 Python 整形，验证不了「老数据会不会被拆成多组」。

库连不上整个文件 skip（同 `test_prompt_report_db.py`；worktree 用主 checkout 的 `.env`）。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.agent.api import admin_context_routes
from app.agent.application.context_audit import (
    UNGROUPED_KEY,
    decode_session_cursor,
    encode_session_cursor,
    session_item,
    turn_items,
)
from app.agent.infrastructure.context_repository import SqlContextReader
from app.agent.infrastructure.models import (
    AgentConversation,
    AgentConversationEvent,
    RunPrompt,
)
from app.identity.domain.admin import AdminPrincipal, AdminRole, AdminStatus, AdminUser
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import InvalidArgument, NotFound
from tests.identity_fixtures import agent_uuid

LOOP_SCOPE = "session"
#: 探针 agent：不建外键，用 993 段避开真 agent（同 `test_agent_tasks_db` 的约定）。
PROBE_AGENT_ID = agent_uuid(993192)
T0 = datetime(2026, 11, 26, 1, 0, tzinfo=UTC)


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def db() -> AsyncIterator[None]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
        pytest.skip(f"上下文读接口真库契约需要 Postgres（backend/.env 的 DATABASE_URL）：{exc}")
    yield


def _sid() -> str:
    return f"sess-probe-{uuid.uuid4()}"


async def _cleanup() -> None:
    async with session_scope() as session:
        await session.execute(
            text("delete from run_prompt where agent_id = :aid"), {"aid": PROBE_AGENT_ID}
        )
        await session.execute(
            text("delete from agent_conversation where agent_id = :aid"),
            {"aid": PROBE_AGENT_ID},
        )


def _prompt_row(
    *,
    context_session_id: str | None,
    run_id: int,
    variant: str,
    used: bool,
    origin: str,
    total_tokens: int,
    at: datetime,
    load_failed: bool = False,
) -> RunPrompt:
    content = f"prompt-{run_id}-{variant}"
    return RunPrompt(
        agent_id=PROBE_AGENT_ID,
        run_id=run_id,
        session_id=f"wake:probe-{run_id}",
        batch_id=f"turn-run-{run_id}",
        variant=variant,
        attempt=0,
        used=used,
        fallback=False,
        rotated=False,
        transport="acp",
        cli="claude",
        listener_version="0.3.0",
        origin=origin,
        access="held",
        content=content,
        content_chars=len(content),
        content_sha256="y" * 64,
        truncated=False,
        sections=[],
        system_channel="acp_session_new",
        system_chars=10,
        context_session_id=context_session_id,
        session_info={
            "total_tokens": total_tokens,
            "load_failed": load_failed,
            "verdict": "system 段变更" if variant == "full" else "续用",
        },
        reported_at=at,
        ingested_at=at,
    )


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_sessions_group_by_context_session_and_hide_nulls_by_default(
    db: None,
) -> None:
    session_a, session_b = _sid(), _sid()
    try:
        async with session_scope() as session:
            session.add_all(
                [
                    # 会话 A：一轮全量 + 一轮续用（含一条未发送的 full 备选）
                    _prompt_row(
                        context_session_id=session_a,
                        run_id=9001,
                        variant="full",
                        used=True,
                        origin="scheduler",
                        total_tokens=100,
                        at=T0,
                    ),
                    _prompt_row(
                        context_session_id=session_a,
                        run_id=9002,
                        variant="full",
                        used=False,
                        origin="human",
                        total_tokens=250,
                        at=T0 + timedelta(minutes=1),
                    ),
                    _prompt_row(
                        context_session_id=session_a,
                        run_id=9002,
                        variant="resume",
                        used=True,
                        origin="human",
                        total_tokens=250,
                        at=T0 + timedelta(minutes=1, seconds=1),
                        load_failed=True,
                    ),
                    # 会话 B：一轮全量
                    _prompt_row(
                        context_session_id=session_b,
                        run_id=9003,
                        variant="full",
                        used=True,
                        origin="scheduler",
                        total_tokens=50,
                        at=T0 + timedelta(minutes=2),
                    ),
                    # 老数据：context_session_id 为 NULL，默认不进列表
                    _prompt_row(
                        context_session_id=None,
                        run_id=9004,
                        variant="full",
                        used=True,
                        origin="human",
                        total_tokens=10,
                        at=T0 + timedelta(minutes=3),
                    ),
                ]
            )

        async with session_scope() as session:
            reader = SqlContextReader(session)
            rows, has_more, total = await reader.sessions(PROBE_AGENT_ID, limit=10)
            with_nulls, _, total_with_nulls = await reader.sessions(
                PROBE_AGENT_ID, limit=10, include_ungrouped=True
            )

        # 默认：只有真实会话，`total` 也不含老数据
        assert total == 2
        assert has_more is False
        assert sorted(row["context_session_id"] for row in rows) == sorted([session_a, session_b])

        assert total_with_nulls == 3
        by_sid = {row["context_session_id"]: session_item(row) for row in with_nulls}
        assert set(by_sid) == {session_a, session_b, None}
        a = by_sid[session_a]
        assert a["reported"] is True
        assert a["turns"] == 2  # run 9001 + run 9002（同一轮的 full/resume 只算一轮）
        assert a["prompt_rows"] == 3
        assert (a["full_used"], a["resume_used"], a["unused_full"]) == (1, 1, 1)
        assert a["tokens"] == {"total": 250, "delta": 150, "samples": 3}
        assert a["origins"] == {"scheduler": 1, "human": 1}
        assert a["load_failed"] == 1
        assert a["last_verdict"] == "system 段变更"
        assert a["cli"] == "claude" and a["transport"] == "acp"

        b = by_sid[session_b]
        assert (b["turns"], b["full_used"], b["resume_used"], b["unused_full"]) == (1, 1, 0, 0)

        ungrouped = by_sid[None]
        assert ungrouped["reported"] is False
        assert ungrouped["session_key"] == UNGROUPED_KEY
        assert ungrouped["turns"] == 1
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_session_detail_and_turn_order(db: None) -> None:
    session_a = _sid()
    try:
        async with session_scope() as session:
            session.add_all(
                [
                    _prompt_row(
                        context_session_id=session_a,
                        run_id=9101,
                        variant="full",
                        used=True,
                        origin="scheduler",
                        total_tokens=10,
                        at=T0,
                    ),
                    # 续用轮：同一 run 同时有 full(未发送) + resume(实际发送)
                    _prompt_row(
                        context_session_id=session_a,
                        run_id=9102,
                        variant="full",
                        used=False,
                        origin="human",
                        total_tokens=40,
                        at=T0 + timedelta(minutes=5),
                    ),
                    _prompt_row(
                        context_session_id=session_a,
                        run_id=9102,
                        variant="resume",
                        used=True,
                        origin="human",
                        total_tokens=40,
                        at=T0 + timedelta(minutes=5),
                    ),
                ]
            )

        async with session_scope() as session:
            reader = SqlContextReader(session)
            aggregate = await reader.session(PROBE_AGENT_ID, session_a)
            missing = await reader.session(PROBE_AGENT_ID, "no-such-session")
            prompts = await reader.context_prompts(PROBE_AGENT_ID, session_a)
            tool_counts = await reader.tool_counts(PROBE_AGENT_ID, ["turn-run-9101"])

        assert aggregate is not None
        assert missing is None
        assert len(prompts) == 3  # 2 轮 3 行（续用轮有两行）
        turns: list[dict[str, Any]] = turn_items(prompts, {}, tool_counts)
        # 最近一轮在前
        assert [turn["run_id"] for turn in turns] == [9102, 9101]
        assert turns[0]["used"]["variant"] == "resume"
        assert turns[0]["unused_full"] == 1
        assert turns[1]["unused_full"] == 0

        # `turns_total` 是轮数，不是 prompt 行数（续用轮两行只算一轮）
        described = await admin_context_routes.get_context_session(
            PROBE_AGENT_ID, session_a, _principal()
        )
        assert described["data"]["turns_total"] == 2
        assert len(described["data"]["turns"]) == 2
    finally:
        async with session_scope() as session:
            await session.execute(
                text(
                    "delete from audit_log where subject_id = :sid and action like "
                    "'admin.context.%'"
                ),
                {"sid": str(PROBE_AGENT_ID)},
            )
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_sessions_cursor_pagination_does_not_repeat(db: None) -> None:
    session_a, session_b = _sid(), _sid()
    try:
        async with session_scope() as session:
            session.add_all(
                [
                    _prompt_row(
                        context_session_id=session_a,
                        run_id=9201,
                        variant="full",
                        used=True,
                        origin="scheduler",
                        total_tokens=1,
                        at=T0,
                    ),
                    _prompt_row(
                        context_session_id=session_b,
                        run_id=9202,
                        variant="full",
                        used=True,
                        origin="scheduler",
                        total_tokens=2,
                        at=T0 + timedelta(minutes=1),
                    ),
                    _prompt_row(
                        context_session_id=None,
                        run_id=9203,
                        variant="full",
                        used=True,
                        origin="scheduler",
                        total_tokens=3,
                        at=T0 + timedelta(minutes=2),
                    ),
                ]
            )

        async with session_scope() as session:
            reader = SqlContextReader(session)
            # 默认：老数据不参与分页
            default_rows, default_more, default_total = await reader.sessions(
                PROBE_AGENT_ID, limit=2
            )
            first, has_more, total = await reader.sessions(
                PROBE_AGENT_ID, limit=2, include_ungrouped=True
            )
            assert default_total == 2
            assert default_more is False
            assert len(default_rows) == 2
            assert all(row["context_session_id"] is not None for row in default_rows)

            assert total == 3
            assert has_more is True
            cursor = decode_session_cursor(
                encode_session_cursor(first[-1]["last_at"], first[-1]["context_session_id"])
            )
            second, has_more_2, _ = await reader.sessions(
                PROBE_AGENT_ID, cursor=cursor, limit=2, include_ungrouped=True
            )

        assert has_more_2 is False
        first_keys = {row["context_session_id"] for row in first}
        second_keys = {row["context_session_id"] for row in second}
        assert first_keys.isdisjoint(second_keys)
        assert len(first) + len(second) == 3
    finally:
        await _cleanup()


# ---------------------------------------------------------------- 路由层（直接调函数，真库）


def _principal() -> AdminPrincipal:
    user = AdminUser(
        id="u-probe",
        username="analyst",
        display_name=None,
        role="analyst",
        status=AdminStatus.ACTIVE,
        failed_attempts=0,
        locked_until=None,
        must_change_password=False,
        last_login_at=None,
        password_hash="x",
    )
    permissions: tuple[str, ...] = ("agent:prompt:read",)
    return AdminPrincipal(
        user=user,
        role=AdminRole("analyst", None, permissions),
        session_id="s-probe",
        permissions=permissions,
    )


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_session_list_route_envelope_and_audit(db: None) -> None:
    session_a = _sid()
    try:
        async with session_scope() as session:
            session.add_all(
                [
                    _prompt_row(
                        context_session_id=session_a,
                        run_id=9301,
                        variant="full",
                        used=True,
                        origin="scheduler",
                        total_tokens=10,
                        at=T0,
                    ),
                    # 老数据（无 CLI 会话 id）默认不进列表，只在显式要求时出现
                    _prompt_row(
                        context_session_id=None,
                        run_id=9302,
                        variant="full",
                        used=True,
                        origin="human",
                        total_tokens=5,
                        at=T0 + timedelta(minutes=1),
                    ),
                ]
            )

        fact = await admin_context_routes.list_context_sessions(
            PROBE_AGENT_ID,
            _principal(),
            None,
            None,
            None,
            None,
            None,
            10,
        )

        data = fact["data"]
        assert data["total"] == 1
        assert data["has_more"] is False
        assert data["next_cursor"] is None
        assert data["items"][0]["context_session_id"] == session_a
        assert data["items"][0]["turns"] == 1

        # 显式 include_ungrouped=true 才把老分组加回来（排查历史用）。
        with_ungrouped = await admin_context_routes.list_context_sessions(
            PROBE_AGENT_ID,
            _principal(),
            None,
            None,
            None,
            None,
            None,
            10,
            True,
        )
        assert with_ungrouped["data"]["total"] == 2
        assert {item["session_key"] for item in with_ungrouped["data"]["items"]} == {
            session_a,
            UNGROUPED_KEY,
        }

        # 列表不写审计（翻页会刷噪音，且响应里没有正文）。
        async with session_scope() as session:
            listed = (
                await session.execute(
                    text(
                        "select count(*) from audit_log where action like "
                        "'admin.context.%' and subject_id = :sid"
                    ),
                    {"sid": str(PROBE_AGENT_ID)},
                )
            ).scalar_one()
        assert listed == 0

        # 打开具体会话才记审计。
        await admin_context_routes.get_context_session(PROBE_AGENT_ID, session_a, _principal())
        async with session_scope() as session:
            audited = (
                await session.execute(
                    text(
                        "select count(*) from audit_log where action = "
                        "'admin.context.session.read' and subject_id = :sid"
                    ),
                    {"sid": str(PROBE_AGENT_ID)},
                )
            ).scalar_one()
        assert audited >= 1
    finally:
        async with session_scope() as session:
            await session.execute(
                text(
                    "delete from audit_log where subject_id = :sid and action like "
                    "'admin.context.%'"
                ),
                {"sid": str(PROBE_AGENT_ID)},
            )
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_session_detail_route_404_and_bad_include(db: None) -> None:
    with pytest.raises(NotFound):
        await admin_context_routes.get_context_session(
            PROBE_AGENT_ID, "no-such-session", _principal()
        )

    # 老分组已下线：深链给 404 并带机器可读原因，不返回一堆混在一起的历史轮次。
    with pytest.raises(NotFound) as retired:
        await admin_context_routes.get_context_session(PROBE_AGENT_ID, UNGROUPED_KEY, _principal())
    assert retired.value.message == "老分组已不再展示"
    assert retired.value.detail["reason"] == "ungrouped_retired"

    with pytest.raises(InvalidArgument):
        await admin_context_routes.get_run_context(1, _principal(), include="tools")

    with pytest.raises(InvalidArgument):
        await admin_context_routes.list_context_sessions(
            PROBE_AGENT_ID,
            _principal(),
            "2026-11-26T02:00:00+08:00",
            "2026-11-26T01:00:00+08:00",
            None,
            None,
            None,
            10,
        )


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_events_route_truncates_by_default_and_include_clamps_page(
    db: None,
) -> None:
    """事件流默认截断正文；`include=content` 给全文时每页只放 20 条。"""
    run_id = 9401
    long_result = "x" * 1000
    try:
        async with session_scope() as session:
            session.add(
                _prompt_row(
                    context_session_id=_sid(),
                    run_id=run_id,
                    variant="full",
                    used=True,
                    origin="human",
                    total_tokens=10,
                    at=T0,
                )
            )
            conversation = AgentConversation(
                agent_id=PROBE_AGENT_ID,
                title="probe",
                last_sequence=3,
                cli_sessions={},
            )
            session.add(conversation)
            await session.flush()
            for sequence, kind, payload in (
                (1, "tool_call", {"call_id": "c1", "name": "quote", "status": "ok"}),
                (
                    2,
                    "tool_result",
                    {"call_id": "c1", "status": "ok", "content": long_result},
                ),
                (3, "text", {"content": "done"}),
            ):
                session.add(
                    AgentConversationEvent(
                        conversation_id=conversation.id,
                        batch_id=f"turn-run-{run_id}",
                        sequence=sequence,
                        kind=kind,
                        payload=payload,
                        source_event_id=f"probe:{run_id}:{sequence}",
                    )
                )

        preview = await admin_context_routes.list_run_events(run_id, _principal())
        items = preview["data"]["items"]
        assert [item["kind"] for item in items] == ["tool_call", "tool_result", "text"]
        result_item = items[1]
        assert result_item["chars"] == 1000
        assert len(result_item["content"]) == 600
        assert result_item["content_truncated"] is True

        full = await admin_context_routes.list_run_events(
            run_id, _principal(), None, None, 50, "content"
        )
        assert full["data"]["limit"] == 20  # include=content 时页面收紧
        assert full["data"]["items"][1]["content"] == long_result

        with pytest.raises(InvalidArgument):
            await admin_context_routes.list_run_events(run_id, _principal(), "unknown-kind")
    finally:
        async with session_scope() as session:
            await session.execute(
                text(
                    "delete from audit_log where subject_id = :sid and action like "
                    "'admin.context.%'"
                ),
                {"sid": str(PROBE_AGENT_ID)},
            )
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_measured_usage_deduplicates_prompt_variants_and_retries(db: None) -> None:
    from sqlalchemy import delete

    from app.shared.events.infrastructure.models import RunRecord

    sid = _sid()
    run_ids = []
    try:
        async with session_scope() as session:
            runs = [
                RunRecord(
                    agent_id=PROBE_AGENT_ID,
                    session_id=f"usage-{sid}-{i}",
                    token_measured=i == 0,
                    token_input=300,
                    token_output=10,
                    token_cache_read=80,
                    token_cache_write=20,
                )
                for i in range(2)
            ]
            session.add_all(runs)
            await session.flush()
            run_ids = [run.id for run in runs]
            for run_id in run_ids:
                for attempt, variant, used in [
                    (0, "full", False),
                    (0, "resume", True),
                    (1, "resume", True),
                ]:
                    row = _prompt_row(
                        context_session_id=sid,
                        run_id=run_id,
                        variant=variant,
                        used=used,
                        origin="scheduler",
                        total_tokens=999999,
                        at=T0,
                    )
                    row.attempt = attempt
                    session.add(row)
        async with session_scope() as session:
            aggregate = await SqlContextReader(session).session(PROBE_AGENT_ID, sid)
            usage = session_item(aggregate)["usage"]
            assert usage["measured_runs"] == 1
            assert usage["input"] == 300
            assert isinstance(usage["input"], int)
            assert usage["output"] == 10
            assert usage["cache_read"] == 80
            assert usage["cache_write"] == 20
    finally:
        await _cleanup()
        if run_ids:
            async with session_scope() as session:
                await session.execute(delete(RunRecord).where(RunRecord.id.in_(run_ids)))
