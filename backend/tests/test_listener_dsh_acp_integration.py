"""DSH 官方 ACP 真实 Listener 链路（隔离库 + 可控假 DSH stdio ACP）。

这里验证的是**真实 `Listener._run_session`**：认领 wake → `select_transport` 选中官方
`dsh --profile acp` → 子进程 NDJSON ACP 握手/建会话/发 prompt → usage_update 或缺失 →
`wake_done` 落 `run_record` → `admin_agent_runs` 服务端映射。假 DSH 是受控 fixture，
**不是真实 DSH**；它只复刻官方 DSH 公开 ACP 形状（initialize 空 authMethods、session/new
带模型/推理强度选项、prompt 只回 stopReason，usage_update 仅 used/size）。

夹具的会话纪律（Orca item 192）：为了「整轮写完一起回滚」，`_dsh_listener_env` 把四个
路由模块的 `session_scope` 换成同一条连接上的**同一个** session，所以进入它的并发请求要
排队、被取消的请求不能拦腰打断它（见 `_SessionGate` 与 `_ShieldedClient`）。生产链路不受
影响——那边每个请求一个独立 session，坏了只作废自己。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest
import yaml
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.api import admin_agent_routes
from app.agent.api import routes as agent_routes
from app.agent.listener import daemon as listener_mod
from app.agent.listener.acp.session_reuse import (
    decode_record,
    encode_model_state,
    model_state_key,
)
from app.agent.listener.prompt import EventDelta, WakeContext
from app.identity.api.deps import require_agent, require_user
from app.identity.domain.models import (
    Agent,
    AgentEngine,
    AgentStatus,
    AutoLevel,
    Mandate,
)
from app.main import app
from app.shared.events.api import routes as event_routes
from app.shared.events.api import subscription_routes
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.models import NewEvent
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import get_engine
from tests.identity_fixtures import user_uuid

_FAKE_DSH = r"""
import json, os, sys, time

mode = os.environ.get("ARENA_FAKE_DSH_MODE", "usage")
reset_mode = os.environ.get("ARENA_FAKE_DSH_RESET_MODE", "")
calls_path = os.environ.get("ARENA_FAKE_DSH_CALLS")
state_path = os.environ.get("ARENA_FAKE_DSH_STATE")
argv_path = os.environ.get("ARENA_FAKE_DSH_ARGV")
if argv_path:
    with open(argv_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(sys.argv[1:]) + "\n")


def log_call(name, detail=""):
    if calls_path:
        with open(calls_path, "a", encoding="utf-8") as fh:
            fh.write(name + ("|" + str(detail) if detail else "") + "\n")


def send(obj):
    print(json.dumps(obj), flush=True)


def nested_values(config):
    for item in config.get("options", []):
        if isinstance(item, dict) and isinstance(item.get("options"), list):
            for sub in item["options"]:
                if isinstance(sub, dict) and isinstance(sub.get("value"), str):
                    yield sub["value"]
        elif isinstance(item, dict) and isinstance(item.get("value"), str):
            yield item["value"]


DEFAULT_MODEL = '["deepseek-official","deepseek-v4-flash"]'
CUSTOM_MODEL = '["custom-gateway","my-custom-model"]'

def fresh_configs():
    return [
        {"id": "model", "name": "Model", "category": "model", "type": "select", "currentValue": DEFAULT_MODEL,
         "options": [
             {"group": "deepseek-official", "name": "DeepSeek", "options": [
                 {"value": DEFAULT_MODEL, "name": "DeepSeek V4 Flash"},
                 {"value": '["deepseek-official","deepseek-v4-pro"]', "name": "DeepSeek V4 Pro"},
             ]},
             {"group": "custom-gateway", "name": "Custom Gateway", "options": [
                 {"value": CUSTOM_MODEL, "name": "My Custom Model", "description": "自定义模型"},
             ]},
         ]},
        {"id": "reasoning_effort", "name": "Reasoning effort", "category": "thought_level", "type": "select", "currentValue": "",
         "options": [{"value": "", "name": "Provider default"}, {"value": "high", "name": "High"}]},
    ]


def save_state():
    if state_path:
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump(configs, fh)


configs = fresh_configs()
if state_path:
    try:
        with open(state_path, encoding="utf-8") as fh:
            configs = json.load(fh)
    except OSError:
        pass
sid = ""


def current_model():
    return next((c["currentValue"] for c in configs if c["id"] == "model"), "")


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
        sid = msg["params"].get("sessionId") or f"sess-{os.getpid()}-{time.time_ns()}"
        if method == "session/new":
            # 新会话按本地配置开局（不继承旧会话被写入的覆盖）。
            configs = fresh_configs()
            save_state()
        send({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": sid, "configOptions": configs}})
    elif method == "session/set_config_option":
        p = msg["params"]
        reset_value = p["configId"] == "model" and p["value"] == DEFAULT_MODEL
        if reset_mode == "error" and reset_value:
            log_call("model-reset-rejected", p["value"])
            send({"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32000, "message": "reset to local default rejected",
            }})
            continue
        for c in configs:
            if c["id"] == p["configId"]:
                assert p["value"] in list(nested_values(c))
                if reset_mode == "ignore" and reset_value:
                    log_call("model-reset-ignored", p["value"])
                    continue
                c["currentValue"] = p["value"]
                save_state()
                if p["configId"] == "model":
                    log_call("model-selected", p["value"])
        send({"jsonrpc": "2.0", "id": mid, "result": {"configOptions": configs}})
    elif method == "session/prompt":
        log_call("prompt-model", current_model())
        log_call("prompt-session", sid)
        if mode == "quota":
            # provider 已收到 session/prompt 后报额度不足：无回答、无 usage_update
            send({"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32000, "message": "Insufficient Balance: quota exceeded",
            }})
            continue
        if mode == "stream":
            # 真 CLI 是边想边吐：正文分多段推，每段各自触发一次流式 POST，段间留白让
            # watch_cancel 的轮询 GET 有机会插进来——item 192 现场要的就是这个交错形状。
            gap = float(os.environ.get("ARENA_FAKE_DSH_STREAM_GAP", "0.03"))
            count = int(os.environ.get("ARENA_FAKE_DSH_STREAM_CHUNKS", "20"))
            for i in range(count):
                # 每段都超过 TurnWriter 的 FLUSH_CHARS(400)：一段一次 POST，不被攒批吃掉。
                body = f"[c{i:02d}]" + "x" * 420
                send({"jsonrpc": "2.0", "method": "session/update", "params": {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "agent_message_chunk",
                               "content": {"type": "text", "text": body}},
                }})
                time.sleep(gap)
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": sid,
                "update": {"sessionUpdate": "usage_update", "used": 4321, "size": 131072},
            }})
            send({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}})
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


