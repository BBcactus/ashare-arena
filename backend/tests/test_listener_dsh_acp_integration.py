"""DSH 官方 ACP 真实 Listener 链路（隔离库 + 可控假 DSH stdio ACP）。

这里验证的是**真实 `Listener._run_session`**：认领 wake → `select_transport` 选中官方
`dsh --profile acp` → 子进程 NDJSON ACP 握手/建会话/发 prompt → usage_update 或缺失 →
`wake_done` 落 `run_record` → `admin_agent_runs` 服务端映射。假 DSH 是受控 fixture，
**不是真实 DSH**；它只复刻官方 DSH 公开 ACP 形状（initialize 空 authMethods、session/new
带模型/推理强度选项、prompt 只回 stopReason，usage_update 仅 used/size）。
"""

from __future__ import annotations

import os
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.api import admin_agent_routes
from app.agent.api import routes as agent_routes
from app.agent.listener import daemon as listener_mod
from app.agent.listener.prompt import EventDelta, WakeContext
from app.identity.api.deps import require_agent, require_user
from app.identity.domain.models import AgentEngine, AgentStatus
from app.main import app
from app.shared.events.api import routes as event_routes
from app.shared.events.api import subscription_routes
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.models import NewEvent
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import get_engine
from tests.identity_fixtures import user_uuid

_FAKE_DSH = r"""
import json, os, sys

mode = os.environ.get("ARENA_FAKE_DSH_MODE", "usage")
calls_path = os.environ.get("ARENA_FAKE_DSH_CALLS")


def log_call(name):
    if calls_path:
        with open(calls_path, "a", encoding="utf-8") as fh:
            fh.write(name + "\n")


def send(obj):
    print(json.dumps(obj), flush=True)


configs = [
    {"id": "model", "name": "模型", "type": "select", "currentValue": '["deepseek-official","deepseek-v4-flash"]',
     "options": [{"value": '["deepseek-official","deepseek-v4-flash"]', "name": "DeepSeek V4 Flash"}]},
    {"id": "reasoning_effort", "name": "推理强度", "type": "select", "currentValue": "",
     "options": [{"value": "", "name": "默认"}, {"value": "high", "name": "高"}]},
]
sid = ""
for raw in sys.stdin:
    msg = json.loads(raw)
    method = msg.get("method")
    mid = msg.get("id")
    if method:
        log_call(method)
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": 1, "authMethods": [],
            "agentCapabilities": {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}}},
            "agentInfo": {"name": "deepseek-harness-acp"},
        }})
    elif method in ("session/new", "session/resume"):
        sid = msg["params"].get("sessionId") or "sess-fake-dsh"
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": sid, "configOptions": configs}})
    elif method == "session/set_config_option":
        p = msg["params"]
        for c in configs:
            if c["id"] == p["configId"]:
                assert p["value"] in [o["value"] for o in c["options"]]
                c["currentValue"] = p["value"]
        send({"jsonrpc": "2.0", "id": mid, "result": {"configOptions": configs}})
    elif method == "session/prompt":
        if mode == "quota":
            # provider 已收到 session/prompt 后报额度不足：无回答、无 usage_update
            send({"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32000, "message": "Insufficient Balance: quota exceeded",
            }})
            continue
        if mode == "usage":
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "usage_update", "used": 4321, "size": 131072},
            }})
        elif mode == "half_usage":
            # 半缺上下文窗口：官方契约缺失，不应把未知写成 0
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "usage_update", "used": 4321},
            }})
        send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid,
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "ok"}},
        }})
        send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
    elif method == "session/cancel":
        send({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}})
"""


def _wrapper(tmp_path: Path) -> Path:
    """把假 DSH 包装成可执行入口（Windows .cmd / POSIX shell）。"""
    script = tmp_path / "fake_dsh_acp.py"
    script.write_text(_FAKE_DSH, encoding="utf-8")
    if os.name == "nt":
        wrapper = tmp_path / "dsh.cmd"
        wrapper.write_text(
            f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8"
        )
    else:
        wrapper = tmp_path / "dsh"
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8"
        )
        wrapper.chmod(0o755)
    return wrapper


