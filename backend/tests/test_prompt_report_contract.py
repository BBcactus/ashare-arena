"""prompt 上报 / 自建触发事件的**请求形状契约**（item 221 收尾）。

2026-11 真机日志：listener 每轮 `POST /api/v1/agent/prompts` 都 422，
`run_prompt` 一行没落。根因是 `backend/app/agent/api/routes.py` 里
`PromptReportBody` 混进了 `SelfTriggerBody` 的 `subject_id` / `payload` / `reason`
（插入时把 `SelfTriggerBody` 的尾巴切断了），而 `subject_id` 是必填——listener 的
body 里没有它，必然 422。

这里**不复用手抄 body**：上报 body 由 listener 侧真实构造
（`build_prompt_report_base` + `section_spans`）拼出来，再走真实 HTTP 路由。
手抄的副本会和真实形状漂移，上一版就是这么漏过去的。
"""
from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from typing import ClassVar

import pytest
from starlette.testclient import TestClient

from app.agent.api import routes as agent_routes
from app.agent.listener import daemon as daemon_module
from app.agent.listener.prompt import PromptSection, WakeContext, section_spans
from app.identity.api.deps import require_agent
from app.main import app

PROMPTS_URL = "/api/v1/agent/prompts"
SELF_TRIGGER_URL = "/api/v1/events/self-trigger"
AGENT_ID = 7

#: 契约钉死：两个模型的字段集合。任何字段被「粘」到另一个模型上都直接红。
PROMPT_REPORT_FIELDS = {
    "run_id",
    "session_id",
    "batch_id",
    "variant",
    "attempt",
    "used",
    "transport",
    "cli",
    "listener_version",
    "origin",
    "access",
    "trigger_event_id",
    "content",
    "sections",
    "session",
    "reported_at",
    # item 227：静态段通道（可空，老 listener 不传）
    "system_channel",
    "system_chars",
    # item 243 S1b：本轮实际使用的 CLI 会话 id（可空，没有会话/老 listener 不传）
    "context_session_id",
}
SELF_TRIGGER_FIELDS = {
    "subject_type",
    "subject_id",
    "payload",
    "reason",
    # room 群聊定向自触发（room.mention）
    "room_id",
    "content",
}


def test_models_do_not_leak_fields_into_each_other() -> None:
    assert set(agent_routes.PromptReportBody.model_fields) == PROMPT_REPORT_FIELDS
    assert set(agent_routes.SelfTriggerBody.model_fields) == SELF_TRIGGER_FIELDS


class _FakeSession:
    def __init__(self) -> None:
        self.commits = 0

    async def commit(self) -> None:
        self.commits += 1


class _FakePromptStore:
    """内存版 `SqlPromptStore`：只记「插入了几行」。"""

    def __init__(self) -> None:
        self.rows: list[object] = []

    async def insert_if_absent(self, snapshot: object) -> tuple[int, bool]:
        self.rows.append(snapshot)
        return len(self.rows), True


class _FakeCreateSelfTrigger:
    """记录路由透传给用例的字段（`subject_id` 丢了会在这里暴露）。"""

    def __init__(self, store: object) -> None:
        self.store = store

    async def execute(self, **kwargs: object) -> dict:
        _FakeCreateSelfTrigger.received = kwargs
        return {"event_id": 1, "event_type": "agent.self_trigger"}

    received: ClassVar[dict] = {}


@asynccontextmanager
async def _scope(session: _FakeSession):
    yield session


@contextmanager
def _client(monkeypatch: pytest.MonkeyPatch, session: _FakeSession):
    monkeypatch.setattr(agent_routes, "session_scope", lambda: _scope(session))
    app.dependency_overrides[require_agent] = lambda: SimpleNamespace(
        agent=SimpleNamespace(id=AGENT_ID)
    )
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(require_agent, None)


def _wake_context() -> WakeContext:
    return WakeContext(
        agent_id=AGENT_ID,
        agent_name="研报机",
        session_id="wake:1234",
        origin="rule:limit_up",
        access="held",
        event_type="market.limit_up_pool",
        event_payload={"event_id": 98765},
        mandate={"max_position_pct": 0.2},
        max_held_orders_per_day=5,
        now_text="2026-11-25 09:40 (Asia/Shanghai)",
    )


