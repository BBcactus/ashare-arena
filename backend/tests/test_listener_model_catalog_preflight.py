"""模型目录预检（item 551）：能力门控 fake ACP + Listener 编排 + 线上 API 观测/刷新契约。

fake adapter 只复刻 Claude/Codex 实测的公开形状：`initialize` 广告
`agentCapabilities.sessionCapabilities.options = {}`，`session/options {cwd, mcpServers: []}`
返回 `configOptions`；不建会话、不 prompt。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.api import routes as agent_routes
from app.agent.domain.model_selection import (
    OBSERVED_SOURCE_PREFLIGHT,
    OBSERVED_SOURCE_TURN,
    PREFLIGHT_CAPABILITY,
)
from app.agent.listener import daemon as listener_mod
from app.agent.listener.acp import preflight as preflight_mod
from app.identity.api import user_routes as identity_user_routes
from app.identity.api.deps import require_agent
from app.identity.domain.models import (
    Agent,
    AgentEngine,
    AgentStatus,
    AutoLevel,
    Mandate,
)
from app.main import app
from app.shared.infra.db import get_engine
from tests.identity_fixtures import user_uuid

_FAKE_ADAPTER = r"""
import json, os, sys

mode = os.environ.get("FAKE_PREFLIGHT_MODE", "options")
calls_path = os.environ.get("FAKE_PREFLIGHT_CALLS")
params_path = os.environ.get("FAKE_PREFLIGHT_PARAMS")


def log_call(name):
    if calls_path:
        with open(calls_path, "a", encoding="utf-8") as fh:
            fh.write(name + "\n")


def send(obj):
    print(json.dumps(obj), flush=True)


CONFIGS = [
    {
        "id": "model", "name": "Model", "category": "model", "type": "select",
        "currentValue": '["provider","default-model"]',
        "options": [
            {"group": "provider", "name": "Provider", "options": [
                {"value": '["provider","default-model"]', "name": "Default Model"},
                {"value": '["provider","custom-model"]', "name": "Custom Model"},
            ]},
        ],
    },
    {
        "id": "reasoning_effort", "name": "Reasoning effort",
        "category": "thought_level", "type": "select", "currentValue": "medium",
        "options": [{"value": "medium", "name": "Medium"}, {"value": "high", "name": "High"}],
    },
]

if mode == "exit":
    sys.exit(3)