def _fact(payload: dict[str, Any]) -> dict[str, Any]:
    return payload.get("data", payload)


@asynccontextmanager
async def _dsh_listener_env(
    api_client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, acp_command: str
):
    """隔离事务 + 真实 API/DB 绑定；yield 认领后的 item 与查询句柄。"""
    tag = f"dsh-listener-{uuid4().hex}"
    owner = SimpleNamespace(user=SimpleNamespace(id=user_uuid(501)), username=tag)
    async with get_engine().connect() as conn:
        transaction = await conn.begin()
        session = AsyncSession(
            bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False
        )

        @asynccontextmanager
        async def scope():
            yield session

        for module in (
            subscription_routes,
            event_routes,
            agent_routes,
            admin_agent_routes,
        ):
            monkeypatch.setattr(module, "session_scope", scope)
        monkeypatch.setitem(app.dependency_overrides, require_user, lambda: owner)
        monkeypatch.setenv("ARENA_MEMORY_SYNC", "0")
        try:
            principal = await session.scalar(text(
                "INSERT INTO principal (kind, display_name) VALUES ('agent', :tag) RETURNING id"
            ), {"tag": tag})
            agent = await session.scalar(text(
                "INSERT INTO agent (principal_id, name, role, memory_namespace, owner_user_id, status) "
                "VALUES (:pid, :tag, '', :tag, :owner, 'active') RETURNING id"
            ), {"pid": principal, "tag": tag, "owner": owner.user.id})
            identity = SimpleNamespace(
                agent=SimpleNamespace(id=agent, status=AgentStatus.ACTIVE, engine=AgentEngine.DSH)
            )
            monkeypatch.setitem(app.dependency_overrides, require_agent, lambda: identity)
            saved = await api_client.put(
                f"/api/v1/my/agents/{agent}/subscription/types/market.limit_up",
                json={"subscribed": True, "cooldown_seconds": None},
            )
            assert saved.status_code == 200, saved.text
            await session.execute(text(
                "INSERT INTO bridge_channel(agent_id, kind, capabilities) "
                """VALUES (:agent, 'listener', '["turn_stream","token_usage","acp_context_usage"]'::jsonb)"""
            ), {"agent": agent})

            now = datetime.now(UTC) - timedelta(minutes=2)
            publisher = PublishEvent(SqlEventStore(session), wake_cooldowns={})
            published = await publisher.execute(NewEvent(
                type="market.limit_up", subject_type="stock", subject_id=f"{tag}-1",
                dedupe_key=f"{tag}-1", as_of=now,
                payload={"target_agent_id": str(agent), "code": "600000"},
            ), now=now)
            assert published.woken_agents == [agent]
            response = await api_client.post(
                "/api/v1/wakes/claim", params={"agent_id": str(agent), "limit": 1}
            )
            assert response.status_code == 200, response.text
            items = _fact(response.json())["items"]
            assert len(items) == 1, items
            item = items[0]
            assert item.get("event_receipts") is not True

            listener = listener_mod.Listener(listener_mod.ListenerConfig(
                agent_id=str(agent), cli="dsh", workdir=tmp_path,
                transport="auto", acp_command=acp_command, base_url="http://test",
                api_key="", skill_sync=False, auto_update=False, use_sse=False,
                run_timeout=20,
            ))
            listener.client._http = api_client

            async def fake_context(_item):
                ctx = WakeContext(
                    agent_id=agent,
                    agent_name=tag,
                    session_id=_item["session_id"],
                    origin=_item.get("origin", "rule"),
                    access=_item.get("access", "held"),
                    event_type=_item.get("event_type", "market.limit_up"),
                    event_payload=_item.get("event_payload") or {},
                    event_receipts=False,
                    mandate={},
                )
                return ctx, EventDelta(window=1, new=1, since_last_wake=True), "rk:fake-dsh"

            monkeypatch.setattr(listener, "_context", fake_context)

            async def admin_run(run_id: int | None = None) -> dict[str, Any]:
                fact = _fact(await admin_agent_routes.admin_agent_runs(  # type: ignore[arg-type]
                    None, agent, page=1, page_size=20
                ))
                items_out = fact["items"]
                if run_id is not None:
                    return next(r for r in items_out if r["id"] == run_id)
                return items_out[-1]

            async def run_row(run_id: int):
                return (await session.execute(text(
                    "SELECT state, outcome, failure_reason, token_used, token_billed, "
                    "token_measured, usage_source, token_input, token_output, "
                    "token_cache_read, token_cache_write, context_used, context_size, "
                    "context_source, context_updated_at FROM run_record WHERE id=:id"
                ), {"id": run_id})).one()

            async def wake_row():
                return (await session.execute(text(
                    "SELECT status, attempts, item_receipts FROM wake_queue "
                    "WHERE agent_id=:agent ORDER BY id DESC LIMIT 1"
                ), {"agent": agent})).one()

            async def publish_and_claim(suffix: str) -> dict[str, Any]:
                """同事务再发一条行情事件并认领，用于跨轮次验证会话映射保留。"""
                now2 = datetime.now(UTC) - timedelta(minutes=1)
                pub = PublishEvent(SqlEventStore(session), wake_cooldowns={})
                await pub.execute(NewEvent(
                    type="market.limit_up", subject_type="stock",
                    subject_id=f"{tag}-{suffix}", dedupe_key=f"{tag}-{suffix}",
                    as_of=now2,
                    payload={"target_agent_id": str(agent), "code": "600000"},
                ), now=now2)
                res = await api_client.post(
                    "/api/v1/wakes/claim", params={"agent_id": str(agent), "limit": 1}
                )
                assert res.status_code == 200, res.text
                again = _fact(res.json())["items"]
                assert len(again) == 1, again
                return again[0]

            yield SimpleNamespace(
                listener=listener, item=item, admin_run=admin_run,
                run_row=run_row, wake_row=wake_row, session=session,
                publish_and_claim=publish_and_claim,
            )
        finally:
            await session.close()
            await transaction.rollback()


