"""`/agent/session/rotate` 会话线解析回归（item #531）。

背景：`_session_line_from_request` 曾直接读 `run.prompt_claim`，而
`SqlEventStore.get_run_by_session` 返回的是领域 `RunRecord`（只有 `room_id`，
没有 deferred 的数据库列 `prompt_claim`），于是带 `X-Arena-Session` 且对应 run
存在的每次 `session_rotate` 都 500 AttributeError。

这里走真实路由 + ASGI（身份与会话/仓储用假对象），钉住：

- 群聊 run 的 `room_id` → 只写 `acp:claude:room:<id>`，默认线不动；
- 默认线 run / 无头 / 未知或他人 run / 非法 room_id → 回默认线；
- 成功走统一 `{fact,gap,evidence,as_of}` envelope，不存在的记录是 `applied:false` 而不是 500。
"""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.agent.api import routes
from app.agent.application.acp_sessions import (
    decode_rotate_intent,
    decode_session,
    rotate_intent_key,
)
from app.agent.listener.acp.session_reuse import (
    SessionRecord,
    encode_record,
    workdir_key,
)
from app.identity.api.deps import require_agent
from app.identity.domain.models import AgentEngine
from app.shared.events.domain.models import RunRecord
from tests.test_acp_sessions import FakeConversations, record

AGENT_ID = uuid4()
OTHER_AGENT_ID = uuid4()
DEFAULT_KEY = (AGENT_ID, "acp:claude")
ROOM_KEY = (AGENT_ID, "acp:claude:room:12")
BODY = {"reason": "话题换了", "request_id": "req-1"}


def _identity(agent_id=AGENT_ID):
    return SimpleNamespace(
        agent=SimpleNamespace(id=agent_id, engine=AgentEngine.CLAUDE),
        principal=SimpleNamespace(id=uuid4()),
    )


def _run(*, session_id: str = "wake:10", agent_id=AGENT_ID, room_id: int | None = 12) -> RunRecord:
    return RunRecord(
        id=10,
        agent_id=agent_id,
        session_id=session_id,
        state="running",
        outcome=None,
        token_used=0,
        started_at=datetime.now(tz=UTC),
        ended_at=None,
        room_id=room_id,
    )


@contextlib.asynccontextmanager
async def _fake_scope():
    class _Session:
        async def commit(self) -> None:
            return None

    yield _Session()


def _client(monkeypatch, conversations, runs, audits):
    class FakeStore:
        def __init__(self, session):
            self.session = session

        async def get_run_by_session(self, session_id: str):
            return runs.get(session_id)

    async def fake_audit(session, entry):
        audits.append(entry)

    monkeypatch.setattr(routes, "session_scope", _fake_scope)
    monkeypatch.setattr(routes, "SqlEventStore", FakeStore)
    monkeypatch.setattr(routes, "SqlConversationRepository", lambda session: conversations)
    monkeypatch.setattr(routes, "audit_record", fake_audit)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[require_agent] = lambda: _identity()
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def _post(monkeypatch, conversations, runs, *, headers=None):
    audits: list = []
    async with _client(monkeypatch, conversations, runs, audits) as client:
        response = await client.post(
            "/api/v1/agent/session/rotate",
            json=BODY,
            headers=headers or {},
        )
    return response, audits