class _SessionGate:
    """共享 session 的取用纪律：跨 task 排队，异常退出后自愈。

    为什么需要（Orca item 192）：夹具为了「整轮写完一起回滚」把四个路由模块的
    `session_scope` 换成同一条连接上的同一个 session。生产里一个请求一个 session，
    坏了由它自己的 `session_scope` 兜住；夹具共用一个 session，两种破坏会顺着传给后面
    每个请求：

    1. **并发重叠**：Listener 一轮里同时跑着 ACP reader 任务（按 session/update POST
       `/turns/{batch}/events`）与取消轮询任务（`watch_cancel` 每 `CANCEL_POLL_SECONDS`
       = 1s GET 一次 `/turns/{batch}/cancel`）。一轮只要超过 1 秒（慢容器/高负载下常见），
       两个请求就同时摸同一个 session——`AsyncSession` 与它底下的 `AsyncConnection` 都不是
       并发安全的，直接抛 `InvalidRequestError: This session is provisioning a new
       connection; concurrent operations are not permitted`。
    2. **请求被半路取消**：本轮结束时 daemon 会 cancel 掉 watcher，那一刻它正在飞的请求
       以 `CancelledError` 退出，共享 session 留在「事务需要回滚」的状态；下一个使用者
       不管读写都只拿到 `PendingRollbackError: Can't reconnect until invalid transaction
       is rolled back`。这就是同文件重跑「每次失败点位不同」的由来——谁排在被取消的请求
       后面谁倒霉。

    对应两条纪律：跨 task 排队（1），以及把「上一个使用者异常退出」的残局在交给下一个
    使用者之前回滚掉（2）。回滚必须延后到下一次取用时的**健康任务**里做：在被取消的任务
    栈里 `await session.rollback()` 会被 anyio 的 cancel scope 再打断一次（探针实测不
    可靠）。串行化只发生在夹具里，排的是「谁先摸这条连接」，被断言的业务行为一字未改。

    同 task 重入要放行：嵌套调用 `session_scope` 时外层已经是这个 session 的唯一占用者，
    裸 `asyncio.Lock` 会把它自己锁死。这条由
    `test_dsh_listener_env_allows_nested_reentry_in_same_task` 锁住（`depth` 计数器就是给它读的）。
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task | None = None
        self._inflight = 0
        self._poisoned = False
        #: 同时停在取用入口里的最大请求数。>1 才说明探针真的并发过。
        self.peak_inflight = 0
        #: 因跨 task 竞争而排队的次数。
        self.contended = 0
        #: 异常退出后回滚自愈的次数。
        self.recovered = 0
        #: 当前同 task 嵌套重入深度（只记账，放行判断靠 `_owner`；归零才算退干净）。
        self.depth = 0

    @asynccontextmanager
    async def use(self, session: AsyncSession) -> AsyncIterator[AsyncSession]:
        async with self._acquire():
            if self._poisoned:
                await session.rollback()
                self._poisoned = False
                self.recovered += 1
            try:
                yield session
            except BaseException:
                self._poisoned = True
                raise

    @asynccontextmanager
    async def _acquire(self) -> AsyncIterator[None]:
        current = asyncio.current_task()
        self._inflight += 1
        self.peak_inflight = max(self.peak_inflight, self._inflight)
        try:
            if current is not None and current is self._owner:
                self.depth += 1
                try:
                    yield
                finally:
                    self.depth -= 1
                return
            if self._owner is not None:
                self.contended += 1
            async with self._lock:
                self._owner = current
                self.depth = 1
                try:
                    yield
                finally:
                    self._owner = None
                    self.depth = 0
        finally:
            self._inflight -= 1


class _ShieldedClient:
    """把每次请求放进独立 task：调用方被取消不会打断在飞的 DB 操作。

    Listener 一轮收尾时会 cancel 掉自己的任务——`acp/transport.py` 的 `watcher.cancel()`
    （取消轮询）与 `acp/native_runtime.py` 的 `reader.cancel()`（事件流读取），那一刻它们
    往往正有请求在飞。生产里这没有任何问题：一个请求一个 session，取消只是丢掉这一轮的写。
    夹具共用同一条连接，被拦腰打断的 SQL 会让 SQLAlchemy 把连接标成失效，之后每个请求只剩
    `PendingRollbackError`——item 192 里「每次失败点位不同」就是它。

    shield 让请求在自己的 task 里跑到结束（该提交的 savepoint 照常提交、夹具的锁照常归还），
    调用方仍然立刻收到取消。`_dsh_listener_env` 收尾前会等在飞的请求落地。

    代价要写明白：被取消那次请求的写在夹具里不会被丢掉（生产里它的 session 直接作废）。本文件
    断的是「会话不该被打断、正文一条不少」，不依赖「取消即丢弃」的语义，所以这个差异不影响判定。
    """

    def __init__(self, inner: httpx.AsyncClient) -> None:
        self._inner = inner
        self.pending: set[asyncio.Task] = set()

    @property
    def is_closed(self) -> bool:
        return self._inner.is_closed

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        task = asyncio.ensure_future(self._inner.request(method, url, **kwargs))
        self.pending.add(task)
        task.add_done_callback(self._retire)
        return await asyncio.shield(task)

    def _retire(self, task: asyncio.Task) -> None:
        self.pending.discard(task)
        # 调用方可能已被取消、没人再接这个结果：取走异常，免得 asyncio 报
        # "Task exception was never retrieved"（还在等的调用方照常收到同一个异常）。
        if not task.cancelled():
            task.exception()

    def get(self, url: str, **kwargs: Any) -> Any:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> Any:
        return self.request("POST", url, **kwargs)

    def put(self, url: str, **kwargs: Any) -> Any:
        return self.request("PUT", url, **kwargs)

    def delete(self, url: str, **kwargs: Any) -> Any:
        return self.request("DELETE", url, **kwargs)

    async def aclose(self) -> None:
        # 内层是会话级的 api_client（多个用例共用），这里只等在飞的请求落地，不关它。
        if self.pending:
            await asyncio.gather(*self.pending, return_exceptions=True)


@asynccontextmanager
async def _dsh_listener_env(
    api_client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, acp_command: str,
    snapshot: bool = False, dsh_home: Path | None = None,
):
    """隔离事务 + 真实 API/DB 绑定；yield 认领后的 item 与查询句柄。"""
    from app.agent.listener.acp import dsh_config

    # 测试不摸本机真实 ~/.dsh：默认空 DSH home（没有自定义模型覆盖）；需要继承的用例显式传 dsh_home。
    monkeypatch.setenv("DSH_HOME", str(dsh_home or (tmp_path / "dsh-home-empty")))
    monkeypatch.delenv("ARENA_DSH_INHERIT_MODELS", raising=False)
    monkeypatch.setattr(dsh_config, "_runtime_overlay_dir", lambda: tmp_path / "dsh-overlays")
    tag = f"dsh-listener-{uuid4().hex}"
    owner = SimpleNamespace(user=SimpleNamespace(id=user_uuid(501)), username=tag)
    async with get_engine().connect() as conn:
        transaction = await conn.begin()
        session = AsyncSession(
            bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False
        )
        gate = _SessionGate()
        shielded = _ShieldedClient(api_client)

        @asynccontextmanager
        async def scope() -> AsyncIterator[AsyncSession]:
            """夹具唯一的会话入口：路由请求与夹具自己的查询都走这里（串行 + 自愈）。"""
            async with gate.use(session) as shared:
                yield shared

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
            async with scope() as setup:
                principal = await setup.scalar(text(
                    "INSERT INTO principal (kind, display_name) VALUES ('agent', :tag) RETURNING id"
                ), {"tag": tag})
                agent = await setup.scalar(text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, owner_user_id, status) "
                    "VALUES (:pid, :tag, '', :tag, :owner, 'active') RETURNING id"
                ), {"pid": principal, "tag": tag, "owner": owner.user.id})
            bound_agent = Agent(
                id=agent, principal_id=principal, name=tag, role="",
                mandate=Mandate(
                    max_position_pct=Decimal("0.2"),
                    max_gross_pct=Decimal(1),
                    max_daily_loss_pct=Decimal("0.03"),
                    max_trades_per_day=5,
                ),
                status=AgentStatus.ACTIVE,
                auto_level=AutoLevel.L2,
                autoexec_enabled=False,
                memory_namespace=tag,
                engine=AgentEngine.DSH,
                owner_user_id=owner.user.id,
            )
            principal_obj = SimpleNamespace(id=principal)
            identity = SimpleNamespace(
                agent=bound_agent,
                principal=principal_obj,
                api_key_id=7,
                user_id=None,
                is_owner=False,
            )
            owner_identity = SimpleNamespace(
                agent=bound_agent,
                principal=principal_obj,
                api_key_id=None,
                user_id=owner.user.id,
                is_owner=True,
            )
            # 读/上报走 agent 身份；需要 owner 写入的用例自行切到 owner_identity。
            monkeypatch.setitem(app.dependency_overrides, require_agent, lambda: identity)
            saved = await api_client.put(
                f"/api/v1/my/agents/{agent}/subscription/types/market.limit_up",
                json={"subscribed": True, "cooldown_seconds": None},
            )
            assert saved.status_code == 200, saved.text
            async with scope() as setup:
                await setup.execute(text(
                    "INSERT INTO bridge_channel(agent_id, kind, capabilities) "
                    """VALUES (:agent, 'listener', '["turn_stream","token_usage","acp_context_usage"]'::jsonb)"""
                ), {"agent": agent})

            now = datetime.now(UTC) - timedelta(minutes=2)
            publisher = PublishEvent(SqlEventStore(session), wake_cooldowns={})
            async with scope():
                published = await publisher.execute(NewEvent(
                    type="market.limit_up", subject_type="stock", subject_id=f"{tag}-1",
                    dedupe_key=f"{tag}-1", as_of=now,
                    payload={"target_agent_id": str(agent), "code": "600000"},
                ), now=now)
            assert published.woken_agents == [agent]
            claim_headers = {"x-arena-prompt-snapshot": "1"} if snapshot else None
            response = await api_client.post(
                "/api/v1/wakes/claim", params={"agent_id": str(agent), "limit": 1},
                headers=claim_headers,
            )
            assert response.status_code == 200, response.text
            items = _fact(response.json())["items"]
            assert len(items) == 1, items
            item = items[0]
            if snapshot:
                # 对齐真实 ListenerClient.claim：带快照头的认领必须走服务端 prompt 快照。
                item["requires_snapshot"] = True
            assert item.get("event_receipts") is not True

            listener = listener_mod.Listener(listener_mod.ListenerConfig(
                agent_id=str(agent), cli="dsh", workdir=tmp_path,
                transport="auto", acp_command=acp_command, base_url="http://test",
                api_key="", skill_sync=False, auto_update=False, use_sse=False,
                run_timeout=20,
            ))
            # 监听侧的 HTTP 走 shield：它一轮收尾时会 cancel 掉轮询/reader 任务，
            # 被拦腰取消的请求会让夹具这条共享连接失效（见 `_ShieldedClient`）。
            listener.client._http = shielded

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
                async with scope() as reader:
                    return (await reader.execute(text(
                        "SELECT state, outcome, failure_reason, token_used, token_billed, "
                        "token_measured, usage_source, token_input, token_output, "
                        "token_cache_read, token_cache_write, context_used, context_size, "
                        "context_source, context_updated_at FROM run_record WHERE id=:id"
                    ), {"id": run_id})).one()

            async def wake_row():
                async with scope() as reader:
                    return (await reader.execute(text(
                        "SELECT status, attempts, item_receipts FROM wake_queue "
                        "WHERE agent_id=:agent ORDER BY id DESC LIMIT 1"
                    ), {"agent": agent})).one()

            async def scalar(
                statement: Any, params: dict[str, Any] | None = None
            ) -> Any:
                """用例里读一条标量：和路由共用同一个排队入口，不碰裸 session。"""
                async with scope() as reader:
                    return await reader.scalar(statement, params)

            async def publish_and_claim(suffix: str) -> dict[str, Any]:
                """同事务再发一条行情事件并认领，用于跨轮次验证会话映射保留。"""
                now2 = datetime.now(UTC) - timedelta(minutes=1)
                pub = PublishEvent(SqlEventStore(session), wake_cooldowns={})
                async with scope():
                    await pub.execute(NewEvent(
                        type="market.limit_up", subject_type="stock",
                        subject_id=f"{tag}-{suffix}", dedupe_key=f"{tag}-{suffix}",
                        as_of=now2,
                        payload={"target_agent_id": str(agent), "code": "600000"},
                    ), now=now2)
                res = await api_client.post(
                    "/api/v1/wakes/claim", params={"agent_id": str(agent), "limit": 1},
                    headers=claim_headers,
                )
                assert res.status_code == 200, res.text
                again = _fact(res.json())["items"]
                assert len(again) == 1, again
                if snapshot:
                    again[0]["requires_snapshot"] = True
                return again[0]

            yield SimpleNamespace(
                listener=listener, item=item, admin_run=admin_run,
                run_row=run_row, wake_row=wake_row, scalar=scalar, scope=scope,
                publish_and_claim=publish_and_claim, agent=agent,
                identity=identity, owner_identity=owner_identity, gate=gate,
            )
        finally:
            # 收尾顺序要紧：先等在飞的 shield 请求落地，再关会话/回滚，
            # 否则关 session 会和还在摸它的请求打架。
            await shielded.aclose()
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


@pytest.mark.asyncio(loop_scope="session")
async def test_listener_dsh_model_selection_applies_to_next_prompt_and_persists(
    api_client, monkeypatch, tmp_path
) -> None:
    """owner 切换广告内自定义模型：刷新后仍在，下一轮真正 set_config_option 且会话不变。"""
    monkeypatch.setenv("ARENA_FAKE_DSH_MODE", "usage")
    calls_path = tmp_path / "fake-calls.jsonl"
    monkeypatch.setenv("ARENA_FAKE_DSH_CALLS", str(calls_path))
    wrapper = _wrapper(tmp_path)
    custom = '["custom-gateway","my-custom-model"]'
    default = '["deepseek-official","deepseek-v4-flash"]'
    async with _dsh_listener_env(
        api_client, monkeypatch, tmp_path, acp_command=str(wrapper), snapshot=True
    ) as env:
        async def call(method: str, path: str, identity: Any, **kwargs: Any):
            app.dependency_overrides[require_agent] = lambda: identity
            try:
                return await api_client.request(method, path, **kwargs)
            finally:
                app.dependency_overrides[require_agent] = lambda: env.identity

        # 尚未观测：不冒充可切换，不可写入未知选择。
        pending_get = await api_client.get("/api/v1/agent/model-selection")
        assert pending_get.status_code == 200, pending_get.text
        pending = _fact(pending_get.json())["fact"]
        assert pending["status"] == "unknown" and pending["supported"] is False
        assert pending["groups"] == [] and pending["selected_value"] is None

        denied = await call(
            "PUT", "/api/v1/agent/model-selection", env.identity, json={"value": default}
        )
        assert denied.status_code == 403
        early = await call(
            "PUT", "/api/v1/agent/model-selection", env.owner_identity, json={"value": custom}
        )
        assert early.status_code == 409, early.text

        # 第一轮：没有选择，走默认模型；握手观测后服务端目录才可用。
        first = await env.listener._run_session(env.item)
        assert first is not None and first.outcome == "acted"
        stored_session = await env.listener.client.cli_session("acp:dsh")
        assert stored_session
        first_calls = _calls(calls_path)
        assert "model-selected|" + custom not in first_calls
        assert "prompt-model|" + default in first_calls

        observed = _fact(
            (await api_client.get("/api/v1/agent/model-selection")).json()
        )["fact"]
        assert observed["status"] == "supported" and observed["supported"] is True
        assert observed["selected_value"] is None
        assert observed["observed_current"]["value"] == default
        values = [m["value"] for m in observed["models"]]
        assert default in values and '["deepseek-official","deepseek-v4-pro"]' in values
        assert custom in values
        assert len(observed["groups"]) == 2
        assert {g["group"] for g in observed["groups"]} == {
            "deepseek-official",
            "custom-gateway",
        }

        # 未广告值拒绝且不覆盖已有选择；owner 才能写。
        bad = await call(
            "PUT",
            "/api/v1/agent/model-selection",
            env.owner_identity,
            json={"value": '["rogue","not-advertised"]'},
        )
        assert bad.status_code == 422, bad.text
        unchanged = _fact(
            (await api_client.get("/api/v1/agent/model-selection")).json()
        )["fact"]
        assert unchanged["selected_value"] is None

        selected = await call(
            "PUT", "/api/v1/agent/model-selection", env.owner_identity, json={"value": custom}
        )
        assert selected.status_code == 200, selected.text
        selected_fact = _fact(selected.json())["fact"]
        assert selected_fact["selected_value"] == custom
        assert selected_fact["selected"]["name"] == "My Custom Model"
        assert selected_fact["pending"] is True
        assert "从下一轮生效" in selected_fact["message"]

        # 选择独立入表，不改会话映射；重新 GET（刷新）仍返回同一选择与广告目录。
        assert await env.listener.client.cli_session("acp:dsh") == stored_session
        stored_value = await env.scalar(
            text("SELECT selected_value FROM agent_model_selection WHERE agent_id=:a"),
            {"a": env.agent},
        )
        assert stored_value == custom
        refreshed = _fact(
            (await api_client.get("/api/v1/agent/model-selection")).json()
        )["fact"]
        assert refreshed["selected_value"] == custom
        assert refreshed["selection_valid"] is True
        assert refreshed["effective"]["value"] == custom
        assert refreshed["pending"] is True

        # 第二轮：同一会话续用，真正向 fake DSH 发 set_config_option，prompt 读到新模型。
        item2 = await env.publish_and_claim("model-switch")
        second = await env.listener._run_session(item2)
        assert second is not None and second.outcome == "acted"
        calls = _calls(calls_path)
        assert calls.count("session/new") == 1
        assert calls.count("session/resume") == 1
        assert calls.count("session/set_config_option") == 1
        assert calls.count("model-selected|" + custom) == 1
        assert calls.count("session/prompt") == 2
        prompt_models = [line for line in calls if line.startswith("prompt-model|")]
        assert prompt_models == ["prompt-model|" + default, "prompt-model|" + custom]
        prompt_sessions = [line for line in calls if line.startswith("prompt-session|")]
        assert len(prompt_sessions) == 2 and prompt_sessions[0] == prompt_sessions[1]

        after = _fact(
            (await api_client.get("/api/v1/agent/model-selection")).json()
        )["fact"]
        assert after["selected_value"] == custom
        assert after["observed_current"]["value"] == custom
        assert after["pending"] is False
        assert after["effective"]["value"] == custom
        assert after["selection_valid"] is True


@pytest.mark.asyncio(loop_scope="session")
async def test_listener_dsh_inherits_user_profile_custom_provider_into_acp_run(
    api_client, monkeypatch, tmp_path
) -> None:
    """本机 desktop profile 的自定义 provider/默认模型 → 真实 Listener 启动 dsh 时带 --patch overlay。"""
    monkeypatch.setenv("ARENA_FAKE_DSH_MODE", "usage")
    argv_path = tmp_path / "fake-dsh-argv.jsonl"
    monkeypatch.setenv("ARENA_FAKE_DSH_ARGV", str(argv_path))
    calls_path = tmp_path / "fake-dsh-calls.jsonl"
    monkeypatch.setenv("ARENA_FAKE_DSH_CALLS", str(calls_path))

    dsh_home = tmp_path / "dsh-home"
    desktop_patch = dsh_home / "profiles" / "desktop" / "cordis.patch.yml"
    desktop_patch.parent.mkdir(parents=True)
    desktop_patch.write_text(
        """\