@pytest.mark.asyncio(loop_scope="session")
async def test_listener_dsh_acp_usage_update_reaches_run_record_and_admin(
    api_client, monkeypatch, tmp_path
) -> None:
    """ACP usage_update 有值：真实 Listener → RunRecord → Admin 映射保留上下文维度。"""
    monkeypatch.setenv("ARENA_FAKE_DSH_MODE", "usage")
    wrapper = _wrapper(tmp_path)
    async with _dsh_listener_env(
        api_client, monkeypatch, tmp_path, acp_command=str(wrapper)
    ) as env:
        outcome = await env.listener._run_session(env.item)
        assert outcome is not None and outcome.outcome == "acted"

        run = await env.run_row(env.item["run_id"])
        assert run.state == "ok" and run.outcome == "acted"
        assert run.failure_reason is None
        assert run.context_used == 4321 and run.context_size == 131072
        assert run.context_source == "acp_usage_update"
        assert run.context_updated_at is not None
        # DSH 官方 usage_update 只给上下文窗口，不报 token 分项：未计量不能伪装成 0 实测
        assert run.token_measured is False
        assert run.usage_source == "acp"
        assert run.token_input == 0 and run.token_output == 0
        assert run.token_used == 50000 and run.token_billed == 50000

        admin = await env.admin_run(env.item["run_id"])
        assert admin["state"] == "ok" and admin["outcome"] == "acted"
        assert admin["context_used"] == 4321
        assert admin["context_size"] == 131072
        assert admin["context_source"] == "acp_usage_update"
        assert admin["context_updated_at"] is not None
        assert admin["token_measured"] is False
        assert admin["usage_source"] == "acp"
        assert admin["token_used"] == 50000 and admin["token_billed"] == 50000