@pytest.mark.asyncio
async def test_room_run_with_session_header_rotates_room_line(monkeypatch) -> None:
    conversations = FakeConversations()
    conversations.sessions[ROOM_KEY] = record("sess-room", turns=2)
    conversations.sessions[DEFAULT_KEY] = record("sess-dm", turns=2)

    response, audits = await _post(
        monkeypatch,
        conversations,
        {"wake:10": _run(room_id=12)},
        headers={"X-Arena-Session": "  wake:10  "},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["code"] == 0
    data = body["data"]
    assert data["gap"] is None
    fact = data["fact"]
    assert fact["applied"] is True
    assert fact["line"] == "room:12"
    assert fact["session_id"] == "sess-room"

    room = decode_session(conversations.sessions[ROOM_KEY])
    assert room is not None and room["rotate_requested_at"] > 0
    assert room["rotate_reason"] == "话题换了"
    assert room["rotate_request_id"] == "req-1"
    # 默认线（私聊）记录不能被房间轮的请求污染
    dm = decode_session(conversations.sessions[DEFAULT_KEY])
    assert dm is not None and dm["rotate_requested_at"] == 0
    assert audits and audits[0].action == "chat.session_rotate"
    assert audits[0].result == "success"


@pytest.mark.parametrize(
    ("headers", "room_id"),
    [
        ({}, 12),  # 不带 X-Arena-Session → 默认线
        ({"X-Arena-Session": "wake:10"}, None),  # 私聊 / 交易 / 后台 run
        ({"X-Arena-Session": "   "}, 12),  # 只有空白
    ],
)
@pytest.mark.asyncio
async def test_default_line_when_no_room_or_no_header(monkeypatch, headers, room_id) -> None:
    conversations = FakeConversations()
    conversations.sessions[DEFAULT_KEY] = record("sess-dm", turns=2)
    conversations.sessions[ROOM_KEY] = record("sess-room", turns=2)

    response, _audits = await _post(
        monkeypatch,
        conversations,
        {"wake:10": _run(room_id=room_id)},
        headers=headers,
    )

    assert response.status_code == 200, response.text
    fact = response.json()["data"]["fact"]
    assert fact["applied"] is True
    assert fact["line"] == ""
    assert fact["session_id"] == "sess-dm"
    dm = decode_session(conversations.sessions[DEFAULT_KEY])
    assert dm is not None and dm["rotate_requested_at"] > 0
    room = decode_session(conversations.sessions[ROOM_KEY])
    assert room is not None and room["rotate_requested_at"] == 0


@pytest.mark.parametrize(
    "runs",
    [
        {},  # 头里的 session_id 查不到 run
        {"wake:10": _run(agent_id=OTHER_AGENT_ID, room_id=12)},  # 别人的 run
    ],
)
@pytest.mark.asyncio
async def test_unknown_or_foreign_run_falls_back_to_default_line(monkeypatch, runs) -> None:
    conversations = FakeConversations()
    conversations.sessions[DEFAULT_KEY] = record("sess-dm", turns=2)
    conversations.sessions[ROOM_KEY] = record("sess-room", turns=2)

    response, _audits = await _post(
        monkeypatch,
        conversations,
        runs,
        headers={"X-Arena-Session": "wake:10"},
    )

    assert response.status_code == 200, response.text
    fact = response.json()["data"]["fact"]
    assert fact["applied"] is True
    assert fact["line"] == ""
    assert fact["session_id"] == "sess-dm"
    room = decode_session(conversations.sessions[ROOM_KEY])
    assert room is not None and room["rotate_requested_at"] == 0


@pytest.mark.parametrize("room_id", [0, -3])
@pytest.mark.asyncio
async def test_invalid_room_id_falls_back_to_default_line(monkeypatch, room_id) -> None:
    """脏 room_id 不能拼出 `room:0` 让服务端整条拒绝；按默认线处理。"""
    conversations = FakeConversations()
    conversations.sessions[DEFAULT_KEY] = record("sess-dm", turns=2)

    response, _audits = await _post(
        monkeypatch,
        conversations,
        {"wake:10": _run(room_id=room_id)},
        headers={"X-Arena-Session": "wake:10"},
    )

    assert response.status_code == 200, response.text
    fact = response.json()["data"]["fact"]
    assert fact["applied"] is True
    assert fact["line"] == ""


@pytest.mark.asyncio
async def test_room_run_without_record_is_rejected_fact_not_500(monkeypatch) -> None:
    conversations = FakeConversations()

    response, audits = await _post(
        monkeypatch,
        conversations,
        {"wake:10": _run(room_id=12)},
        headers={"X-Arena-Session": "wake:10"},
    )

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["gap"] is None
    fact = data["fact"]
    assert fact["applied"] is False
    assert "没有可轮换" in fact["reason"]
    assert audits and audits[0].result == "rejected"


@pytest.mark.asyncio
async def test_room_run_respects_acp_reuse_disabled(monkeypatch) -> None:
    conversations = FakeConversations()
    conversations.reuse = False
    conversations.sessions[ROOM_KEY] = record("sess-room", turns=2)

    response, _audits = await _post(
        monkeypatch,
        conversations,
        {"wake:10": _run(room_id=12)},
        headers={"X-Arena-Session": "wake:10"},
    )

    assert response.status_code == 200, response.text
    fact = response.json()["data"]["fact"]
    assert fact["applied"] is False
    assert "复用已关闭" in fact["reason"]


def _near_cap_record(session_id: str, length: int) -> str:
    kwargs = {
        "session_id": session_id,
        "workdir": workdir_key("/tmp/agent-7"),
        "ended_at": 1_800_000_000.0,
        "stop_reason": "end_turn",
        "turns": 4,
        "rebuild_key": "rk:turn-1",
    }
    raw = encode_record(SessionRecord(**kwargs))  # type: ignore[arg-type]
    delta = length - len(raw)
    assert delta >= 0
    out = encode_record(
        SessionRecord(**{**kwargs, "rebuild_key": "rk:turn-1" + "x" * delta})  # type: ignore[arg-type]
    )
    assert len(out) == length
    return out


@pytest.mark.asyncio
async def test_room_rotate_near_200_char_record_applies_without_touching_record(
    monkeypatch,
) -> None:
    """item 534：房间线 198 字符记录经真实路由也能登记轮换，记录原样、默认线不动。"""
    conversations = FakeConversations()
    room_raw = _near_cap_record("sess-room", 198)
    dm_raw = _near_cap_record("sess-dm", 197)
    conversations.sessions[ROOM_KEY] = room_raw
    conversations.sessions[DEFAULT_KEY] = dm_raw

    response, audits = await _post(
        monkeypatch,
        conversations,
        {"wake:10": _run(room_id=12)},
        headers={"X-Arena-Session": "wake:10"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["code"] == 0
    fact = body["data"]["fact"]
    assert fact["applied"] is True and fact["line"] == "room:12"
    assert fact["session_id"] == "sess-room"
    assert fact["rotate_reason"] == "话题换了"
    assert conversations.sessions[ROOM_KEY] == room_raw
    assert conversations.sessions[DEFAULT_KEY] == dm_raw
    assert (AGENT_ID, rotate_intent_key("claude")) not in conversations.sessions
    intent = decode_rotate_intent(
        conversations.sessions[(AGENT_ID, rotate_intent_key("claude", "room:12"))]
    )
    assert intent is not None
    assert intent["rotate_reason"] == "话题换了"
    assert intent["rotate_request_id"] == "req-1"
    assert audits and audits[0].action == "chat.session_rotate"
    assert audits[0].result == "success"