def _listener_report_body(variant: str = "full") -> dict:
    """照 `daemon.py:_report_prompts` 的真实拼法：base + 变体相关字段。

    base 直接调 `build_prompt_report_base`（生产同一份构造），变体半边照抄
    `backend/app/agent/listener/daemon.py:878-893` 的 `payload` 组装。
    """
    base = daemon_module.build_prompt_report_base(
        run_id=1075,
        session_id="wake:1234",
        batch_id="turn-run-12",
        attempt=0,
        ctx=_wake_context(),
        transport="acp",
        cli="claude",
        session_info={"reuse_hit": False},
    )
    content = "## 一、你是谁\n\n你是 **研报机**（agent #7）。\n"
    sections = [PromptSection("who", "## 一、你是谁", "agent.me", content[:10])]
    return {
        **base,
        "variant": variant,
        "used": variant == "resume",
        "content": content,
        "sections": section_spans(sections, content),
        # 新 listener 一定带这两个（item 227）；老 listener 不带也要能过，见下条用例
        "system_channel": "acp_session_new",
        "system_chars": 10,
    }


def test_listener_report_body_is_accepted_and_persists(monkeypatch: pytest.MonkeyPatch) -> None:
    """listener 真实 body → 200 且落库一行（回归：曾经整条 422）。"""
    store = _FakePromptStore()
    session = _FakeSession()
    monkeypatch.setattr(agent_routes, "SqlPromptStore", lambda _session: store)

    with _client(monkeypatch, session) as client:
        response = client.post(PROMPTS_URL, json=_listener_report_body("full"))

    assert response.status_code == 200, response.text
    fact = response.json()["data"]["fact"]
    assert fact["created"] is True
    assert fact["content_chars"] > 0
    assert len(store.rows) == 1
    snapshot = store.rows[0]
    assert snapshot.agent_id == AGENT_ID
    assert snapshot.session_id == "wake:1234"
    assert snapshot.variant == "full"
    assert snapshot.trigger_event_id == 98765
    assert snapshot.system_channel == "acp_session_new"
    assert snapshot.system_chars == 10


def test_old_listener_body_without_channel_still_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """老 listener（升级前）不带 `system_channel` / `system_chars`：200 且落 NULL。

    两个字段是**可空**的：发布顺序不归我们控制，加字段不能让老客户端 422。
    落 NULL 而不是默认 `inline`——历史行的真值我们并不知道。
    """
    store = _FakePromptStore()
    session = _FakeSession()
    monkeypatch.setattr(agent_routes, "SqlPromptStore", lambda _session: store)
    body = _listener_report_body("full")
    body.pop("system_channel")
    body.pop("system_chars")

    with _client(monkeypatch, session) as client:
        response = client.post(PROMPTS_URL, json=body)

    assert response.status_code == 200, response.text
    snapshot = store.rows[0]
    assert snapshot.system_channel is None
    assert snapshot.system_chars is None


def test_unknown_channel_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """通道是闭集：拼错的通道名 422，别让 `inlne` 这种脏值悄悄进审计表。"""
    store = _FakePromptStore()
    session = _FakeSession()
    monkeypatch.setattr(agent_routes, "SqlPromptStore", lambda _session: store)
    body = {**_listener_report_body("full"), "system_channel": "inlne"}

    with _client(monkeypatch, session) as client:
        response = client.post(PROMPTS_URL, json=body)

    assert response.status_code == 422
    assert store.rows == []


def test_self_trigger_accepts_documented_body(monkeypatch: pytest.MonkeyPatch) -> None:
    """`{subject_type, subject_id, payload, reason}` 四个字段都能过校验并透传用例。"""
    session = _FakeSession()
    monkeypatch.setattr(agent_routes, "CreateSelfTrigger", _FakeCreateSelfTrigger)

    async def _no_audit(_session: object, _record: object) -> None:
        return None

    # 审计是旁路：契约用例只验请求形状，不落 `audit_log`（真库由别的用例覆盖）。
    monkeypatch.setattr(agent_routes, "audit_record", _no_audit)

    body = {
        "subject_type": "stock",
        "subject_id": "600519",
        "payload": {"note": "涨停打开"},
        "reason": "盯盘发现",
    }
    with _client(monkeypatch, session) as client:
        response = client.post(SELF_TRIGGER_URL, json=body)

    assert response.status_code == 200, response.text
    assert response.json()["data"]["fact"]["event_id"] == 1
    received = _FakeCreateSelfTrigger.received
    assert received["subject_type"] == "stock"
    assert received["subject_id"] == "600519"
    assert received["payload"] == {"note": "涨停打开"}
    assert received["reason"] == "盯盘发现"
    assert session.commits == 1


def test_self_trigger_still_requires_subject_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """`subject_id` 是必填：漏了就 422，不许静默放行。"""
    session = _FakeSession()
    with _client(monkeypatch, session) as client:
        response = client.post(SELF_TRIGGER_URL, json={"subject_type": "stock"})

    assert response.status_code == 422
    assert session.commits == 0