- id: ui-chat
  disabled: !!js process.platform === 'win32'
- id: llm-pi-ai
  config:
    providers:
      custom-gateway:
        apiKeyEnv: CUSTOM_GATEWAY_API_KEY
        displayName: Custom Gateway
        api: openai-completions
        baseURL: http://127.0.0.1:9999/v1
        models:
          - id: my-custom-model
            name: My Custom Model
            reasoningEfforts:
              off: null
              high: high
- id: agent-default-model
  config:
    provider: custom-gateway
    model: my-custom-model
""",
        encoding="utf-8",
    )
    wrapper = _wrapper(tmp_path)
    async with _dsh_listener_env(
        api_client, monkeypatch, tmp_path, acp_command=str(wrapper), dsh_home=dsh_home
    ) as env:
        first = await env.listener._run_session(env.item)
        assert first is not None and first.outcome == "acted"

        argvs = [
            json.loads(line)
            for line in argv_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert argvs, "fake DSH 没有记录到启动参数"
        for argv in argvs:
            assert argv[:2] == ["--profile", "acp"], argv
            assert "--patch" in argv, argv
            overlay_path = Path(argv[argv.index("--patch") + 1])
            assert overlay_path.is_file()
            assert overlay_path.parent == tmp_path / "dsh-overlays"
            entries = yaml.safe_load(overlay_path.read_text(encoding="utf-8"))
            rows = [e["insert"][0] for e in entries if "insert" in e]
            assert len(rows) == 1
            gateway_row = next(r for r in rows if r["config"]["provider"] == "custom-gateway")
            assert gateway_row["name"] == "@deepseek-ai/dsh-llm-pi-ai/provider"
            assert gateway_row["config"]["apiKeyEnv"] == "CUSTOM_GATEWAY_API_KEY"
            assert gateway_row["config"]["baseURL"] == "http://127.0.0.1:9999/v1"
            assert gateway_row["config"]["models"][0]["id"] == "my-custom-model"
            assert [e for e in entries if e.get("id") == "acp"] == [
                {
                    "id": "acp",
                    "config": {"provider": "custom-gateway", "model": "my-custom-model"},
                }
            ]
            assert "--patch" not in env.listener.config.acp_command

        # 用户没在 Arena 里单独选模型：不强行 set_config_option，目录/默认仍由 DSH 自己广告。
        calls = _calls(calls_path)
        assert calls.count("session/set_config_option") == 0
        assert calls.count("session/prompt") == 1
        selection = _fact(
            (await api_client.get("/api/v1/agent/model-selection")).json()
        )["fact"]
        assert selection["status"] == "supported"
        assert selection["selected_value"] is None


@pytest.mark.asyncio(loop_scope="session")
async def test_listener_dsh_stale_override_fails_closed_then_clear_restores_follow_local(
    api_client, monkeypatch, tmp_path
) -> None:
    """覆盖失效：daemon 不调用 adapter、失败事件带可操作文案；清除后下一轮恢复跟随本地。"""
    monkeypatch.setenv("ARENA_FAKE_DSH_MODE", "usage")
    calls_path = tmp_path / "fake-calls.jsonl"
    monkeypatch.setenv("ARENA_FAKE_DSH_CALLS", str(calls_path))
    wrapper = _wrapper(tmp_path)
    custom = '["custom-gateway","my-custom-model"]'
    default = '["deepseek-official","deepseek-v4-flash"]'
    async with _dsh_listener_env(
        api_client, monkeypatch, tmp_path, acp_command=str(wrapper), snapshot=True
    ) as env:
        async def call(method: str, path: str, identity: Any, **kwargs: Any):
            app.dependency_overrides[require_agent] = lambda: identity
            try:
                return await api_client.request(method, path, **kwargs)
            finally:
                app.dependency_overrides[require_agent] = lambda: env.identity

        first = await env.listener._run_session(env.item)
        assert first is not None and first.outcome == "acted"
        assert _calls(calls_path).count("session/prompt") == 1

        selected = await call(
            "PUT", "/api/v1/agent/model-selection", env.owner_identity, json={"value": custom}
        )
        assert selected.status_code == 200, selected.text
        assert _fact(selected.json())["fact"]["mode"] == "override"

        # 服务端最近一次观测（本地目录变更）不再广告 custom → 覆盖失效。
        trimmed = [
            {
                "id": "model",
                "name": "Model",
                "category": "model",
                "type": "select",
                "currentValue": default,
                "options": [
                    {
                        "group": "deepseek-official",
                        "name": "DeepSeek",
                        "options": [{"value": default, "name": "DeepSeek V4 Flash"}],
                    }
                ],
            }
        ]
        reported = await call(
            "POST",
            "/api/v1/agent/model-selection/observed",
            env.identity,
            json={
                "config_options": trimmed,
                "observed": True,
                "transport": "acp",
                "cli": "dsh",
                "at": datetime.now(UTC).timestamp() + 5,
            },
        )
        assert reported.status_code == 200, reported.text
        stale_view = _fact((await api_client.get("/api/v1/agent/model-selection")).json())["fact"]
        assert stale_view["mode"] == "override" and stale_view["selection_valid"] is False
        assert stale_view["override_error"]["code"] == "model_override_invalid"

        stale_item = await env.publish_and_claim("stale")
        stale = await env.listener._run_session(stale_item)
        assert stale is not None and stale.outcome == "blocked"
        run = await env.run_row(stale_item["run_id"])
        assert run.state == "failed" and run.outcome == "blocked"
        assert run.failure_reason and "当前模型覆盖已失效" in run.failure_reason
        assert "请在模型选择器重选或恢复跟随本地默认" in run.failure_reason
        admin = await env.admin_run(stale_item["run_id"])
        assert admin["state"] == "failed" and admin["failure_reason"] == run.failure_reason
        # fail-closed：没有向 adapter 发 prompt/set_config_option，也没有偷偷清掉覆盖。
        stale_calls = _calls(calls_path)
        assert stale_calls.count("session/prompt") == 1
        assert stale_calls.count("session/set_config_option") == 0
        assert await env.scalar(
            text("SELECT selected_value FROM agent_model_selection WHERE agent_id=:a"),
            {"a": env.agent},
        ) == custom
        wake = await env.wake_row()
        assert wake.status == "done" and wake.attempts == 1

        # owner 清除覆盖 → 跟随本地默认；下一轮正常 prompt，不传 model config。
        cleared_resp = await call(
            "DELETE", "/api/v1/agent/model-selection", env.owner_identity
        )
        assert cleared_resp.status_code == 200, cleared_resp.text
        cleared = _fact(cleared_resp.json())["fact"]
        assert cleared["cleared"] is True and cleared["mode"] == "follow_local"
        assert cleared["selection_valid"] is True and cleared["override_error"] is None

        item3 = await env.publish_and_claim("follow-local")
        third = await env.listener._run_session(item3)
        assert third is not None and third.outcome == "acted"
        calls = _calls(calls_path)
        assert calls.count("session/prompt") == 2
        assert calls.count("session/set_config_option") == 0
        prompt_models = [line for line in calls if line.startswith("prompt-model|")]
        assert prompt_models == ["prompt-model|" + default, "prompt-model|" + default]


@pytest.mark.asyncio(loop_scope="session")
async def test_listener_dsh_clear_override_resets_reused_session_to_local_default(
    api_client, monkeypatch, tmp_path
) -> None:
    """覆盖→覆盖→清除：同一会话显式重置回新建时观测到的本地默认，观测/DB 一致。"""
    monkeypatch.setenv("ARENA_FAKE_DSH_MODE", "usage")
    calls_path = tmp_path / "fake-calls.jsonl"
    monkeypatch.setenv("ARENA_FAKE_DSH_CALLS", str(calls_path))
    # 每次 turn 是独立 fake 进程：用状态文件让覆盖值跨轮保留，重置才真的发生变更。
    monkeypatch.setenv("ARENA_FAKE_DSH_STATE", str(tmp_path / "fake-dsh-state.json"))
    wrapper = _wrapper(tmp_path)
    custom = '["custom-gateway","my-custom-model"]'
    pro = '["deepseek-official","deepseek-v4-pro"]'
    default = '["deepseek-official","deepseek-v4-flash"]'
    async with _dsh_listener_env(
        api_client, monkeypatch, tmp_path, acp_command=str(wrapper), snapshot=True
    ) as env:
        async def call(method: str, path: str, identity: Any, **kwargs: Any):
            app.dependency_overrides[require_agent] = lambda: identity
            try:
                return await api_client.request(method, path, **kwargs)
            finally:
                app.dependency_overrides[require_agent] = lambda: env.identity

        first = await env.listener._run_session(env.item)
        assert first is not None and first.outcome == "acted"
        first_raw = await env.listener.client.cli_session("acp:dsh")
        first_sid = decode_record(first_raw).session_id
        assert first_sid

        for value in (custom, pro):
            resp = await call(
                "PUT", "/api/v1/agent/model-selection", env.owner_identity,
                json={"value": value},
            )
            assert resp.status_code == 200, resp.text
            item = await env.publish_and_claim(f"override-{len(_calls(calls_path))}")
            outcome = await env.listener._run_session(item)
            assert outcome is not None and outcome.outcome == "acted"

        cleared_resp = await call(
            "DELETE", "/api/v1/agent/model-selection", env.owner_identity
        )
        assert cleared_resp.status_code == 200, cleared_resp.text
        follow_item = await env.publish_and_claim("clear-follow-local")
        follow = await env.listener._run_session(follow_item)
        assert follow is not None and follow.outcome == "acted"

        assert decode_record(
            await env.listener.client.cli_session("acp:dsh")
        ).session_id == first_sid
        calls = _calls(calls_path)
        prompt_models = [line for line in calls if line.startswith("prompt-model|")]
        assert prompt_models == [
            "prompt-model|" + default,
            "prompt-model|" + custom,
            "prompt-model|" + pro,
            "prompt-model|" + default,
        ]
        prompt_sessions = [line for line in calls if line.startswith("prompt-session|")]
        assert len(prompt_sessions) == 4 and len(set(prompt_sessions)) == 1
        # 第 2/3 轮写覆盖，第 4 轮显式重置回本地默认（同一会话）。
        assert calls.count("session/set_config_option") == 3
        assert calls.count("model-selected|" + default) == 1
        assert calls.count("session/new") == 1
        assert calls.count("session/resume") == 3

        view = _fact((await api_client.get("/api/v1/agent/model-selection")).json())["fact"]
        assert view["selected_value"] is None
        assert view["mode"] == "follow_local"
        assert view["observed_current"]["value"] == default

        # 重置之后已回到干净状态：后续跟随本地不再反复发 set_config_option。
        again_item = await env.publish_and_claim("follow-local-clean")
        again = await env.listener._run_session(again_item)
        assert again is not None and again.outcome == "acted"
        calls = _calls(calls_path)
        assert calls.count("session/set_config_option") == 3
        assert calls.count("session/new") == 1
        prompt_models = [line for line in calls if line.startswith("prompt-model|")]
        assert prompt_models[-1] == "prompt-model|" + default


@pytest.mark.asyncio(loop_scope="session")
async def test_listener_dsh_override_on_new_session_then_clear_resets_local_default(
    api_client, monkeypatch, tmp_path
) -> None:
    """首轮就带覆盖开新会话：本地默认取自 set_config_option 之前，清除后仍能重置回来。"""
    monkeypatch.setenv("ARENA_FAKE_DSH_MODE", "usage")
    calls_path = tmp_path / "fake-calls.jsonl"
    monkeypatch.setenv("ARENA_FAKE_DSH_CALLS", str(calls_path))
    monkeypatch.setenv("ARENA_FAKE_DSH_STATE", str(tmp_path / "fake-dsh-state.json"))
    wrapper = _wrapper(tmp_path)
    custom = '["custom-gateway","my-custom-model"]'
    default = '["deepseek-official","deepseek-v4-flash"]'
    async with _dsh_listener_env(
        api_client, monkeypatch, tmp_path, acp_command=str(wrapper), snapshot=True
    ) as env:
        async def call(method: str, path: str, identity: Any, **kwargs: Any):
            app.dependency_overrides[require_agent] = lambda: identity
            try:
                return await api_client.request(method, path, **kwargs)
            finally:
                app.dependency_overrides[require_agent] = lambda: env.identity

        # 先上报一次握手观测（无历史会话），使覆盖选择合法；会话在覆盖生效后才新建。
        reported = await call(
            "POST",
            "/api/v1/agent/model-selection/observed",
            env.identity,
            json={
                "config_options": [
                    {
                        "id": "model",
                        "name": "Model",
                        "category": "model",
                        "type": "select",
                        "currentValue": default,
                        "options": [
                            {
                                "group": "deepseek-official",
                                "name": "DeepSeek",
                                "options": [
                                    {"value": default, "name": "DeepSeek V4 Flash"},
                                    {
                                        "value": '["deepseek-official","deepseek-v4-pro"]',
                                        "name": "DeepSeek V4 Pro",
                                    },
                                ],
                            },
                            {
                                "group": "custom-gateway",
                                "name": "Custom Gateway",
                                "options": [
                                    {"value": custom, "name": "My Custom Model"},
                                ],
                            },
                        ],
                    }
                ],
                "observed": True,
                "transport": "acp",
                "cli": "dsh",
                "at": datetime.now(UTC).timestamp(),
            },
        )
        assert reported.status_code == 200, reported.text
        selected = await call(
            "PUT", "/api/v1/agent/model-selection", env.owner_identity,
            json={"value": custom},
        )
        assert selected.status_code == 200, selected.text
        first = await env.listener._run_session(env.item)
        assert first is not None and first.outcome == "acted"
        sid = decode_record(await env.listener.client.cli_session("acp:dsh")).session_id

        cleared = await call("DELETE", "/api/v1/agent/model-selection", env.owner_identity)
        assert cleared.status_code == 200, cleared.text
        second_item = await env.publish_and_claim("clear-direct-override")
        second = await env.listener._run_session(second_item)
        assert second is not None and second.outcome == "acted"

        assert decode_record(
            await env.listener.client.cli_session("acp:dsh")
        ).session_id == sid
        calls = _calls(calls_path)
        prompt_models = [line for line in calls if line.startswith("prompt-model|")]
        assert prompt_models == [
            "prompt-model|" + custom,
            "prompt-model|" + default,
        ]
        assert calls.count("session/new") == 1
        assert calls.count("session/resume") == 1
        assert calls.count("session/set_config_option") == 2
        assert calls.count("model-selected|" + default) == 1

        view = _fact((await api_client.get("/api/v1/agent/model-selection")).json())["fact"]
        assert view["selected_value"] is None
        assert view["observed_current"]["value"] == default


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("reset_mode", ["ignore", "error"])
async def test_listener_dsh_clear_override_reset_failure_opens_new_session(
    api_client, monkeypatch, tmp_path, reset_mode: str
) -> None:
    """重置 RPC 被拒或返回未生效：不复用旧会话，显式新开会话让本地默认生效。"""
    monkeypatch.setenv("ARENA_FAKE_DSH_MODE", "usage")
    monkeypatch.setenv("ARENA_FAKE_DSH_RESET_MODE", reset_mode)
    calls_path = tmp_path / f"fake-calls-{reset_mode}.jsonl"
    monkeypatch.setenv("ARENA_FAKE_DSH_CALLS", str(calls_path))
    monkeypatch.setenv("ARENA_FAKE_DSH_STATE", str(tmp_path / "fake-dsh-state.json"))
    wrapper = _wrapper(tmp_path)
    custom = '["custom-gateway","my-custom-model"]'
    default = '["deepseek-official","deepseek-v4-flash"]'
    async with _dsh_listener_env(
        api_client, monkeypatch, tmp_path, acp_command=str(wrapper), snapshot=True
    ) as env:
        async def call(method: str, path: str, identity: Any, **kwargs: Any):
            app.dependency_overrides[require_agent] = lambda: identity
            try:
                return await api_client.request(method, path, **kwargs)
            finally:
                app.dependency_overrides[require_agent] = lambda: env.identity

        first = await env.listener._run_session(env.item)
        assert first is not None and first.outcome == "acted"
        first_sid = decode_record(
            await env.listener.client.cli_session("acp:dsh")
        ).session_id

        selected = await call(
            "PUT", "/api/v1/agent/model-selection", env.owner_identity,
            json={"value": custom},
        )
        assert selected.status_code == 200, selected.text
        item2 = await env.publish_and_claim("override")
        second = await env.listener._run_session(item2)
        assert second is not None and second.outcome == "acted"

        cleared = await call("DELETE", "/api/v1/agent/model-selection", env.owner_identity)
        assert cleared.status_code == 200, cleared.text
        item3 = await env.publish_and_claim("clear-after-reset-failure")
        third = await env.listener._run_session(item3)
        assert third is not None and third.outcome == "acted"

        new_sid = decode_record(
            await env.listener.client.cli_session("acp:dsh")
        ).session_id
        assert new_sid and new_sid != first_sid
        calls = _calls(calls_path)
        assert calls.count("session/new") == 2
        prompt_models = [line for line in calls if line.startswith("prompt-model|")]
        assert prompt_models == [
            "prompt-model|" + default,
            "prompt-model|" + custom,
            "prompt-model|" + default,
        ]
        prompt_sessions = [line for line in calls if line.startswith("prompt-session|")]
        assert len(prompt_sessions) == 3
        assert prompt_sessions[0] == prompt_sessions[1]
        assert prompt_sessions[2] != first_sid
        expected_log = (
            "model-reset-ignored|" if reset_mode == "ignore" else "model-reset-rejected|"
        )
        assert calls.count(expected_log + default) == 1

        view = _fact((await api_client.get("/api/v1/agent/model-selection")).json())["fact"]
        assert view["selected_value"] is None
        assert view["observed_current"]["value"] == default

        # 新会话已是干净状态：下一轮复用新会话，不再触发重置或再次换会话。
        item4 = await env.publish_and_claim("after-new-session")
        fourth = await env.listener._run_session(item4)
        assert fourth is not None and fourth.outcome == "acted"
        calls = _calls(calls_path)
        assert calls.count("session/new") == 2
        assert calls.count(expected_log + default) == 1
        assert decode_record(
            await env.listener.client.cli_session("acp:dsh")
        ).session_id == new_sid


@pytest.mark.asyncio(loop_scope="session")
async def test_listener_dsh_follow_local_legacy_polluted_session_opens_new_session(
    api_client, monkeypatch, tmp_path
) -> None:
    """无模型旁路状态（旧缺陷遗留/状态丢失）或只有覆盖标记没有本地默认：安全换新会话。"""
    monkeypatch.setenv("ARENA_FAKE_DSH_MODE", "usage")
    calls_path = tmp_path / "fake-calls.jsonl"
    monkeypatch.setenv("ARENA_FAKE_DSH_CALLS", str(calls_path))
    wrapper = _wrapper(tmp_path)
    custom = '["custom-gateway","my-custom-model"]'
    default = '["deepseek-official","deepseek-v4-flash"]'
    async with _dsh_listener_env(
        api_client, monkeypatch, tmp_path, acp_command=str(wrapper), snapshot=True
    ) as env:
        async def call(method: str, path: str, identity: Any, **kwargs: Any):
            app.dependency_overrides[require_agent] = lambda: identity
            try:
                return await api_client.request(method, path, **kwargs)
            finally:
                app.dependency_overrides[require_agent] = lambda: env.identity

        first = await env.listener._run_session(env.item)
        assert first is not None and first.outcome == "acted"
        selected = await call(
            "PUT", "/api/v1/agent/model-selection", env.owner_identity,
            json={"value": custom},
        )
        assert selected.status_code == 200, selected.text
        item2 = await env.publish_and_claim("override")
        second = await env.listener._run_session(item2)
        assert second is not None and second.outcome == "acted"
        polluted_sid = decode_record(
            await env.listener.client.cli_session("acp:dsh")
        ).session_id

        # 模拟旧版本只写了会话映射、没有 `am:` 旁路状态。
        await env.listener.client.set_cli_session(model_state_key("dsh"), "")
        cleared = await call("DELETE", "/api/v1/agent/model-selection", env.owner_identity)
        assert cleared.status_code == 200, cleared.text
        item3 = await env.publish_and_claim("legacy-polluted")
        third = await env.listener._run_session(item3)
        assert third is not None and third.outcome == "acted"
        sid_after_legacy = decode_record(
            await env.listener.client.cli_session("acp:dsh")
        ).session_id
        assert sid_after_legacy and sid_after_legacy != polluted_sid

        # 再制造「覆盖已应用、但本地默认未记录」：必须同样换新会话，不能沿用覆盖。
        selected2 = await call(
            "PUT", "/api/v1/agent/model-selection", env.owner_identity,
            json={"value": custom},
        )
        assert selected2.status_code == 200, selected2.text
        item4 = await env.publish_and_claim("override-no-default")
        fourth = await env.listener._run_session(item4)
        assert fourth is not None and fourth.outcome == "acted"
        sid_polluted2 = decode_record(
            await env.listener.client.cli_session("acp:dsh")
        ).session_id
        state_without_default = encode_model_state(sid_polluted2, override_applied=True)
        assert state_without_default
        await env.listener.client.set_cli_session(
            model_state_key("dsh"), state_without_default
        )
        cleared2 = await call("DELETE", "/api/v1/agent/model-selection", env.owner_identity)
        assert cleared2.status_code == 200, cleared2.text
        item5 = await env.publish_and_claim("no-default-polluted")
        fifth = await env.listener._run_session(item5)
        assert fifth is not None and fifth.outcome == "acted"
        sid_after_no_default = decode_record(
            await env.listener.client.cli_session("acp:dsh")
        ).session_id
        assert sid_after_no_default and sid_after_no_default != sid_polluted2

        calls = _calls(calls_path)
        prompt_models = [line for line in calls if line.startswith("prompt-model|")]
        assert prompt_models == [
            "prompt-model|" + default,
            "prompt-model|" + custom,
            "prompt-model|" + default,
            "prompt-model|" + custom,
            "prompt-model|" + default,
        ]
        assert calls.count("session/new") == 3
        view = _fact((await api_client.get("/api/v1/agent/model-selection")).json())["fact"]
        assert view["selected_value"] is None
        assert view["observed_current"]["value"] == default


@pytest.mark.asyncio(loop_scope="session")
async def test_listener_dsh_clear_override_after_listener_restart_resets_from_persisted_state(
    api_client, monkeypatch, tmp_path
) -> None:
    """本地默认只靠服务端 `am:` 旁路状态跨 Listener 进程重启保留，清理覆盖仍能重置旧会话。"""
    from app.agent.listener.acp.native_runtime import close_native_acp_runtimes

    monkeypatch.setenv("ARENA_FAKE_DSH_MODE", "usage")
    calls_path = tmp_path / "fake-calls.jsonl"
    monkeypatch.setenv("ARENA_FAKE_DSH_CALLS", str(calls_path))
    monkeypatch.setenv("ARENA_FAKE_DSH_STATE", str(tmp_path / "fake-dsh-state.json"))
    wrapper = _wrapper(tmp_path)
    custom = '["custom-gateway","my-custom-model"]'
    default = '["deepseek-official","deepseek-v4-flash"]'
    async with _dsh_listener_env(
        api_client, monkeypatch, tmp_path, acp_command=str(wrapper), snapshot=True
    ) as env:
        async def call(method: str, path: str, identity: Any, **kwargs: Any):
            app.dependency_overrides[require_agent] = lambda: identity
            try:
                return await api_client.request(method, path, **kwargs)
            finally:
                app.dependency_overrides[require_agent] = lambda: env.identity

        first = await env.listener._run_session(env.item)
        assert first is not None and first.outcome == "acted"
        first_sid = decode_record(
            await env.listener.client.cli_session("acp:dsh")
        ).session_id
        selected = await call(
            "PUT", "/api/v1/agent/model-selection", env.owner_identity,
            json={"value": custom},
        )
        assert selected.status_code == 200, selected.text
        item2 = await env.publish_and_claim("override")
        second = await env.listener._run_session(item2)
        assert second is not None and second.outcome == "acted"

        # 进程重启：关闭常驻 ACP runtime；旧会话的覆盖值由 fake 持久状态保留。
        await close_native_acp_runtimes()
        cleared = await call("DELETE", "/api/v1/agent/model-selection", env.owner_identity)
        assert cleared.status_code == 200, cleared.text
        item3 = await env.publish_and_claim("restart-follow-local")
        third = await env.listener._run_session(item3)
        assert third is not None and third.outcome == "acted"

        assert decode_record(
            await env.listener.client.cli_session("acp:dsh")
        ).session_id == first_sid
        calls = _calls(calls_path)
        prompt_models = [line for line in calls if line.startswith("prompt-model|")]
        assert prompt_models == [
            "prompt-model|" + default,
            "prompt-model|" + custom,
            "prompt-model|" + default,
        ]
        assert calls.count("session/new") == 1
        assert calls.count("session/set_config_option") == 2
        view = _fact((await api_client.get("/api/v1/agent/model-selection")).json())["fact"]
        assert view["selected_value"] is None
        assert view["observed_current"]["value"] == default


@pytest.mark.asyncio(loop_scope="session")
async def test_dsh_listener_env_serializes_concurrent_session_scope(
    api_client, monkeypatch, tmp_path
) -> None:
    """并发进入夹具 session_scope 的请求必须排队，而不是同时踩同一个 session。

    这是 item 192 的现场形态，用 gather 把它从「慢机器上偶尔」变成「每次必然」：
    两个取消轮询 GET 与一个流式 POST 同时打进来。旧写法（`scope()` 直接 yield 同一个
    session）在第二条并发请求上就会抛
    `InvalidRequestError: This session is provisioning a new connection; concurrent
    operations are not permitted`，随后同事务里的后续操作再抛 `PendingRollbackError`。
    """
    monkeypatch.setenv("ARENA_FAKE_DSH_MODE", "usage")
    wrapper = _wrapper(tmp_path)
    async with _dsh_listener_env(
        api_client, monkeypatch, tmp_path, acp_command=str(wrapper)
    ) as env:
        batch = f"turn-run-{env.item['run_id']}"
        results = await asyncio.gather(
            api_client.get(f"/api/v1/turns/{batch}/cancel"),
            api_client.post(
                f"/api/v1/turns/{batch}/events",
                json={"events": [{
                    "kind": "text",
                    "payload": {"text": "并发探针"},
                    "source_event_id": f"{env.item['run_id']}:text:probe",
                }]},
            ),
            api_client.get(f"/api/v1/turns/{batch}/cancel"),
            return_exceptions=True,
        )
        # 先断言「没被打断」，再断言探针本身成立：回退夹具时报出来的应当是并发错误本身。
        # 阈值取 4xx 而不是 5xx：取消轮询接口回归成 404/403 同样是夹具把会话弄坏了。
        broken = [
            r for r in results
            if isinstance(r, BaseException)
            or getattr(r, "status_code", 0) >= 400
        ]
        assert not broken, f"并发请求把共享会话打断了：{[repr(r)[:200] for r in broken]}"
        # 三个响应逐条 200：两个取消 GET + 一个写事件 POST，任一返回别的码都算回归。
        codes = [r.status_code for r in results]
        assert codes == [200, 200, 200], f"并发请求的响应码不是三个 200：{codes}"
        # 三个请求确实同时在飞（否则这条用例什么都没测）。
        assert env.gate.peak_inflight >= 2, env.gate.peak_inflight
        # 写请求真的落了库（排队不是把请求吞掉）。
        assert await env.scalar(
            text("SELECT count(*) FROM agent_conversation_events WHERE batch_id=:b"),
            {"b": batch},
        ) == 1


@pytest.mark.asyncio(loop_scope="session")
async def test_listener_dsh_acp_streaming_turn_survives_cancel_polling(
    api_client, monkeypatch, tmp_path
) -> None:
    """一轮真实流式正文 + 取消轮询并发：正文一条不少，run_record 照常落库。

    现场是「轮次超过 1 秒就会撞上」：`watch_cancel` 每 `CANCEL_POLL_SECONDS`（1s）
    GET 一次取消状态，reader 任务按 session/update 逐段 POST 正文。这里把轮次拉长
    （fake 分段吐正文）并把轮询调密，等价于慢容器里的一轮长回答——注入的是时序，
    不是产品逻辑。断言看「落库的正文拼起来等于 fake 发的全部正文」：`TurnWriter`
    发送失败只记日志并落本地 outbox，所以服务端少一行就是会话被打断的直接证据。
    """
    from app.agent.listener.acp import native_runtime, transport

    monkeypatch.setenv("ARENA_FAKE_DSH_MODE", "stream")
    chunks = 20
    monkeypatch.setenv("ARENA_FAKE_DSH_STREAM_CHUNKS", str(chunks))
    monkeypatch.setenv("ARENA_FAKE_DSH_STREAM_GAP", "0.03")
    monkeypatch.setattr(native_runtime, "CANCEL_POLL_SECONDS", 0.01)
    monkeypatch.setattr(transport, "CANCEL_POLL_SECONDS", 0.01)
    wrapper = _wrapper(tmp_path)
    async with _dsh_listener_env(
        api_client, monkeypatch, tmp_path, acp_command=str(wrapper)
    ) as env:
        outcome = await env.listener._run_session(env.item)
        assert outcome is not None and outcome.outcome == "acted"

        batch = f"turn-run-{env.item['run_id']}"
        streamed = await env.scalar(
            text(
                "SELECT string_agg(payload->>'text', '' ORDER BY sequence) "
                "FROM agent_conversation_events WHERE batch_id=:b AND kind='text'"
            ),
            {"b": batch},
        )
        expected = "".join(f"[c{i:02d}]" + "x" * 420 for i in range(chunks))
        assert streamed == expected, (
            f"流式正文缺段：期望 {len(expected)} 字，实际 "
            f"{0 if streamed is None else len(streamed)} 字"
        )

        run = await env.run_row(env.item["run_id"])
        assert run.state == "ok" and run.outcome == "acted"
        assert run.context_used == 4321 and run.context_size == 131072
        # 这一轮确实撞上了并发（不是「什么都没并发所以没坏」）。`contended` 的绝对值强依赖
        # 机器负载（同容器同库换个时间点能从十几跳到四十以上），所以断言只要求「出现过」。
        assert env.gate.peak_inflight >= 2 and env.gate.contended >= 1, (
            f"探针没有造成并发：peak={env.gate.peak_inflight} "
            f"contended={env.gate.contended}"
        )


@pytest.mark.asyncio(loop_scope="session")
async def test_dsh_listener_env_recovers_session_after_aborted_request(
    api_client, monkeypatch, tmp_path
) -> None:
    """一个使用者把事务打断后，下一个使用者不该被连着带走（夹具的自愈）。

    生产里每个请求自带 session_scope，失败就回滚自己；夹具共用一个 session，旧写法
    不做回滚，于是「某个请求在事务里报错」会让后面每个请求只剩 PendingRollbackError。
    这里用一条注定失败的 SQL 造出该状态（等价于路由内的报错），再要求后续请求照常。
    """
    from sqlalchemy.exc import DBAPIError

    monkeypatch.setenv("ARENA_FAKE_DSH_MODE", "usage")
    wrapper = _wrapper(tmp_path)
    async with _dsh_listener_env(
        api_client, monkeypatch, tmp_path, acp_command=str(wrapper)
    ) as env:
        batch = f"turn-run-{env.item['run_id']}"
        with pytest.raises(DBAPIError):
            async with env.scope() as session:
                await session.execute(text("SELECT * FROM no_such_table_item_192"))
        # 自愈不在「这次」取用里做（残局留给**下一次** `use()` 在 yield 之前回滚，见
        # `_SessionGate.use`），所以此刻计数仍为 0——它断的是「还没触发过自愈」，不是自愈失败。
        assert env.gate.recovered == 0

        assert await env.scalar(text("SELECT 1")) == 1
        assert env.gate.recovered == 1
        follow = await api_client.get(f"/api/v1/turns/{batch}/cancel")
        assert follow.status_code == 200, follow.text


@pytest.mark.asyncio(loop_scope="session")
async def test_dsh_listener_env_allows_nested_reentry_in_same_task(
    api_client, monkeypatch, tmp_path
) -> None:
    """同一个 task 嵌套取用共享 session 不能自锁（`_SessionGate` 的同 task 重入放行）。

    真实形态是嵌套调用 `session_scope`：外层已经占着这条连接，闸门若「见锁就等」（裸
    `asyncio.Lock`），内层就是在等外层自己释放——同一条线自己等自己。这里在同一个 task 里
    套两层 `scope()`，并用 `asyncio.timeout` 兜住：重入放行被去掉时这条用例是**超时变红**，
    而不是把整轮测试挂死。`depth` 计数器就是给这条用例读的——它证明内层走的是重入分支。

    标 `loop_scope="session"` 而不是按 `docs/testing.md` §六「测并发就自己开独立循环」：
    夹具的隔离只在同一条连接、同一个事件循环里成立，另起循环就连不上本轮 setup 的未提交数据；
    本用例测的是同一循环内的嵌套/交错，不是跨循环并发。
    """
    nest_timeout_seconds = 15.0
    monkeypatch.setenv("ARENA_FAKE_DSH_MODE", "usage")
    wrapper = _wrapper(tmp_path)
    async with _dsh_listener_env(
        api_client, monkeypatch, tmp_path, acp_command=str(wrapper)
    ) as env:
        gate = env.gate
        batch = f"turn-run-{env.item['run_id']}"

        async with env.scope() as outer:
            assert gate.depth == 1, f"外层取用后 depth 应为 1（说明没走 gate.use）：{gate.depth}"
            try:
                async with asyncio.timeout(nest_timeout_seconds):
                    async with env.scope() as inner:
                        assert inner is outer, "嵌套取用拿到了另一个 session"
                        assert gate.depth == 2, f"内层没走同 task 重入分支：depth={gate.depth}"
                        await inner.execute(text("SELECT 1"))
                    assert gate.depth == 1, f"内层退出后深度没归位：depth={gate.depth}"
            except TimeoutError:
                pytest.fail(
                    "同一 task 嵌套取用被自己的锁挡住了——同 task 重入放行"
                    "（`_SessionGate._acquire` 的 owner 判断）失效会死锁在这里"
                )
        assert gate.depth == 0, f"外层退出后深度没归零：depth={gate.depth}"
        # 重入是放行而不是排队：同 task 嵌套不该计入跨 task 竞争，也不该触发自愈。
        assert gate.contended == 0, f"同 task 重入不该计入跨 task 排队：contended={gate.contended}"
        assert gate.recovered == 0, f"重入不该触发自愈回滚：recovered={gate.recovered}"
        # 闸门状态没被嵌套弄坏：后续真实请求照常走到同一个 session。
        resp = await api_client.get(f"/api/v1/turns/{batch}/cancel")
        assert resp.status_code == 200, resp.text
        assert await env.scalar(text("SELECT 1")) == 1