@pytest.mark.asyncio(loop_scope="session")
async def test_listener_dsh_acp_missing_usage_stays_unmeasured_not_zero(
    api_client, monkeypatch, tmp_path
) -> None:
    """缺 usage_update（或半缺）时 RunRecord/Admin 保持未计量与 NULL 上下文，不写 0。"""
    monkeypatch.setenv("ARENA_FAKE_DSH_MODE", "missing")
    wrapper = _wrapper(tmp_path)
    async with _dsh_listener_env(
        api_client, monkeypatch, tmp_path, acp_command=str(wrapper)
    ) as env:
        outcome = await env.listener._run_session(env.item)
        assert outcome is not None and outcome.outcome == "acted"

        run = await env.run_row(env.item["run_id"])
        assert run.state == "ok" and run.outcome == "acted"
        assert run.context_used is None and run.context_size is None
        assert run.context_source is None and run.context_updated_at is None
        assert run.token_measured is False
        assert run.usage_source == "acp"
        assert run.token_input == 0 and run.token_output == 0
        assert run.token_used == 50000 and run.token_billed == 50000

        admin = await env.admin_run(env.item["run_id"])
        assert admin["state"] == "ok" and admin["outcome"] == "acted"
        assert admin["context_used"] is None
        assert admin["context_size"] is None
        assert admin["context_source"] is None
        assert admin["context_updated_at"] is None
        assert admin["token_measured"] is False
        assert admin["usage_source"] == "acp"
        assert admin["token_used"] == 50000 and admin["token_billed"] == 50000


@pytest.mark.asyncio(loop_scope="session")
async def test_listener_dsh_acp_half_usage_is_ignored_not_zero(
    api_client, monkeypatch, tmp_path
) -> None:
    """usage_update 只有 used 没有 size：视为不完整，不补 0、不落半截上下文。"""
    monkeypatch.setenv("ARENA_FAKE_DSH_MODE", "half_usage")
    wrapper = _wrapper(tmp_path)
    async with _dsh_listener_env(
        api_client, monkeypatch, tmp_path, acp_command=str(wrapper)
    ) as env:
        outcome = await env.listener._run_session(env.item)
        assert outcome is not None and outcome.outcome == "acted"

        run = await env.run_row(env.item["run_id"])
        assert run.state == "ok"
        assert run.context_used is None and run.context_size is None
        assert run.context_source is None and run.context_updated_at is None
        assert run.token_measured is False and run.usage_source == "acp"

        admin = await env.admin_run(env.item["run_id"])
        assert admin["context_used"] is None and admin["context_size"] is None
        assert admin["context_source"] is None and admin["context_updated_at"] is None


@pytest.mark.asyncio(loop_scope="session")
async def test_listener_dsh_acp_dispatch_failure_requeues_and_admin_shows_failure(
    api_client, monkeypatch, tmp_path
) -> None:
    """派发失败（acp_command 不存在）：不降级 dsh -p；RunRecord 记失败、wake 不烧额度、Admin 可见。"""
    monkeypatch.setenv("ARENA_FAKE_DSH_MODE", "usage")
    missing = str(tmp_path / "missing-dsh")
    async with _dsh_listener_env(
        api_client, monkeypatch, tmp_path, acp_command=missing
    ) as env:
        outcome = await env.listener._run_session(env.item)
        assert outcome is not None and outcome.outcome == "blocked"

        run = await env.run_row(env.item["run_id"])
        assert run.state == "failed" and run.outcome == "blocked"
        assert run.failure_reason and "不存在或不可执行" in run.failure_reason
        assert run.usage_source == "unexecuted"
        assert run.token_measured is True
        assert run.token_used == 0 and run.token_billed == 0
        assert run.context_used is None and run.context_size is None

        wake = await env.wake_row()
        assert wake.status == "queued" and wake.attempts == 0

        admin = await env.admin_run(env.item["run_id"])
        assert admin["state"] == "failed" and admin["outcome"] == "blocked"
        assert admin["failure_reason"] == run.failure_reason
        assert admin["usage_source"] == "unexecuted"
        assert admin["token_billed"] == 0
        assert admin["context_used"] is None and admin["context_size"] is None