for raw in sys.stdin:
    msg = json.loads(raw)
    method = msg.get("method")
    mid = msg.get("id")
    if method:
        log_call(method)
    if method == "initialize":
        if mode == "auth_init":
            send({"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32000, "message": "Authentication required: run login"}})
            continue
        caps = {"loadSession": False}
        if mode != "no_options":
            caps["sessionCapabilities"] = {"options": {}}
        auth = [{"id": "api-key", "name": "API key"}] if mode == "auth_methods" else []
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": 1, "authMethods": auth,
            "agentCapabilities": caps, "agentInfo": {"name": "fake-preflight"},
        }})
    elif method == "session/options":
        if params_path:
            with open(params_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(msg.get("params"), ensure_ascii=False) + "\n")
        if mode == "timeout":
            continue
        if mode == "unsupported":
            send({"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32601, "message": "Method not found"}})
            continue
        if mode == "auth_options":
            send({"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32000, "message": "Authentication required"}})
            continue
        if mode == "rpc_error":
            send({"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32603, "message": "Internal error"}})
            continue
        if mode == "no_config":
            send({"jsonrpc": "2.0", "id": mid, "result": {"modes": {}}})
            continue
        if mode == "empty_config":
            send({"jsonrpc": "2.0", "id": mid, "result": {"configOptions": []}})
            continue
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "configOptions": CONFIGS, "modes": {}}})
    elif method == "session/new":
        log_call("UNEXPECTED-session/new")
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
"""


def _write_wrapper(tmp_path: Path) -> Path:
    script = tmp_path / "fake_preflight_adapter.py"
    script.write_text(_FAKE_ADAPTER, encoding="utf-8")
    if os.name == "nt":
        wrapper = tmp_path / "fake-preflight.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        wrapper = tmp_path / "fake-preflight"
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8"
        )
        wrapper.chmod(0o755)
    return wrapper


def _calls(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line]


# -- 策略/能力门控 ----------------------------------------------------------


def test_preflight_enabled_matrix_and_mode_normalization() -> None:
    assert preflight_mod.normalize_preflight_mode("ON") == "on"
    assert preflight_mod.normalize_preflight_mode("") == "auto"
    assert preflight_mod.normalize_preflight_mode("bogus") == "auto"
    # auto：仅 codex（Claude 实测跑 SessionStart hooks，不默认触发）；DSH 永不预检。
    assert preflight_mod.preflight_enabled("codex", "auto") is True
    assert preflight_mod.preflight_enabled("claude", "auto") is False
    assert preflight_mod.preflight_enabled("dsh", "auto") is False
    assert preflight_mod.preflight_enabled("dsh", "on") is False
    # 显式 on 才对 Claude 开；off 全关；cli 传输不走 ACP 不开。
    assert preflight_mod.preflight_enabled("claude", "on") is True
    assert preflight_mod.preflight_enabled("codex", "off") is False
    assert preflight_mod.preflight_enabled("claude", "off") is False
    assert preflight_mod.preflight_enabled("codex", "auto", transport="cli") is False
    assert preflight_mod.preflight_enabled("codex", "on", transport="acp") is True


def test_resolve_preflight_command_uses_configured_then_env(tmp_path: Path) -> None:
    wrapper = tmp_path / "adapter-cmd"
    wrapper.write_text("", encoding="utf-8")
    assert preflight_mod.resolve_preflight_command(
        "codex", configured=str(wrapper)
    ) == (str(wrapper),)
    assert preflight_mod.resolve_preflight_command(
        "claude", env={"ARENA_ACP_CLAUDE": str(wrapper)}
    ) == (str(wrapper),)
    assert preflight_mod.resolve_preflight_command("dsh", configured=str(wrapper)) is None
    assert preflight_mod.resolve_preflight_command(
        "codex", env={"ARENA_ACP_CODEX": str(tmp_path / "missing")}
    ) is None


# -- 真实子进程 fake ACP 预检 -------------------------------------------------


@pytest.mark.asyncio(loop_scope="session")
async def test_probe_options_reports_normalized_catalog_without_creating_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wrapper = _write_wrapper(tmp_path)
    calls_path = tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_PREFLIGHT_CALLS", str(calls_path))
    monkeypatch.setenv("FAKE_PREFLIGHT_MODE", "options")

    result = await preflight_mod.probe_session_options(
        command=(str(wrapper),), cwd=tmp_path, timeout=10.0
    )
    assert result.outcome == "ok" and result.observed is True
    assert result.reportable is True
    assert result.duration_s >= 0
    ids = [item["id"] for item in result.config_options]
    assert ids == ["model", "reasoning_effort"]
    model = result.config_options[0]
    assert model["type"] == "select" and model["category"] == "model"
    assert model["values"] == ['["provider","custom-model"]', '["provider","default-model"]']
    assert len(model["options"]) == 1 and model["options"][0]["group"] == "provider"
    assert _calls(calls_path) == ["initialize", "session/options"]


@pytest.mark.asyncio(loop_scope="session")
async def test_probe_session_options_sends_isolation_meta_only_for_claude(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wrapper = _write_wrapper(tmp_path)
    params_path = tmp_path / "params.jsonl"
    monkeypatch.setenv("FAKE_PREFLIGHT_PARAMS", str(params_path))
    monkeypatch.setenv("FAKE_PREFLIGHT_MODE", "options")

    claude = await preflight_mod.probe_session_options(
        command=(str(wrapper),), cwd=tmp_path, cli="claude", timeout=10.0
    )
    assert claude.outcome == "ok"
    claude_params = json.loads(params_path.read_text(encoding="utf-8").splitlines()[0])
    assert claude_params["_meta"] == {
        "claudeCode": {
            "options": {"settings": {"disableAllHooks": True}, "strictMcpConfig": True}
        }
    }

    params_path.unlink()
    codex = await preflight_mod.probe_session_options(
        command=(str(wrapper),), cwd=tmp_path, cli="codex", timeout=10.0
    )
    assert codex.outcome == "ok"
    codex_params = json.loads(params_path.read_text(encoding="utf-8").splitlines()[0])
    assert "_meta" not in codex_params


@pytest.mark.asyncio(loop_scope="session")
async def test_probe_auth_methods_nonempty_is_not_rejected_but_auth_errors_are(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """对齐 #547：initialize.authMethods 非空不等于拒（Codex 实测有 2 项），认证错误才拒。"""
    wrapper = _write_wrapper(tmp_path)
    monkeypatch.setenv("FAKE_PREFLIGHT_MODE", "auth_methods")
    ok = await preflight_mod.probe_session_options(
        command=(str(wrapper),), cwd=tmp_path, timeout=10.0
    )
    assert ok.outcome == "ok" and ok.reportable is True

    for mode in ("auth_init", "auth_options"):
        monkeypatch.setenv("FAKE_PREFLIGHT_MODE", mode)
        denied = await preflight_mod.probe_session_options(
            command=(str(wrapper),), cwd=tmp_path, timeout=10.0
        )
        assert denied.outcome == "auth_required", (mode, denied)
        assert denied.reportable is False and denied.config_options == []


@pytest.mark.asyncio(loop_scope="session")
async def test_probe_passes_when_adapter_does_not_advertise_options(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wrapper = _write_wrapper(tmp_path)
    calls_path = tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_PREFLIGHT_CALLS", str(calls_path))
    monkeypatch.setenv("FAKE_PREFLIGHT_MODE", "no_options")
    result = await preflight_mod.probe_session_options(
        command=(str(wrapper),), cwd=tmp_path, timeout=10.0
    )
    assert result.outcome == "unsupported" and result.reportable is False
    assert result.config_options == [] and result.observed is False
    # 未广告 options 就绝不发 session/options，更不 session/new。
    assert _calls(calls_path) == ["initialize"]


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("mode", "outcome"),
    [
        ("unsupported", "unsupported"),
        ("rpc_error", "error"),
        ("no_config", "no_config_options"),
        ("empty_config", "no_config_options"),
        ("exit", "error"),
    ],
)
async def test_probe_failures_are_never_reportable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str, outcome: str
) -> None:
    wrapper = _write_wrapper(tmp_path)
    monkeypatch.setenv("FAKE_PREFLIGHT_MODE", mode)
    result = await preflight_mod.probe_session_options(
        command=(str(wrapper),), cwd=tmp_path, timeout=10.0
    )
    assert result.outcome == outcome, result
    assert result.reportable is False and result.config_options == []


@pytest.mark.asyncio(loop_scope="session")
async def test_probe_timeout_does_not_hang_or_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wrapper = _write_wrapper(tmp_path)
    monkeypatch.setenv("FAKE_PREFLIGHT_MODE", "timeout")
    started = time.monotonic()
    result = await preflight_mod.probe_session_options(
        command=(str(wrapper),), cwd=tmp_path, timeout=0.6
    )
    elapsed = time.monotonic() - started
    assert result.outcome == "timeout", result
    assert result.reportable is False and result.config_options == []
    assert elapsed < 10.0


# -- Listener 编排（假 client，不建库） ---------------------------------------


class _FakeClient:
    def __init__(self) -> None:
        self.reports: list[dict[str, Any]] = []
        self.heartbeats: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.heartbeat_payload: dict[str, Any] | None = None
        self.closed = False
        self._on_heartbeat: Any = None

    async def report_model_options(self, **kwargs: Any) -> None:
        self.reports.append(kwargs)

    async def heartbeat(
        self,
        active_runs: Any = (),
        run_tokens: Any = None,
        skill_version: str = "",
        *,
        model_catalog_preflight: bool = False,
        model_catalog_refresh_ack_at: float | None = None,
        local_state: Any = None,
    ) -> dict[str, Any] | None:
        self.heartbeats.append(
            (
                (active_runs, run_tokens, skill_version),
                {
                    "model_catalog_preflight": model_catalog_preflight,
                    "model_catalog_refresh_ack_at": model_catalog_refresh_ack_at,
                },
            )
        )
        if self._on_heartbeat is not None:
            self._on_heartbeat()
        return dict(self.heartbeat_payload) if self.heartbeat_payload is not None else {}

    async def aclose(self) -> None:
        self.closed = True


def _make_listener(
    tmp_path: Path,
    *,
    cli: str = "codex",
    mode: str = "auto",
    acp_command: str = "",
) -> tuple[listener_mod.Listener, _FakeClient]:
    listener = listener_mod.Listener(
        listener_mod.ListenerConfig(
            base_url="http://test",
            api_key="",
            agent_id="00000000-0000-0000-0000-000000000551",
            cli=cli,
            workdir=tmp_path,
            transport="auto",
            acp_command=acp_command,
            model_catalog_preflight=mode,
            auto_update=False,
            skill_sync=False,
            use_sse=False,
        )
    )
    fake = _FakeClient()
    listener.client = fake  # type: ignore[assignment]
    listener.config.agent_dir.mkdir(parents=True, exist_ok=True)
    return listener, fake


async def _wait_preflight(listener: listener_mod.Listener) -> None:
    task = listener._preflight_task
    assert task is not None
    await asyncio.wait_for(task, 15.0)


@pytest.mark.asyncio(loop_scope="session")
async def test_listener_startup_preflight_reports_codex_options_with_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wrapper = _write_wrapper(tmp_path)
    monkeypatch.setenv("FAKE_PREFLIGHT_MODE", "options")
    listener, fake = _make_listener(tmp_path, cli="codex", acp_command=str(wrapper))
    assert listener._model_catalog_preflight_ready() is True
    listener._schedule_model_catalog_preflight(trigger="startup")
    await _wait_preflight(listener)
    assert len(fake.reports) == 1
    report = fake.reports[0]
    assert report["observed"] is True
    assert report["transport"] == "acp" and report["cli"] == "codex"
    assert report["source"] == OBSERVED_SOURCE_PREFLIGHT
    assert isinstance(report["at"], float)
    assert [c["id"] for c in report["config_options"]] == ["model", "reasoning_effort"]


@pytest.mark.asyncio(loop_scope="session")
async def test_listener_default_auto_skips_claude_and_dsh_never_preflights(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wrapper = _write_wrapper(tmp_path)
    monkeypatch.setenv("FAKE_PREFLIGHT_MODE", "options")
    claude, claude_client = _make_listener(
        tmp_path / "claude", cli="claude", mode="auto", acp_command=str(wrapper)
    )
    assert claude._model_catalog_preflight_ready() is False
    claude._schedule_model_catalog_preflight(trigger="startup")
    assert claude._preflight_task is None and claude_client.reports == []

    dsh, dsh_client = _make_listener(
        tmp_path / "dsh", cli="dsh", mode="on", acp_command=str(wrapper)
    )
    assert dsh._model_catalog_preflight_ready() is False
    dsh._schedule_model_catalog_preflight(trigger="startup")
    assert dsh._preflight_task is None and dsh_client.reports == []

    # 显式 on 才对 Claude 开（知情接受 hooks 副作用）。
    claude_on, claude_on_client = _make_listener(
        tmp_path / "claude-on", cli="claude", mode="on", acp_command=str(wrapper)
    )
    claude_on._schedule_model_catalog_preflight(trigger="startup")
    await _wait_preflight(claude_on)
    assert len(claude_on_client.reports) == 1
    assert claude_on_client.reports[0]["cli"] == "claude"


@pytest.mark.asyncio(loop_scope="session")
async def test_listener_failed_or_unsupported_preflight_reports_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wrapper = _write_wrapper(tmp_path)
    # 超时（30s 上限）由 probe 层测试覆盖，这里只验 adapter 明确失败/不支持不调用上报。
    for mode in ("no_options", "auth_init", "auth_options", "unsupported", "rpc_error", "no_config"):
        monkeypatch.setenv("FAKE_PREFLIGHT_MODE", mode)
        listener, fake = _make_listener(
            tmp_path / mode, cli="codex", mode="auto", acp_command=str(wrapper)
        )
        # 失败不上报、不清空：原有观测保留全靠「不调用 report_model_options」。
        listener._schedule_model_catalog_preflight(trigger="startup")
        await _wait_preflight(listener)
        assert fake.reports == [], (mode, fake.reports)


@pytest.mark.asyncio(loop_scope="session")
async def test_listener_busy_defers_and_refresh_flow_acks_after_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wrapper = _write_wrapper(tmp_path)
    monkeypatch.setenv("FAKE_PREFLIGHT_MODE", "options")
    listener, fake = _make_listener(tmp_path, cli="codex", acp_command=str(wrapper))

    # 有心跳刷新请求但正有一轮在跑：延后，不并发起 adapter。
    listener._observe_model_catalog_refresh({"model_catalog_refresh_at": 1234.0})
    assert listener._pending_refresh_request == 1234.0
    listener._active_runs[1] = time.monotonic()
    listener._schedule_model_catalog_preflight(trigger="refresh")
    assert listener._preflight_task is None
    assert fake.reports == []
    listener._active_runs.clear()

    # 空 idle 后执行：上报来源为预检，并确认已处理到 1234.0。
    listener._schedule_model_catalog_preflight(trigger="refresh")
    await _wait_preflight(listener)
    assert len(fake.reports) == 1
    assert fake.reports[0]["source"] == OBSERVED_SOURCE_PREFLIGHT
    assert listener._preflight_refresh_ack == 1234.0
    assert listener._pending_refresh_request is None

    # 旧请求（<= 已确认时间戳）不回退、不重复触发；冷却内刷新不再跑。
    listener._observe_model_catalog_refresh({"model_catalog_refresh_at": 1200.0})
    assert listener._pending_refresh_request is None
    listener._observe_model_catalog_refresh({"model_catalog_refresh_at": 1300.0})
    assert listener._pending_refresh_request == 1300.0
    listener._schedule_model_catalog_preflight(trigger="refresh")
    assert listener._preflight_task is not None
    await _wait_preflight(listener)
    # 上次刚跑完（<60s）→ 冷却中不跑；pending 保留到冷却过期后的心跳重试。
    assert len(fake.reports) == 1
    assert listener._pending_refresh_request == 1300.0
    assert listener._preflight_refresh_ack == 1234.0

    # 非法刷新时间戳（bool/NaN/负数/无限）一律忽略。
    for bad in (True, float("nan"), float("inf"), -1.0, "1234", None):
        listener._pending_refresh_request = None
        listener._observe_model_catalog_refresh({"model_catalog_refresh_at": bad})
        assert listener._pending_refresh_request is None, bad


@pytest.mark.asyncio(loop_scope="session")
async def test_listener_heartbeat_loop_sends_capability_ack_and_observes_refresh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(listener_mod, "HEARTBEAT_SECONDS", 0.01)
    listener, fake = _make_listener(
        tmp_path, cli="codex", mode="auto", acp_command=""
    )
    # 只验证心跳编码：替换调度为空操作，避免起真实 adapter。
    monkeypatch.setattr(listener, "_maybe_sync_skill", lambda *a, **k: asyncio.sleep(0))
    monkeypatch.setattr(listener, "_schedule_model_catalog_preflight", lambda **_: None)
    requests: list[float] = []

    def on_heartbeat() -> None:
        if len(fake.heartbeats) == 1:
            requests.append(1.0)
            listener._observe_model_catalog_refresh({"model_catalog_refresh_at": 4321.0})
        elif len(fake.heartbeats) >= 2:
            listener.stop()

    fake._on_heartbeat = on_heartbeat
    listener._preflight_refresh_ack = 4000.0
    await asyncio.wait_for(listener._heartbeat_loop(), 5.0)
    _first_args, first_kwargs = fake.heartbeats[0]
    assert first_kwargs["model_catalog_preflight"] is True
    assert first_kwargs["model_catalog_refresh_ack_at"] == 4000.0
    _second_args, second_kwargs = fake.heartbeats[1]
    assert second_kwargs["model_catalog_refresh_ack_at"] == 4000.0
    assert listener._pending_refresh_request == 4321.0


# -- 真库 API 契约：来源、旧观测不覆盖、刷新入口审计/限频、心跳确认 ----------


def _fact(payload: dict[str, Any]) -> dict[str, Any]:
    return payload.get("data", payload)


@asynccontextmanager
async def _model_selection_api_env(api_client, monkeypatch: pytest.MonkeyPatch):
    tag = f"model-preload-{uuid4().hex}"
    owner_id = user_uuid(552)
    async with get_engine().connect() as conn:
        transaction = await conn.begin()
        session = AsyncSession(
            bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False
        )

        @asynccontextmanager
        async def scope():
            yield session

        monkeypatch.setattr(agent_routes, "session_scope", scope)
        monkeypatch.setattr(identity_user_routes, "session_scope", scope)
        try:
            principal = await session.scalar(
                text(
                    "INSERT INTO principal (kind, display_name) VALUES ('agent', :tag) RETURNING id"
                ),
                {"tag": tag},
            )
            agent = await session.scalar(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, "
                    "owner_user_id, status) VALUES (:pid, :tag, '', :tag, :owner, 'active') "
                    "RETURNING id"
                ),
                {"pid": principal, "tag": tag, "owner": owner_id},
            )
            bound_agent = Agent(
                id=agent,
                principal_id=principal,
                name=tag,
                role="",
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
                engine=AgentEngine.CODEX,
                owner_user_id=owner_id,
            )
            principal_obj = SimpleNamespace(id=principal)
            identity = SimpleNamespace(
                agent=bound_agent,
                principal=principal_obj,
                api_key_id=9,
                user_id=None,
                is_owner=False,
            )
            owner_identity = SimpleNamespace(
                agent=bound_agent,
                principal=principal_obj,
                api_key_id=None,
                user_id=owner_id,
                is_owner=True,
            )
            monkeypatch.setitem(app.dependency_overrides, require_agent, lambda: identity)

            def set_identity(identity_obj: Any) -> None:
                app.dependency_overrides[require_agent] = lambda: identity_obj

            async def add_listener_capabilities(caps: list[str]) -> None:
                await session.execute(
                    text(
                        "INSERT INTO bridge_channel(agent_id, kind, capabilities) "
                        "VALUES (:agent, 'listener', CAST(:caps AS jsonb))"
                    ),
                    {"agent": agent, "caps": __import__("json").dumps(caps)},
                )

            async def audit_rows(action: str) -> list[Any]:
                result = await session.execute(
                    text(
                        "SELECT actor_type, actor_id, subject_type, subject_id, result, detail "
                        "FROM audit_log WHERE action=:action AND subject_id=:agent ORDER BY id"
                    ),
                    {"action": action, "agent": str(agent)},
                )
                return list(result)

            async def db_row() -> Any:
                return (
                    await session.execute(
                        text(
                            "SELECT selected_value, config_options, config_options_observed, "
                            "observed_at, observed_source, refresh_requested_at, refresh_acked_at "
                            "FROM agent_model_selection WHERE agent_id=:agent"
                        ),
                        {"agent": agent},
                    )
                ).one_or_none()

            yield SimpleNamespace(
                session=session,
                agent=agent,
                identity=identity,
                owner_identity=owner_identity,
                set_identity=set_identity,
                add_listener_capabilities=add_listener_capabilities,
                audit_rows=audit_rows,
                db_row=db_row,
            )
        finally:
            await session.close()
            await transaction.rollback()


_CODEX_RAW = [
    {
        "id": "model",
        "name": "Model",
        "category": "model",
        "type": "select",
        "currentValue": '["openai","gpt-5-codex"]',
        "options": [
            {"value": '["openai","gpt-5-codex"]', "name": "GPT-5 Codex"},
            {"value": '["openai","gpt-5"]', "name": "GPT-5"},
        ],
    },
    {
        "id": "reasoning_effort",
        "name": "Reasoning effort",
        "category": "thought_level",
        "type": "select",
        "currentValue": "medium",
        "options": [{"value": "medium", "name": "Medium"}],
    },
]


@pytest.mark.asyncio(loop_scope="session")
async def test_api_observed_source_and_older_observation_cannot_overwrite_preflight(
    api_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _model_selection_api_env(api_client, monkeypatch) as env:
        # 首轮观测：来源默认 turn_session。
        first = await api_client.post(
            "/api/v1/agent/model-selection/observed",
            json={
                "config_options": _CODEX_RAW,
                "observed": True,
                "transport": "acp",
                "cli": "codex",
                "at": 2000.0,
            },
        )
        assert first.status_code == 200, first.text
        assert _fact(first.json())["fact"]["observed_source"] == OBSERVED_SOURCE_TURN

        # 更新的预检观测生效并记录来源。
        fresh = await api_client.post(
            "/api/v1/agent/model-selection/observed",
            json={
                "config_options": _CODEX_RAW,
                "observed": True,
                "transport": "acp",
                "cli": "codex",
                "at": 2100.0,
                "source": OBSERVED_SOURCE_PREFLIGHT,
            },
        )
        assert fresh.status_code == 200, fresh.text
        fresh_fact = _fact(fresh.json())["fact"]
        assert fresh_fact["observed_source"] == OBSERVED_SOURCE_PREFLIGHT
        assert fresh_fact["observed_at"] == 2100.0

        # 延迟到达的旧轮次（更早 observed_at、空目录 observed=false）不得覆盖/清空。
        stale = await api_client.post(
            "/api/v1/agent/model-selection/observed",
            json={
                "config_options": [],
                "observed": False,
                "transport": "acp",
                "cli": "codex",
                "at": 2050.0,
                "source": OBSERVED_SOURCE_TURN,
            },
        )
        assert stale.status_code == 200, stale.text
        assert _fact(stale.json())["fact"]["applied"] is False

        view = _fact((await api_client.get("/api/v1/agent/model-selection")).json())["fact"]
        assert view["status"] == "supported" and view["supported"] is True
        assert view["observed_source"] == OBSERVED_SOURCE_PREFLIGHT
        assert view["observed_at"] == 2100.0
        assert [m["value"] for m in view["models"]] == [
            '["openai","gpt-5-codex"]',
            '["openai","gpt-5"]',
        ]
        # 还没 listener 上报预检能力位：不能假称可手动刷新。
        assert view["preflight_supported"] is False

        bad_source = await api_client.post(
            "/api/v1/agent/model-selection/observed",
            json={"config_options": _CODEX_RAW, "observed": True, "source": "bogus"},
        )
        assert bad_source.status_code == 422

        row = await env.db_row()
        assert row.observed_source == OBSERVED_SOURCE_PREFLIGHT
        assert row.config_options_observed is True


@pytest.mark.asyncio(loop_scope="session")
async def test_api_refresh_requires_preflight_capability_is_audited_rate_limited_and_acked(
    api_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _model_selection_api_env(api_client, monkeypatch) as env:
        # 没有 listener 预检能力位：409，不落请求、不写审计。
        env.set_identity(env.owner_identity)
        denied = await api_client.post("/api/v1/agent/model-selection/refresh")
        assert denied.status_code == 409, denied.text
        assert _fact(denied.json())["detail"]["preflight_supported"] is False  # type: ignore[union-attr]
        assert await env.db_row() is None
        assert await env.audit_rows("chat.model_selection.refresh") == []

        # agent apikey 不能请求刷新（owner 权限）。
        env.set_identity(env.identity)
        forbidden = await api_client.post("/api/v1/agent/model-selection/refresh")
        assert forbidden.status_code == 403, forbidden.text
        env.set_identity(env.owner_identity)

        # 能力位已上报：登记刷新请求 + 写 owner 审计。
        await env.add_listener_capabilities(["turn_stream", PREFLIGHT_CAPABILITY])
        view = _fact((await api_client.get("/api/v1/agent/model-selection")).json())["fact"]
        assert view["preflight_supported"] is True
        assert view["refresh_pending"] is False

        requested = await api_client.post("/api/v1/agent/model-selection/refresh")
        assert requested.status_code == 200, requested.text
        fact = _fact(requested.json())["fact"]
        assert fact["refresh_pending"] is True
        assert fact["refresh_requested_at"] > 0
        requested_at = fact["refresh_requested_at"]
        assert "listener" in fact["message"]
        audits = await env.audit_rows("chat.model_selection.refresh")
        assert len(audits) == 1
        assert audits[0].actor_type == "owner" and audits[0].result == "success"
        assert audits[0].subject_type == "agent" and audits[0].subject_id == str(env.agent)
        assert audits[0].detail["cli"] == "codex"
        assert audits[0].detail["refresh_requested_at"] == requested_at

        # 60s 冷却内再次请求：429 + Retry-After，不再落审计、不覆盖请求时间戳。
        limited = await api_client.post("/api/v1/agent/model-selection/refresh")
        assert limited.status_code == 429, limited.text
        assert int(limited.headers["retry-after"]) >= 1
        assert _fact(limited.json())["code"] == "rate_limited"  # type: ignore[union-attr]
        assert len(await env.audit_rows("chat.model_selection.refresh")) == 1
        assert abs((await env.db_row()).refresh_requested_at.timestamp() - requested_at) < 0.001

        # listener 心跳拿待处理请求；回报 ack 后不再下发（refresh_pending 落回 false）。
        env.set_identity(env.identity)
        beat = await api_client.post(
            "/api/v1/agent/heartbeat",
            json={
                "endpoint": "http://listener.local",
                "version": "2.2.8",
                "capabilities": ["turn_stream", PREFLIGHT_CAPABILITY],
                "active_runs": [],
            },
        )
        assert beat.status_code == 200, beat.text
        beat_fact = _fact(beat.json())
        assert beat_fact["model_catalog_refresh_at"] is not None
        assert abs(beat_fact["model_catalog_refresh_at"] - requested_at) < 0.001

        acked = await api_client.post(
            "/api/v1/agent/heartbeat",
            json={
                "endpoint": "http://listener.local",
                "version": "2.2.8",
                "capabilities": ["turn_stream", PREFLIGHT_CAPABILITY],
                "active_runs": [],
                "model_catalog_refresh_ack_at": requested_at,
            },
        )
        assert acked.status_code == 200, acked.text
        assert _fact(acked.json())["model_catalog_refresh_at"] is None

        after_ack = _fact((await api_client.get("/api/v1/agent/model-selection")).json())["fact"]
        assert after_ack["refresh_pending"] is False
        assert after_ack["refresh_requested_at"] == requested_at
        assert (await env.db_row()).refresh_acked_at is not None

        # DSH agent 即使挂了能力位也不能刷新（不伪造刷新入口）。
        from dataclasses import replace

        dsh_owner = SimpleNamespace(
            **{
                **vars(env.owner_identity),
                "agent": replace(env.owner_identity.agent, engine=AgentEngine.DSH),
            }
        )
        env.set_identity(dsh_owner)
        dsh = await api_client.post("/api/v1/agent/model-selection/refresh")
        assert dsh.status_code == 409, dsh.text
        assert _fact(dsh.json())["detail"]["cli"] == "dsh"  # type: ignore[union-attr]


@pytest.mark.asyncio(loop_scope="session")
async def test_api_override_mode_stale_error_and_owner_audited_idempotent_clear(
    api_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _model_selection_api_env(api_client, monkeypatch) as env:
        env.set_identity(env.owner_identity)
        initial = _fact((await api_client.get("/api/v1/agent/model-selection")).json())["fact"]
        assert initial["mode"] == "follow_local"
        assert initial["selected_value"] is None and initial["override_error"] is None

        reported = await api_client.post(
            "/api/v1/agent/model-selection/observed",
            json={
                "config_options": _CODEX_RAW,
                "observed": True,
                "transport": "acp",
                "cli": "codex",
                "at": 3000.0,
            },
        )
        assert reported.status_code == 200, reported.text
        gpt5 = '["openai","gpt-5"]'
        default = '["openai","gpt-5-codex"]'
        chosen = await api_client.put("/api/v1/agent/model-selection", json={"value": gpt5})
        assert chosen.status_code == 200, chosen.text
        override = _fact(chosen.json())["fact"]
        assert override["mode"] == "override" and override["selected_value"] == gpt5
        assert override["selection_valid"] is True and override["override_error"] is None

        # agent apikey 不能清除 owner 覆盖（403，不落审计）。
        env.set_identity(env.identity)
        forbidden = await api_client.request("DELETE", "/api/v1/agent/model-selection")
        assert forbidden.status_code == 403, forbidden.text
        assert await env.audit_rows("chat.model_selection.clear") == []
        assert (await env.db_row()).selected_value == gpt5

        # 本地目录变更后不再广告已覆盖的 gpt-5：显式覆盖失效但保留，给出可操作错误。
        trimmed = [
            {
                "id": "model",
                "name": "Model",
                "category": "model",
                "type": "select",
                "currentValue": default,
                "options": [{"value": default, "name": "GPT-5 Codex"}],
            }
        ]
        env.set_identity(env.identity)
        stale_report = await api_client.post(
            "/api/v1/agent/model-selection/observed",
            json={
                "config_options": trimmed,
                "observed": True,
                "transport": "acp",
                "cli": "codex",
                "at": 3100.0,
            },
        )
        assert stale_report.status_code == 200, stale_report.text
        stale = _fact((await api_client.get("/api/v1/agent/model-selection")).json())["fact"]
        assert stale["mode"] == "override" and stale["selection_valid"] is False
        assert stale["override_error"] == {
            "code": "model_override_invalid",
            "message": "当前模型覆盖已失效，请在模型选择器重选或恢复跟随本地默认",
            "action": "reselect_or_follow_local",
            "selected_value": gpt5,
            "observed_current_value": default,
        }

        # owner 清除覆盖：回到 follow_local，保留观测缓存与目录，审计落 owner。
        env.set_identity(env.owner_identity)
        cleared_resp = await api_client.request("DELETE", "/api/v1/agent/model-selection")
        assert cleared_resp.status_code == 200, cleared_resp.text
        cleared = _fact(cleared_resp.json())["fact"]
        assert cleared["cleared"] is True and cleared["mode"] == "follow_local"
        assert cleared["selected_value"] is None and cleared["selection_valid"] is True
        assert cleared["override_error"] is None
        assert cleared["observed_current"]["value"] == default
        assert cleared["effective"]["value"] == default
        assert [m["value"] for m in cleared["models"]] == [default]
        assert cleared["pending"] is False
        assert "跟随本地默认" in cleared["message"]
        row = await env.db_row()
        assert row.selected_value is None and row.observed_at is not None
        audits = await env.audit_rows("chat.model_selection.clear")
        assert len(audits) == 1
        assert audits[0].actor_type == "owner" and audits[0].result == "success"
        assert audits[0].subject_type == "agent" and audits[0].subject_id == str(env.agent)
        assert audits[0].detail == {
            "cleared": True,
            "mode": "follow_local",
            "observed_current_value": default,
            "observed_transport": "acp",
        }

        # 再清除一次：幂等 200，cleared=False，仍写 owner 审计且不动观测。
        again_resp = await api_client.request("DELETE", "/api/v1/agent/model-selection")
        assert again_resp.status_code == 200, again_resp.text
        again = _fact(again_resp.json())["fact"]
        assert again["cleared"] is False and again["mode"] == "follow_local"
        assert again["selected_value"] is None and again["models"] == cleared["models"]
        assert "无需清除" in again["message"]
        audits_after = await env.audit_rows("chat.model_selection.clear")
        assert len(audits_after) == 2
        assert audits_after[1].actor_type == "owner" and audits_after[1].detail["cleared"] is False