def _calls(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


@pytest.mark.asyncio(loop_scope="session")
async def test_listener_dsh_acp_quota_failure_is_durable_failed_without_retry(
    api_client, monkeypatch, tmp_path
) -> None:
    """fake DSH 在 session/prompt 后报 quota：RunRecord/Admin 记 failed+原因，未计量不伪装实测，不自动重投。"""
    monkeypatch.setenv("ARENA_FAKE_DSH_MODE", "quota")
    calls_path = tmp_path / "fake-calls.jsonl"
    monkeypatch.setenv("ARENA_FAKE_DSH_CALLS", str(calls_path))
    wrapper = _wrapper(tmp_path)
    async with _dsh_listener_env(
        api_client, monkeypatch, tmp_path, acp_command=str(wrapper)
    ) as env:
        outcome = await env.listener._run_session(env.item)
        assert outcome is not None and outcome.outcome == "blocked"

        run = await env.run_row(env.item["run_id"])
        assert run.state == "failed" and run.outcome == "blocked"
        assert run.failure_reason and run.failure_reason.startswith("quota: ")
        assert "Insufficient Balance" in run.failure_reason
        # provider 报错前没有 usage 分项：保持未计量，50000 只是预算按估算入账
        assert run.token_measured is False
        assert run.usage_source == "acp"
        assert run.token_input == 0 and run.token_output == 0
        assert run.token_used == 50000 and run.token_billed == 50000
        assert run.context_used is None and run.context_size is None

        admin = await env.admin_run(env.item["run_id"])
        assert admin["state"] == "failed" and admin["outcome"] == "blocked"
        assert admin["failure_reason"] == run.failure_reason
        assert admin["token_measured"] is False
        assert admin["usage_source"] == "acp"
        assert admin["token_used"] == 50000 and admin["token_billed"] == 50000

        # prompt 已提交的失败不进 FailWake 重试：wake done；只有认领时那一次 attempts
        wake = await env.wake_row()
        assert wake.status == "done" and wake.attempts == 1

        calls = _calls(calls_path)
        assert calls.count("session/prompt") == 1
        assert calls.count("session/new") == 1
        assert calls.count("session/resume") == 0
        # 没有非显式自动重投：本轮只发生一次 prompt
        assert await env.listener.client.cli_session("acp:dsh") == ""


@pytest.mark.asyncio(loop_scope="session")
async def test_listener_dsh_acp_quota_failure_keeps_prior_session_mapping(
    api_client, monkeypatch, tmp_path
) -> None:
    """成功建立 ACP 映射后，下一轮 quota 失败保留旧映射，不自动 session/new 或重发 prompt。"""
    monkeypatch.setenv("ARENA_FAKE_DSH_MODE", "usage")
    calls_path = tmp_path / "fake-calls.jsonl"
    monkeypatch.setenv("ARENA_FAKE_DSH_CALLS", str(calls_path))
    wrapper = _wrapper(tmp_path)
    async with _dsh_listener_env(
        api_client, monkeypatch, tmp_path, acp_command=str(wrapper)
    ) as env:
        first = await env.listener._run_session(env.item)
        assert first is not None and first.outcome == "acted"
        stored_raw = await env.listener.client.cli_session("acp:dsh")
        assert stored_raw, "成功后应写回 ACP 会话映射"
        first_calls = _calls(calls_path)
        assert first_calls.count("session/prompt") == 1
        assert first_calls.count("session/new") == 1

        monkeypatch.setenv("ARENA_FAKE_DSH_MODE", "quota")
        item2 = await env.publish_and_claim("second")
        second = await env.listener._run_session(item2)
        assert second is not None and second.outcome == "blocked"

        run2 = await env.run_row(item2["run_id"])
        assert run2.state == "failed" and run2.outcome == "blocked"
        assert run2.failure_reason and run2.failure_reason.startswith("quota: ")
        assert run2.token_measured is False and run2.usage_source == "acp"
        assert run2.token_used == 50000 and run2.token_billed == 50000
        admin2 = await env.admin_run(item2["run_id"])
        assert admin2["state"] == "failed" and admin2["outcome"] == "blocked"
        assert admin2["failure_reason"] == run2.failure_reason

        # 会话记录原样保留（quota 不等于「会话不存在/不可恢复」）
        assert await env.listener.client.cli_session("acp:dsh") == stored_raw
        calls = _calls(calls_path)
        assert calls.count("session/new") == 1, "quota 失败后不得悄悄新建会话"
        assert calls.count("session/resume") == 1
        assert calls.count("session/prompt") == 2, "两轮各一次 prompt，无自动重投"

        wake2 = await env.wake_row()
        assert wake2.status == "done" and wake2.attempts == 1
