"""Protocol integration against a migrated disposable PostgreSQL database."""

import asyncio
import io
import json
import os
import socket
import subprocess
import sys
import zipfile
from datetime import date, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import uvicorn
from sqlalchemy import select, text

from app.agent.application.acp_sessions import RequestSessionRotate, ResetAcpSession
from app.agent.application.session_digest import RunSessionDigests
from app.agent.application.session_settings import ReportSessionSwitch
from app.agent.infrastructure.models import ChatMessage, RunPrompt
from app.agent.infrastructure.session_digest_repository import SqlSessionDigestRepository
from app.agent.infrastructure.sql_repository import SqlConversationRepository
from app.agent.listener import __version__ as listener_version
from app.agent.listener.acp.session_reuse import SessionRecord, encode_record, workdir_key
from app.agent.listener.config_snapshot import CURRENT_CONFIG_TITLE
from app.agent.listener.handoff import HANDOFF_TITLE
from app.identity.application.agents import IssueApiKey
from app.identity.infrastructure.models import Agent, Principal
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.main import app
from app.shared.events.infrastructure.models import Event, RunRecord, WakeQueue
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_utc


async def create_agent():
    name = f"snapshot-{uuid4().hex}"
    async with session_scope() as session:
        principal = Principal(kind="agent", display_name=name)
        session.add(principal)
        await session.flush()
        agent = Agent(principal_id=principal.id, name=name, role="趋势跟随", memory_namespace=name)
        session.add(agent)
        await session.flush()
        key, _ = await IssueApiKey(SqlIdentityRepository(session)).execute(agent_id=agent.id)
        return agent.id, {"Authorization": f"Bearer {key}"}


async def enqueue(
    agent_id, content="本轮测试指令", event_type="human.directive", origin="human", payload=None
):
    async with session_scope() as session:
        event = Event(
            type=event_type,
            subject_type="agent",
            subject_id=str(agent_id),
            payload=payload if payload is not None else {"content": content},
            dedupe_key=uuid4().hex,
            origin=origin,
            trace_id=uuid4().hex,
            as_of=now_utc(),
        )
        session.add(event)
        await session.flush()
        session.add(WakeQueue(agent_id=agent_id, event_id=event.id, run_after=now_utc()))


def section_text(bundle, key):
    """取快照里某一段的真实文本投影（按上报的 [start, end) 区间切片）。"""
    section = next(item for item in bundle["sections"] if item["key"] == key)
    return bundle["inline"][section["start"] : section["end"]]


def row_section_text(row, key):
    """落库的 prompt 行同样带 sections 与正文：按同一口径切出某一真实段。"""
    section = next(item for item in row.sections if item["key"] == key)
    return row.content[section["start"] : section["end"]]


@pytest.mark.skipif(
    os.getenv("ARENA_DISPOSABLE_TEST_DB") != "1", reason="needs a disposable migrated database"
)
@pytest.mark.asyncio(loop_scope="session")
async def test_claim_issue_replay_deliver_close(monkeypatch):
    agent_id, headers = await create_agent()
    _, other = await create_agent()
    async with session_scope() as session:
        agent = await session.get(Agent, agent_id)
        agent.capabilities_override = ["market.read"]
    await enqueue(agent_id)
    base = "http://test/api/v1"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:

        async def claim():
            result = await client.post(
                "wakes/claim", headers={**headers, "x-arena-prompt-snapshot": "1"}
            )
            result.raise_for_status()
            return result.json()["data"]["items"][0]

        item = await claim()
        run_id = item["run_id"]
        path = f"agent/runs/{run_id}/prompt"
        assert (await client.post(path, headers=other, json={})).status_code == 404
        replies = await asyncio.gather(
            *(
                client.post(path, headers=headers, json={"owner_notes": f"私人笔记{i}"})
                for i in range(4)
            )
        )
        for reply in replies:
            reply.raise_for_status()
        snapshot = replies[0].json()["data"]
        assert all(reply.json()["data"] == snapshot for reply in replies)
        from app.agent.api import mcp_server

        async def request_as_agent(method, path):
            response = await client.request(method, path.removeprefix("/api/v1/"), headers=headers)
            response.raise_for_status()
            return {"fact": response.json()["data"]}

        monkeypatch.setattr(mcp_server, "_request", request_as_agent)
        listed = {tool.name for tool in await mcp_server.server.list_tools()}
        tools_section = next(s for s in snapshot["full"]["sections"] if s["key"] == "tools")
        assert tools_section["source"] == "mcp.registry"
        rendered = snapshot["full"]["inline"][tools_section["start"] : tools_section["end"]]
        import re

        assert set(re.findall(r"^- `([^`]+)`", rendered, re.MULTILINE)) == listed
        # 工具全放开（S1）：prompt 工具段也是全量，不再按角色能力藏 order_*
        assert "order_place" in listed
        assert "趋势跟随" in snapshot["system"]
        assert "本轮测试指令" in snapshot["full"]["user"]
        assert "你记得的事" in snapshot["full"]["user"]
        assert "私人笔记" in snapshot["resume"]["user"]
        async with session_scope() as session:
            agent = await session.get(Agent, agent_id)
            agent.role = "稳健打板"
        assert (await client.post(path, headers=headers, json={})).json()["data"] == snapshot
        delivery = {
            "snapshot_id": snapshot["snapshot_id"],
            "variant": "full",
            "attempt": 0,
            "transport": "acp",
            "cli": "claude",
            "listener_version": "1.2.0",
            "outcome": "completed",
            "system_channel": "acp_session_new",
            "context_session_id": "context-1",
        }
        for _ in range(2):
            (
                await client.post(path + "/delivery", headers=headers, json=delivery)
            ).raise_for_status()
        async with session_scope() as session:
            report = (
                await session.scalars(
                    select(RunPrompt).where(RunPrompt.run_id == run_id, RunPrompt.used)
                )
            ).one()
            assert report.used and report.context_session_id == "context-1"
            assert report.content == snapshot["full"]["inline"]
            assert report.system_chars == len(snapshot["system"])
        response = await client.post(
            "agent/wake/done",
            headers=headers,
            json={"session_id": item["session_id"], "outcome": "acted", "summary": "完成"},
        )
        response.raise_for_status()
        assert (await client.post(path, headers=headers, json={})).status_code == 409
        async with session_scope() as session:
            run = (
                await session.execute(
                    select(RunRecord.prompt_claim, RunRecord.prompt_snapshot).where(
                        RunRecord.id == run_id
                    )
                )
            ).one()
            assert run.prompt_snapshot is None and run.prompt_claim is None
        failed_attempt = {
            **delivery,
            "attempt": 1,
            "variant": "resume",
            "system_channel": None,
            "outcome": "failed",
            "context_session_id": None,
        }
        late = await client.post(path + "/delivery", headers=headers, json=failed_attempt)
        late.raise_for_status()
        async with session_scope() as session:
            row = await session.get(RunPrompt, late.json()["data"]["id"])
            assert row.session_info["status"] == "failed" and not row.used
            assert row.content == snapshot["resume"]["inline"]
        # Re-queue the same wake, as a lease expiry would. Its session id stays stable.
        async with session_scope() as session:
            wake = await session.get(WakeQueue, item["wake_id"])
            wake.status = "queued"
        previous_session = item["session_id"]
        item = await claim()
        assert item["run_id"] != run_id and item["session_id"] == previous_session
        late_done = await client.post(
            "agent/wake/done",
            headers=headers,
            json={"session_id": previous_session, "expected_run_id": run_id, "outcome": "blocked"},
        )
        # 过期回执幂等拒绝：不再 409 刷噪音，也不许碰正在跑的新一轮（item 398 后续）
        assert late_done.status_code == 200, late_done.text
        late_fact = late_done.json()["data"]
        assert late_fact["run_expired"] is True and late_fact["run_closed"] is False
        async with session_scope() as session:
            current = await session.get(RunRecord, item["run_id"])
            assert current.state == "running", "过期回执不许关当前 run"
            late_wake = await session.get(WakeQueue, item["wake_id"])
            assert late_wake.status != "done", "过期回执不许把唤醒落终态"
        # 软配置变更（角色文案）不重建会话：下一轮带上旧会话记录，硬键应相同；
        # 服务端当前软配置通过 full/resume 的 current_config 动态段覆盖旧 system 文案。
        old_current_config = section_text(snapshot["full"], "current_config")
        assert old_current_config.startswith(CURRENT_CONFIG_TITLE)
        assert f"配置版本：`{snapshot['config_version']}`" in old_current_config
        assert "角色：趋势跟随" in old_current_config
        candidate_record = encode_record(
            SessionRecord(
                session_id="acp-old-soft-session-1",
                workdir=workdir_key("acp-test-workdir"),
                ended_at=1_760_000_000.0,
                stop_reason="end_turn",
                turns=2,
                context_tokens=100,
                total_tokens=200,
                rebuild_key=snapshot["rebuild_key"],
            )
        )
        new_run_path = f"agent/runs/{item['run_id']}/prompt"
        # 旧快照标识不能跨 run 混用：投递仍指向上一轮签发的 snapshot_id 必须 404。
        stale = await client.post(
            new_run_path + "/delivery", headers=headers, json=delivery
        )
        assert stale.status_code == 404
        assert stale.json()["message"] == "prompt 快照不存在"
        new = (
            await client.post(
                new_run_path,
                headers=headers,
                json={"candidate_record": candidate_record},
            )
        ).json()["data"]
        assert new["snapshot_id"] != snapshot["snapshot_id"]
        assert new["rebuild_key"] == snapshot["rebuild_key"]
        assert new["config_version"] != snapshot["config_version"]
        assert new["session_decision"] == {
            "reason": "",
            "rotate_reason": "",
            "reuse_hit": True,
        }
        # 静态 system 也按当前值重算，供真正需要重建时使用；续用轮不重注入旧 system，
        # 权威值在每轮都携带的动态 current_config 段里。
        assert "稳健打板" in new["system"]
        for variant in ("full", "resume"):
            current = section_text(new[variant], "current_config")
            assert current.startswith(CURRENT_CONFIG_TITLE)
            assert f"配置版本：`{new['config_version']}`" in current
            assert "角色：稳健打板" in current
            assert "趋势跟随" not in current
            assert "优先于会话里较早的 system / 配置 / 订阅 / 角色文案" in current
        delivery["snapshot_id"] = new["snapshot_id"]
        (
            await client.post(
                f"agent/runs/{item['run_id']}/prompt/delivery", headers=headers, json=delivery
            )
        ).raise_for_status()
        async with session_scope() as session:
            used = (
                await session.scalars(
                    select(RunPrompt).where(RunPrompt.agent_id == agent_id, RunPrompt.used)
                )
            ).all()
            assert {r.session_info["snapshot_id"] for r in used} == {
                snapshot["snapshot_id"],
                new["snapshot_id"],
            }
        # 硬授权边界变化（capabilities_override）必须改变重建键、拒绝复用并生成交接卡。
        done = await client.post(
            "agent/wake/done",
            headers=headers,
            json={"session_id": item["session_id"], "outcome": "acted", "summary": "完成"},
        )
        done.raise_for_status()
        await enqueue(agent_id, content="授权边界变化")
        hard_item = await claim()
        async with session_scope() as session:
            agent = await session.get(Agent, agent_id)
            agent.capabilities_override = ["market.read", "account.read"]
        hard = (
            await client.post(
                f"agent/runs/{hard_item['run_id']}/prompt",
                headers=headers,
                json={"candidate_record": candidate_record},
            )
        ).json()["data"]
        assert hard["snapshot_id"] != new["snapshot_id"]
        assert hard["rebuild_key"] != new["rebuild_key"]
        assert hard["session_decision"] == {
            "reason": (
                f"配置需要重建会话（{snapshot['rebuild_key']}→{hard['rebuild_key']}）"
            ),
            "rotate_reason": "",
            "reuse_hit": False,
        }
        handoff_bundle = hard["full"]
        handoff = section_text(handoff_bundle, "handoff")
        assert handoff.startswith(HANDOFF_TITLE)
        assert "为什么换：配置需要重建会话" in handoff
        # 旧会话只作为交接卡里的上一会话背景出现，不会被新 run 当作当前会话复用。
        assert "会话 `acp-old-soft…`" in handoff
        assert "角色：稳健打板" in section_text(handoff_bundle, "current_config")
        stale_after_hard = await client.post(
            f"agent/runs/{hard_item['run_id']}/prompt/delivery",
            headers=headers,
            json=delivery,
        )
        assert stale_after_hard.status_code == 404
        assert stale_after_hard.json()["message"] == "prompt 快照不存在"


@pytest.mark.skipif(
    os.getenv("ARENA_DISPOSABLE_TEST_DB") != "1", reason="needs a disposable migrated database"
)
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("directives", [True, False], ids=["offline-directives", "event-batch"])
async def test_claim_freezes_members_and_content(directives):
    agent_id, headers = await create_agent()
    headers.update({"x-arena-event-receipts": "1", "x-arena-prompt-snapshot": "1"})
    members = ["first frozen member", "second frozen member"]
    if directives:
        async with session_scope() as session:
            for n, content in enumerate(members):
                session.add(
                    ChatMessage(
                        agent_id=agent_id, role="user", batch_id=f"turn-{n}", content=content
                    )
                )
        await enqueue(agent_id)
    else:
        for content in members:
            await enqueue(agent_id, content, "risk.notice", "rule")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test/api/v1", headers=headers
    ) as client:
        response = await client.post("wakes/claim")
        response.raise_for_status()
        (item,) = response.json()["data"]["items"]
        if directives:
            assert item["batch_id"] == "turn-1"
            async with session_scope() as session:
                session.add(
                    ChatMessage(
                        agent_id=agent_id,
                        role="user",
                        batch_id="turn-later",
                        content="late directive",
                    )
                )
        else:
            assert item["event_receipts"] and len(item["event_payload"]["events"]) == 2
            async with session_scope() as session:
                event = await session.get(Event, item["event_id"])
                event.payload = {"content": "late directive"}
        response = await client.post(f"agent/runs/{item['run_id']}/prompt", json={})
        response.raise_for_status()
        user = response.json()["data"]["full"]["user"]
        assert all(content in user for content in members) and "late directive" not in user


# Exercise the transport in a separate interpreter. The adapter logs only the prompt and
# method names, since session/new also receives the test agent's MCP credentials.
ADAPTER = r"""
import json
import os
import sys
from pathlib import Path
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if "id" not in msg or not method:
        continue
    params = msg.get("params", {})
    reply = {"jsonrpc": "2.0", "id": msg["id"], "result": {}}
    record = {"method": method}
    if method == "initialize":
        reply["result"] = {"protocolVersion": 1, "agentCapabilities": {
            "loadSession": True, "sessionCapabilities": {"systemPrompt": {}},
            "mcpCapabilities": {"http": True}}}
    if method == "session/load" and not Path(".adapter-session").exists():
        del reply["result"]
        reply["error"] = {"code": -32602, "message": "unknown session on this machine"}
    if method == "session/new":
        reply["result"] = {"sessionId": "test-context"}
        record["system"] = params.get("systemPrompt")
        Path(".adapter-session").touch()
    if method == "session/prompt":
        record["user"] = params["prompt"][0]["text"]
        if os.environ["TEST_MACHINE"] == "A":
            Path("MEMORY.md").write_text("# Memory\n- 2026-11-29 remember portable fact\n", encoding="utf-8")
            Path("memory/topic.md").write_text("portable topic\n", encoding="utf-8")
            for name in ("AGENTS.md", "SOUL.md"):
                with Path(name).open("a", encoding="utf-8") as f:
                    f.write("portable convention\n")
        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params":{
            "sessionId": "test-context", "update":{"sessionUpdate":"agent_message_chunk",
            "content":{"type":"text", "text":"adapter reply"}}}}), flush=True)
        reply["result"] = {"stopReason": "end_turn"}
    with open(os.environ["TEST_TRANSCRIPT"], "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")
    print(json.dumps(reply), flush=True)
"""


@pytest.mark.skipif(
    os.getenv("ARENA_PACKAGE_E2E") != "1" or os.getenv("ARENA_DISPOSABLE_TEST_DB") != "1",
    reason="installs the listener in isolated environments against a disposable DB",
)
@pytest.mark.asyncio(loop_scope="session")
async def test_installed_listener_machine_replacement(tmp_path, monkeypatch):
    agent_id, _ = await create_agent()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    await asyncio.sleep(0.05)
            await exercise_installed_listener(
                tmp_path, agent_id, f"http://127.0.0.1:{port}", monkeypatch
            )
        finally:
            server.should_exit = True
            await task


async def exercise_installed_listener(tmp_path, agent_id, base, monkeypatch):
    from app.agent.api.mcp_server import server as registry

    home = tmp_path / "home"
    work = home / "work"
    agent_dir = work / f"agent-{agent_id}"
    adapter = tmp_path / "adapter.py"
    adapter.write_text(ADAPTER, encoding="utf-8")
    async with httpx.AsyncClient(base_url=base) as client:
        response = await client.get("/api/v1/listener/package")
        response.raise_for_status()

    async def enroll():
        """这台机器独占 HOME 下另签一份身份，落盘路径与权限和当前安装器一致。

        每台机器一份：A 的 key 随整个 home 一起退休，B 只认自己那份。
        """
        async with session_scope() as session:
            key, _ = await IssueApiKey(SqlIdentityRepository(session)).execute(agent_id=agent_id)
        key_path = agent_dir / "api-key"
        key_path.parent.mkdir(parents=True, exist_ok=True)
        key_path.write_text(key.strip() + "\n", encoding="utf-8")
        key_path.chmod(0o600)
        return key_path

    async def install(machine):
        package = tmp_path / machine
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            archive.extractall(package)
        # 包里的 listener 版本必须就是本仓库这一份：证明跑的是打包源码，不是碰巧能 import 的旧副本。
        packaged_init = (package / "app" / "agent" / "listener" / "__init__.py").read_text(
            encoding="utf-8"
        )
        assert f'__version__ = "{listener_version}"' in packaged_init
        await run(sys.executable, "-m", "venv", str(package / "env"))
        python = package / "env" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        await run(python, "-m", "pip", "install", "-r", str(package / "requirements.txt"))
        await run(
            python, "-I", "-c", "import importlib.util as i; assert i.find_spec('mcp') is None"
        )
        wrapper = package / ("adapter.cmd" if os.name == "nt" else "adapter")
        wrapper.write_text(
            ("@echo off\n" if os.name == "nt" else "#!/bin/sh\nexec ")
            + f'"{python}" -u "{adapter}"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        return package, python, wrapper, await enroll()

    async def wake(machine, installation, cli, *, issuance_failure=False):
        package, python, wrapper, key_path = installation
        home.mkdir(exist_ok=True)
        transcript = package / "transcript"
        transcript.write_text("", encoding="utf-8")
        env = dict(
            os.environ,
            HOME=str(home),
            USERPROFILE=str(home),
            PYTHONUTF8="1",
            PYTHONPATH="",
            TEST_MACHINE=machine,
            TEST_TRANSCRIPT=str(transcript),
        )
        await enqueue(agent_id)
        output = await run(
            python,
            "run_listener.py",
            "--base-url",
            base,
            "--cli",
            cli,
            "--transport",
            "cli" if cli == "echo" else "acp",
            "--acp-command",
            str(wrapper),
            "--workdir",
            str(work),
            # 凭据只走文件：命令行和 env 都不出现明文 key。
            "--api-key-file",
            str(key_path),
            "--once",
            "--no-sse",
            "--no-auto-update",
            "--no-skill-sync",
            cwd=package,
            env=env,
        )
        async with session_scope() as session:
            record = await session.scalar(
                select(RunRecord)
                .where(RunRecord.agent_id == agent_id)
                .order_by(RunRecord.id.desc())
                .limit(1)
            )
            if issuance_failure:
                assert record.outcome == "blocked" and record.ended_at is not None, output[-5000:]
                assert "无法取得本轮 prompt 快照" in output
                assert not transcript.read_text(encoding="utf-8")
                return
            assert record and record.state == "ok" and record.outcome == "acted", output[-5000:]
            report = await session.scalar(
                select(RunPrompt).where(RunPrompt.run_id == record.id, RunPrompt.used)
            )
            assert report and report.session_info["status"] == "completed", output[-5000:]
            # 真实跑起来的是包里那份 listener（版本随 prompt 上报落库），不是仓库里可直接 import 的副本。
            assert report.listener_version == listener_version, output[-5000:]
            reply = await session.scalar(
                select(ChatMessage.content).where(
                    ChatMessage.batch_id == report.batch_id,
                    ChatMessage.agent_id == agent_id,
                    ChatMessage.role == "agent",
                )
            )
            assert reply and (
                reply.splitlines()[0] == report.content.splitlines()[0]
                if cli == "echo"
                else "adapter reply" in reply
            )
            return report, [
                json.loads(line) for line in transcript.read_text(encoding="utf-8").splitlines()
            ]

    a = await install("A")
    from fastapi import HTTPException

    from app.agent.api import routes

    issue = routes.issue_prompt
    calls = []

    async def unavailable(session, identity, run_id, **inputs):
        calls.append(run_id)
        raise HTTPException(503, "test issuer unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(routes, "issue_prompt", unavailable)
        await wake("A", a, "claude", issuance_failure=True)
    assert len(calls) == 3 and len(set(calls)) == 1
    calls.clear()

    async def transient(session, identity, run_id, **inputs):
        calls.append(run_id)
        if len(calls) == 1:
            raise HTTPException(503, "test retry")
        return await issue(session, identity, run_id, **inputs)

    with monkeypatch.context() as patch:
        patch.setattr(routes, "issue_prompt", transient)
        await wake("A", a, "echo")
    assert len(calls) == 2 and len(set(calls)) == 1
    await wake("A", a, "claude")
    resumed, trace = await wake("A", a, "claude")
    assert resumed.variant == "resume" and resumed.system_channel == "reused"
    assert any(r["method"] == "session/load" for r in trace)
    assert not any(r["method"] == "session/new" for r in trace)
    # Replace the entire machine home; equal logical cwd lets ACP really attempt session/load.
    home.rename(tmp_path / "retired-home")
    b = await install("B")
    report, trace = await wake("B", b, "claude")
    assert [r["method"] for r in trace if r["method"].startswith("session/")] == [
        "session/load",
        "session/new",
        "session/prompt",
    ]
    assert (
        report.variant == "full" and report.fallback and report.system_channel == "acp_session_new"
    )
    assert "你记得的事" in trace[-1]["user"] and "remember portable fact" in trace[-1]["user"]
    for name in ("MEMORY.md", "AGENTS.md", "SOUL.md", "memory/topic.md"):
        assert (agent_dir / name).read_bytes() == (
            tmp_path / "retired-home/work" / agent_dir.name / name
        ).read_bytes()

    import time
    from dataclasses import replace

    from app.agent.infrastructure.models import AgentConversation
    from app.agent.listener.acp.session_reuse import decode_record, encode_record

    async with session_scope() as session:
        conversation = await session.scalar(
            select(AgentConversation).where(AgentConversation.agent_id == agent_id)
        )
        previous = decode_record(conversation.cli_sessions["acp:claude"])
        requested = replace(previous, rotate_requested_at=time.time(), rotate_reason="交接验证")
        conversation.cli_sessions = {
            **conversation.cli_sessions,
            "acp:claude": encode_record(requested),
        }
    rotated, trace = await wake("B", b, "claude")
    assert (
        rotated.rotated
        and HANDOFF_TITLE in trace[-1]["user"]
        and "adapter reply" in trace[-1]["user"]
    )
    async with session_scope() as session:
        agent = await session.get(Agent, agent_id)
        agent.role = "稳健打板"
    switched, trace = await wake("B", b, "claude")
    # 软配置（角色文案）不重建会话：硬键不变、续用上一会话；新角色由每轮动态
    # current_config 段覆盖旧 system 文案（#370 的软/硬配置契约）。
    assert switched.session_info["rebuild_key"] == report.session_info["rebuild_key"]
    methods = [r["method"] for r in trace]
    assert "session/load" in methods and "session/new" not in methods
    old_config = row_section_text(report, "current_config")
    new_config = row_section_text(switched, "current_config")
    assert new_config.startswith(CURRENT_CONFIG_TITLE) and new_config != old_config
    assert "角色：稳健打板" in new_config and "趋势跟随" not in new_config

    def snapshot_test_tool() -> str:
        """Runtime registration probe."""
        return "ok"

    registry.add_tool(snapshot_test_tool)
    try:
        added, trace = await wake("B", b, "claude")
        assert added.session_info["rebuild_key"] != switched.session_info["rebuild_key"]
        # 工具段只渲染工具名（item 368 片 1）；描述只进重建签名，不进常驻 prompt。
        assert "snapshot_test_tool" in str(trace)
        assert "Runtime registration probe." not in row_section_text(added, "tools")
    finally:
        registry.remove_tool("snapshot_test_tool")
    removed, trace = await wake("B", b, "claude")
    assert "snapshot_test_tool" not in str(trace)
    assert removed.session_info["rebuild_key"] == switched.session_info["rebuild_key"]


async def run(*command, **kwargs):
    completed = await asyncio.to_thread(
        subprocess.run,
        command,
        capture_output=True,
        timeout=120,
        encoding="utf-8",
        errors="replace",
        **kwargs,
    )
    assert completed.returncode == 0, completed.stderr[-3000:]
    return completed.stdout + completed.stderr

@pytest.mark.skipif(
    os.getenv("ARENA_DISPOSABLE_TEST_DB") != "1", reason="needs a disposable migrated database"
)
@pytest.mark.asyncio(loop_scope="session")
async def test_new_switch_registers_digest_once_not_every_prompt():
    """`/new` 走真实产品用例 → 下一轮 prompt 登记摘要；普通续用不重复登记。

    这里不直接调 `EnqueueSessionDigest`：切会话标记由 `ResetAcpSession`（`/chat/commands`
    调用的同一个用例）落库，prompt 走真实的 `/agent/runs/{id}/prompt`。
    """
    agent_id, headers = await create_agent()
    async with session_scope() as session:
        agent = await session.get(Agent, agent_id)
        agent.capabilities_override = ["market.read"]
        session.add(ChatMessage(agent_id=agent_id, role="user", content="明天盘前用你写的工具抓市场情绪"))
        session.add(
            ChatMessage(
                agent_id=agent_id,
                role="agent",
                content="好，我会在开盘前运行它，把结果记在复盘里。",
            )
        )
        session.add(ChatMessage(agent_id=agent_id, role="user", content="今天先看指数"))
        await session.flush()
        await SqlConversationRepository(session).set_cli_session(
            agent_id=agent_id,
            cli="acp:claude",
            session_id=json.dumps(
                {
                    "s": "old-session",
                    "d": "workdir",
                    "t": 1_800_000_000.0,
                    "r": "end_turn",
                    "n": 2,
                    "u": 100,
                    "c": 200,
                },
                separators=(",", ":"),
            ),
        )
        # `/chat/commands` 的 `/new` 分支调的就是这个用例；标记必须在这里落库。
        fact = await ResetAcpSession(SqlConversationRepository(session)).execute(
            agent_id=agent_id, cli="claude"
        )
        assert fact["applied"] is True
        await session.commit()

    await enqueue(agent_id, content="你上次答应我什么？")
    base = "http://test/api/v1"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
        async def claim():
            result = await client.post(
                "wakes/claim", headers={**headers, "x-arena-prompt-snapshot": "1"}
            )
            result.raise_for_status()
            return result.json()["data"]["items"][0]

        async def prompt(run_id):
            result = await client.post(
                f"agent/runs/{run_id}/prompt", headers=headers, json={}
            )
            result.raise_for_status()
            return result.json()["data"]

        item = await claim()
        snapshot = await prompt(item["run_id"])
        # 没有消息号、也没有“答应”这个词：full/resume 两条动态 prompt 都要带回双方原话。
        for variant in ("full", "resume"):
            text = snapshot[variant]["user"]
            assert "明天盘前用你写的工具抓市场情绪" in text
            assert "好，我会在开盘前运行它，把结果记在复盘里。" in text
        # `/new` 的下一轮：登记一次，cutoff 是本轮触发前的最后一条可见消息。
        async with session_scope() as session:
            repo = SqlSessionDigestRepository(session)
            state = await repo.get_state(agent_id, "")
            items = await repo.list_items(agent_id, line="", limit=10)
        assert state is not None
        assert state.pending_to_seq is not None and state.pending_to_seq > 0
        pending = state.pending_to_seq
        assert items == []
        assert snapshot["session_decision"]["reason"] == "用户 /new 切换会话"

        done = await client.post(
            "agent/wake/done",
            headers=headers,
            json={"session_id": item["session_id"], "outcome": "acted", "summary": "完成"},
        )
        done.raise_for_status()

        # 真实消费一次：结构摘要落到 memory/session/，水位推进。
        stats = await RunSessionDigests(SqlSessionDigestRepository).execute()
        assert stats["written"] >= 1
        async with session_scope() as session:
            repo = SqlSessionDigestRepository(session)
            state = await repo.get_state(agent_id, "")
            items = await repo.list_items(agent_id, line="", limit=10)
            first_count = len(items)
        assert state is not None and state.last_seq == pending
        assert first_count == 1

        # 普通续用（没有 candidate、也没有 /new 标记）不能再登记一次。
        await enqueue(agent_id, content="继续看盘")
        item2 = await claim()
        await prompt(item2["run_id"])
        async with session_scope() as session:
            repo = SqlSessionDigestRepository(session)
            after = await repo.list_items(agent_id, line="", limit=10)
            state2 = await repo.get_state(agent_id, "")
        assert len(after) == first_count
        assert state2 is not None and state2.pending_to_seq is None


@pytest.mark.skipif(
    os.getenv("ARENA_DISPOSABLE_TEST_DB") != "1", reason="needs a disposable migrated database"
)
@pytest.mark.asyncio(loop_scope="session")
async def test_agent_rotate_request_registers_digest_on_next_prompt():
    """Agent 的 `session_rotate` 请求 → listener 下一轮拿到轮换决定 → 登记一次摘要。"""
    agent_id, headers = await create_agent()
    async with session_scope() as session:
        session.add(ChatMessage(agent_id=agent_id, role="user", content="今天先看指数"))
        session.add(ChatMessage(agent_id=agent_id, role="agent", content="好，先看指数。"))
        await session.flush()

    await enqueue(agent_id)
    base = "http://test/api/v1"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
        async def claim():
            result = await client.post(
                "wakes/claim", headers={**headers, "x-arena-prompt-snapshot": "1"}
            )
            result.raise_for_status()
            return result.json()["data"]["items"][0]

        async def prompt(run_id, body=None):
            result = await client.post(
                f"agent/runs/{run_id}/prompt", headers=headers, json=body or {}
            )
            result.raise_for_status()
            return result.json()["data"]

        # 先签发一轮拿到本 agent 的 rebuild_key；轮换候选记录必须与它一致，
        # 否则会先命中「配置重建」，测不到 rotate。
        first = await claim()
        first_snapshot = await prompt(first["run_id"])
        await client.post(
            "agent/wake/done",
            headers=headers,
            json={"session_id": first["session_id"], "outcome": "acted", "summary": "完成"},
        )
        async with session_scope() as session:
            conversations = SqlConversationRepository(session)
            raw = json.dumps(
                {
                    "s": "old-session",
                    "d": "workdir",
                    "t": 1_760_000_000.0,
                    "r": "end_turn",
                    "n": 2,
                    "u": 100,
                    "c": 200,
                    "rk": first_snapshot["rebuild_key"],
                },
                separators=(",", ":"),
            )
            await conversations.set_cli_session(
                agent_id=agent_id, cli="acp:claude", session_id=raw
            )
            # MCP `session_rotate` 的落点；真实 listener 在下一轮把它变成轮换决定。
            rotated = await RequestSessionRotate(conversations).execute(
                agent_id=agent_id, cli="claude", reason="上下文太长了", request_id="req-1"
            )
            assert rotated["applied"] is True
            # listener 下一轮读到的是服务端写入 ra/rr 后的记录，不是轮换前的副本。
            raw = await conversations.get_cli_session(agent_id=agent_id, cli="acp:claude")
            assert raw is not None and "\"ra\"" in raw

        await enqueue(agent_id, content="继续")
        item = await claim()
        snapshot = await prompt(item["run_id"], {"candidate_record": raw})
        assert snapshot["session_decision"]["reason"] == "会话轮换：agent 请求：上下文太长了"
        assert snapshot["session_decision"]["rotate_reason"] == "agent 请求：上下文太长了"
        async with session_scope() as session:
            state = await SqlSessionDigestRepository(session).get_state(agent_id, "")
        assert state is not None and state.pending_to_seq is not None



@pytest.mark.skipif(
    os.getenv("ARENA_DISPOSABLE_TEST_DB") != "1", reason="needs a disposable migrated database"
)
@pytest.mark.asyncio(loop_scope="session")
async def test_policy_token_switch_registers_digest_on_next_prompt():
    """策略自动轮换（累计吞吐到阈值）→ 下一轮签发登记一次摘要，不靠测试手动入队。"""
    agent_id, headers = await create_agent()
    async with session_scope() as session:
        session.add(ChatMessage(agent_id=agent_id, role="user", content="继续盯盘"))
        session.add(ChatMessage(agent_id=agent_id, role="agent", content="好。"))
        await session.flush()

    await enqueue(agent_id)
    base = "http://test/api/v1"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
        async def claim():
            result = await client.post(
                "wakes/claim", headers={**headers, "x-arena-prompt-snapshot": "1"}
            )
            result.raise_for_status()
            return result.json()["data"]["items"][0]

        async def prompt(run_id, body=None):
            result = await client.post(
                f"agent/runs/{run_id}/prompt", headers=headers, json=body or {}
            )
            result.raise_for_status()
            return result.json()["data"]

        first = await claim()
        first_snapshot = await prompt(first["run_id"])
        await client.post(
            "agent/wake/done",
            headers=headers,
            json={"session_id": first["session_id"], "outcome": "acted", "summary": "完成"},
        )
        async with session_scope() as session:
            conversations = SqlConversationRepository(session)
            raw = json.dumps(
                {
                    "s": "old-session",
                    "d": "workdir",
                    "t": 1_760_000_000.0,
                    "r": "end_turn",
                    "n": 2,
                    "u": 100,
                    "c": 200,
                    "rk": first_snapshot["rebuild_key"],
                },
                separators=(",", ":"),
            )
            await conversations.set_cli_session(
                agent_id=agent_id, cli="acp:claude", session_id=raw
            )

        await enqueue(agent_id, content="继续")
        item = await claim()
        snapshot = await prompt(
            item["run_id"],
            {"candidate_record": raw, "session_policy": {"rotate_tokens": 100}},
        )
        assert snapshot["session_decision"]["reason"] == "会话轮换：累计 200 ≥ 阈值 100"
        assert snapshot["session_decision"]["rotate_reason"] == "累计 200 ≥ 阈值 100"
        async with session_scope() as session:
            state = await SqlSessionDigestRepository(session).get_state(agent_id, "")
        assert state is not None and state.pending_to_seq is not None


@pytest.mark.skipif(
    os.getenv("ARENA_DISPOSABLE_TEST_DB") != "1", reason="needs a disposable migrated database"
)
@pytest.mark.asyncio(loop_scope="session")
async def test_listener_reported_switch_registers_digest_once():
    """listener 真的换完会话后上报 → 下一轮登记摘要一次，再下一轮不重复。

    listener 在 prompt 之后才 `POST /agent/session/switch`，所以标记只能在下一次
    签发时消费；这类切换不能反过来再让 listener 换一次会话。
    """
    agent_id, headers = await create_agent()
    async with session_scope() as session:
        session.add(ChatMessage(agent_id=agent_id, role="user", content="先记一下今天的计划"))
        session.add(ChatMessage(agent_id=agent_id, role="agent", content="收到，按计划执行。"))
        await session.flush()
        await ReportSessionSwitch(SqlConversationRepository(session)).execute(
            agent_id=agent_id,
            reason="上一轮会话恢复失败（session/load），已新开会话",
            mode="continuous",
            transport="acp",
            session_id="new-session",
        )

    await enqueue(agent_id)
    base = "http://test/api/v1"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
        async def claim():
            result = await client.post(
                "wakes/claim", headers={**headers, "x-arena-prompt-snapshot": "1"}
            )
            result.raise_for_status()
            return result.json()["data"]["items"][0]

        async def prompt(run_id):
            result = await client.post(
                f"agent/runs/{run_id}/prompt", headers=headers, json={}
            )
            result.raise_for_status()
            return result.json()["data"]

        item = await claim()
        snapshot = await prompt(item["run_id"])
        async with session_scope() as session:
            repo = SqlSessionDigestRepository(session)
            state = await repo.get_state(agent_id, "")
        assert state is not None and state.pending_to_seq is not None
        # 摘要登记不等于让 listener 再换一次会话：session_decision 仍是复用/无原因。
        assert snapshot["session_decision"]["reason"] == ""
        assert snapshot["session_decision"]["rotate_reason"] == ""
        await client.post(
            "agent/wake/done",
            headers=headers,
            json={"session_id": item["session_id"], "outcome": "acted", "summary": "完成"},
        )
        # 先让后台真正消费掉第一次登记，才能判断第二轮的 pending 是新登记还是旧水位。
        assert (await RunSessionDigests(SqlSessionDigestRepository).execute())["written"] >= 1

        await enqueue(agent_id, content="继续")
        item2 = await claim()
        await prompt(item2["run_id"])
        async with session_scope() as session:
            repo = SqlSessionDigestRepository(session)
            state2 = await repo.get_state(agent_id, "")
        assert state2 is not None and state2.pending_to_seq is None


@pytest.mark.skipif(
    os.getenv("ARENA_DISPOSABLE_TEST_DB") != "1", reason="needs a disposable migrated database"
)
@pytest.mark.asyncio(loop_scope="session")
async def test_review_scene_memory_is_ready_in_first_prompt_without_tool_call():
    """已知复盘场景：首轮动态 user 输入里就有有效习惯/核心认知，system 段不被污染。"""
    from app.agent.domain.discipline import build_discipline, render_discipline_file
    from app.agent.domain.memory_files import sha256_of
    from app.agent.infrastructure.models import AgentMemoryFile
    from app.agent.listener.prompt import SCENE_MEMORY_TITLE

    agent_id, headers = await create_agent()
    other_id, other_headers = await create_agent()
    base = "http://test/api/v1"
    # 同一 Agent、同一 review 场景：先在没有习惯时取一次首轮输入，作为「无 habit」对照。
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
        await enqueue(agent_id, content="收盘复盘", event_type="schedule.trading_review", origin="scheduler")
        claimed_before = (
            await client.post(
                "wakes/claim", headers={**headers, "x-arena-prompt-snapshot": "1"}
            )
        ).json()["data"]["items"][0]
        before = (
            await client.post(
                f"agent/runs/{claimed_before['run_id']}/prompt",
                headers=headers,
                json={"memory_enabled": True},
            )
        ).json()["data"]
        assert SCENE_MEMORY_TITLE not in before["full"]["user"]
        assert SCENE_MEMORY_TITLE not in before["resume"]["user"]
        no_habit_user = before["full"]["user"]

    item = build_discipline(
        item_id="d-review-style",
        kind="core_reminder",
        title="复盘先看过程再看盈亏",
        source="owner",
        scenes=["review"],
        reason="用户明确偏好：先判断依据与执行，再看结果",
        confirmed_by="alice",
        evidence_refs=["run:review-2026-12-10"],
    )
    content = render_discipline_file(item)
    async with session_scope() as session:
        session.add(
            AgentMemoryFile(
                agent_id=agent_id,
                path="memory/disciplines/d-review-style.md",
                content=content,
                sha256=sha256_of(content),
                version=1,
                size=len(content.encode("utf-8")),
            )
        )
    await enqueue(agent_id, content="收盘复盘", event_type="schedule.trading_review", origin="scheduler")
    await enqueue(other_id, content="收盘复盘", event_type="schedule.trading_review", origin="scheduler")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
        claimed = (
            await client.post(
                "wakes/claim", headers={**headers, "x-arena-prompt-snapshot": "1"}
            )
        ).json()["data"]["items"][0]
        snapshot = (
            await client.post(
                f"agent/runs/{claimed['run_id']}/prompt",
                headers=headers,
                json={"memory_enabled": True},
            )
        ).json()["data"]
        assert SCENE_MEMORY_TITLE in snapshot["full"]["user"]
        assert SCENE_MEMORY_TITLE in snapshot["resume"]["user"]
        assert snapshot["full"]["user"] != no_habit_user  # 输入准备确有变化，不要求模型输出相同
        assert "复盘先看过程再看盈亏" in snapshot["full"]["user"]
        assert "用户明确偏好" in snapshot["full"]["user"]
        assert "run:review-2026-12-10" not in snapshot["full"]["user"]  # 证据引用不展开成聊天/长文
        assert "复盘先看过程再看盈亏" not in snapshot["system"]
        # 另一个 agent 同一场景拿不到这份记忆
        other_claimed = (
            await client.post(
                "wakes/claim", headers={**other_headers, "x-arena-prompt-snapshot": "1"}
            )
        ).json()["data"]["items"][0]
        other_snapshot = (
            await client.post(
                f"agent/runs/{other_claimed['run_id']}/prompt",
                headers=other_headers,
                json={"memory_enabled": True},
            )
        ).json()["data"]
        assert SCENE_MEMORY_TITLE not in other_snapshot["full"]["user"]

        # 撤销后下一轮不再注入（tombstone 必须走 active 判定，不能靠文件还在就当有效）
        from dataclasses import replace as dc_replace

        from app.agent.domain.discipline import STATUS_WITHDRAWN

        withdrawn = dc_replace(item, status=STATUS_WITHDRAWN, version=2)
        withdrawn_content = render_discipline_file(withdrawn)
        async with session_scope() as session:
            row = (
                await session.execute(
                    select(AgentMemoryFile).where(
                        AgentMemoryFile.agent_id == agent_id,
                        AgentMemoryFile.path == "memory/disciplines/d-review-style.md",
                    )
                )
            ).scalar_one()
            row.content = withdrawn_content
            row.sha256 = sha256_of(withdrawn_content)
            row.version = 2
            row.size = len(withdrawn_content.encode("utf-8"))
        await enqueue(agent_id, content="收盘复盘", event_type="schedule.trading_review", origin="scheduler")
        claimed_after = (
            await client.post(
                "wakes/claim", headers={**headers, "x-arena-prompt-snapshot": "1"}
            )
        ).json()["data"]["items"][0]
        after = (
            await client.post(
                f"agent/runs/{claimed_after['run_id']}/prompt",
                headers=headers,
                json={"memory_enabled": True},
            )
        ).json()["data"]
        assert SCENE_MEMORY_TITLE not in after["full"]["user"]
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(Event)
                .where(Event.type == "agent.memory_scene_prepared")
            )
        ).scalars().all()
        assert rows == []  # 自动准备只落审计，不额外造事件/不唤醒模型
        from app.shared.infra.models import AuditLog

        audits = (
            await session.execute(
                select(AuditLog)
                .where(
                    AuditLog.action == "memory.scene_prepare",
                    AuditLog.subject_type == "agent_scene",
                    AuditLog.subject_id == "review",
                )
                .order_by(AuditLog.id)
            )
        ).scalars().all()
        assert audits, "自动场景准备必须落审计"
        details = [row.detail for row in audits if row.detail.get("agent_id") == str(agent_id)]
        # 同一 Agent 的第一次（无习惯对照）也会落审计，item_ids 为空；取真正注入了习惯的那次。
        assert any("d-review-style" in detail["item_ids"] for detail in details)
        prepared = next(
            detail for detail in details if "d-review-style" in detail["item_ids"]
        )
        assert prepared["automatic"] is True
        assert prepared["trigger"] == "wake:schedule.trading_review"


@pytest.mark.asyncio(loop_scope="session")
async def test_scene_prepare_audit_only_records_ids_rendered_into_prompt():
    """审计 item_ids 只记真正渲染进首轮输入的习惯，不能把预算外的有效项报成已注入。"""
    from app.agent.domain.discipline import build_discipline, render_discipline_file
    from app.agent.domain.memory_files import sha256_of
    from app.agent.infrastructure.models import AgentMemoryFile
    from app.shared.infra.models import AuditLog

    agent_id, headers = await create_agent()
    item_ids = [f"d-budget-{i}" for i in range(10)]
    async with session_scope() as session:
        for index, item_id in enumerate(item_ids):
            item = build_discipline(
                item_id=item_id,
                kind="core_reminder",
                title=f"预算习惯 {index}",
                source="owner",
                scenes=["review"],
                confirmed_by="alice",
            )
            content = render_discipline_file(item)
            session.add(
                AgentMemoryFile(
                    agent_id=agent_id,
                    path=f"memory/disciplines/{item_id}.md",
                    content=content,
                    sha256=sha256_of(content),
                    version=1,
                    size=len(content.encode("utf-8")),
                )
            )
    await enqueue(
        agent_id,
        content="收盘复盘",
        event_type="schedule.trading_review",
        origin="scheduler",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test/api/v1"
    ) as client:
        claimed = (
            await client.post(
                "wakes/claim", headers={**headers, "x-arena-prompt-snapshot": "1"}
            )
        ).json()["data"]["items"][0]
        snapshot = (
            await client.post(
                f"agent/runs/{claimed['run_id']}/prompt",
                headers=headers,
                json={"memory_enabled": True},
            )
        ).json()["data"]
    user = snapshot["full"]["user"]
    shown = [item_id for item_id in item_ids if item_id in user]
    assert 0 < len(shown) < len(item_ids)  # 10 条超过条数预算，提示里只出现部分
    async with session_scope() as session:
        audits = (
            await session.execute(
                select(AuditLog)
                .where(
                    AuditLog.action == "memory.scene_prepare",
                    AuditLog.result == "success",
                    AuditLog.subject_type == "agent_scene",
                    AuditLog.subject_id == "review",
                )
                .order_by(AuditLog.id.desc())
            )
        ).scalars().all()
    detail = next(
        row.detail for row in audits if str(row.detail.get("agent_id")) == str(agent_id)
    )
    assert detail["item_ids"] == shown
    assert detail["eligible_item_ids"] == item_ids
    assert detail["reminder_count"] == len(shown)


@pytest.mark.skipif(
    os.getenv("ARENA_DISPOSABLE_TEST_DB") != "1", reason="needs a disposable migrated database"
)
@pytest.mark.asyncio(loop_scope="session")
async def test_listener_acp_receives_scene_memory_matrix(tmp_path):
    """真实 listener → ACP：同一 Agent/场景下，有/无有效习惯收到的输入不同。

    覆盖首轮系统输入、续用动态输入、换机、跨 Agent 隔离、无关场景不注入，
    以及反例/过期/撤销后不再注入；同时检查自动准备审计与 archive 不进入输入。
    """
    from app.agent.domain.discipline import (
        STATUS_WITHDRAWN,
        build_discipline,
        render_discipline_file,
    )
    from app.agent.domain.memory_files import sha256_of
    from app.agent.infrastructure.models import AgentMemoryFile
    from app.agent.listener.prompt import SCENE_MEMORY_TITLE
    from app.shared.infra.models import AuditLog

    agent_id, _ = await create_agent()
    other_id, _ = await create_agent()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    await asyncio.sleep(0.05)
            base_url = f"http://127.0.0.1:{port}"
            adapter = tmp_path / "scene_adapter.py"
            adapter.write_text(_SCENE_ADAPTER, encoding="utf-8")
            backend_dir = Path(__file__).resolve().parents[1]

            async def put_memory(item) -> None:
                content = render_discipline_file(item)
                async with session_scope() as session:
                    row = await session.scalar(
                        select(AgentMemoryFile).where(
                            AgentMemoryFile.agent_id == agent_id,
                            AgentMemoryFile.path == f"memory/disciplines/{item.id}.md",
                        )
                    )
                    if row is None:
                        session.add(
                            AgentMemoryFile(
                                agent_id=agent_id,
                                path=f"memory/disciplines/{item.id}.md",
                                content=content,
                                sha256=sha256_of(content),
                                version=item.version,
                                size=len(content.encode("utf-8")),
                            )
                        )
                    else:
                        row.content = content
                        row.sha256 = sha256_of(content)
                        row.version = item.version
                        row.size = len(content.encode("utf-8"))

            async def enroll(target_agent_id, agent_dir: Path) -> Path:
                async with session_scope() as session:
                    key, _ = await IssueApiKey(SqlIdentityRepository(session)).execute(
                        agent_id=target_agent_id
                    )
                agent_dir.mkdir(parents=True, exist_ok=True)
                key_path = agent_dir / "api-key"
                key_path.write_text(key.strip() + "\n", encoding="utf-8")
                return key_path

            async def wake(
                target_agent_id,
                machine: str,
                *,
                event_type: str = "schedule.trading_review",
                content: str = "收盘复盘",
            ):
                home = tmp_path / machine
                work = home / "work"
                agent_dir = work / f"agent-{target_agent_id}"
                key_path = agent_dir / "api-key"
                if not key_path.exists():
                    key_path = await enroll(target_agent_id, agent_dir)
                transcript = tmp_path / f"{machine}-{uuid4().hex}.jsonl"
                wrapper = tmp_path / f"adapter-{machine}.cmd" if os.name == "nt" else tmp_path / f"adapter-{machine}"
                if os.name == "nt":
                    wrapper.write_text(
                        f'@echo off\n"{sys.executable}" -u "{adapter}"\n', encoding="utf-8"
                    )
                else:
                    wrapper.write_text(
                        f'#!/bin/sh\nexec "{sys.executable}" -u "{adapter}"\n', encoding="utf-8"
                    )
                    wrapper.chmod(0o755)
                await enqueue(
                    target_agent_id,
                    content=content,
                    event_type=event_type,
                    origin="scheduler",
                )
                env = dict(
                    os.environ,
                    HOME=str(home),
                    USERPROFILE=str(home),
                    PYTHONUTF8="1",
                    TEST_TRANSCRIPT=str(transcript),
                )
                await run(
                    sys.executable,
                    "-m",
                    "app.agent.listener",
                    "--base-url",
                    base_url,
                    "--cli",
                    "claude",
                    "--transport",
                    "acp",
                    "--acp-command",
                    str(wrapper),
                    "--workdir",
                    str(work),
                    "--api-key-file",
                    str(key_path),
                    "--agent-id",
                    str(target_agent_id),
                    "--once",
                    "--no-sse",
                    "--no-auto-update",
                    "--no-skill-sync",
                    cwd=backend_dir,
                    env=env,
                )
                assert transcript.exists(), "listener 没有把消息交给 ACP"
                return [
                    json.loads(line)
                    for line in transcript.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ], agent_dir

            def users(records):
                return [
                    str(record["user"])
                    for record in records
                    if isinstance(record.get("user"), str)
                ]

            def systems(records):
                return [
                    json.dumps(record["system"], ensure_ascii=False)
                    for record in records
                    if record.get("system")
                ]

            item = build_discipline(
                item_id="d-review-style",
                kind="core_reminder",
                title="复盘先看过程再看盈亏",
                source="owner",
                scenes=["review"],
                reason="用户明确偏好：先判断依据与执行，再看结果",
                confirmed_by="alice",
                evidence_refs=["run:review-2026-12-10"],
            )

            # 1) 无 habit 对照：首轮 system+user 都不应出现场景记忆段。
            no_habit, _ = await wake(agent_id, "a-no-habit")
            assert systems(no_habit), "首轮应由 session/new 下发 system"
            assert users(no_habit)
            assert all(SCENE_MEMORY_TITLE not in text for text in systems(no_habit))
            assert all(SCENE_MEMORY_TITLE not in text for text in users(no_habit))

            # 2) 有 active habit：full 与 resume 的动态 user 都必须带；system 保持干净。
            await put_memory(item)
            active_full, _ = await wake(agent_id, "a-habit-new")
            active_resume, _ = await wake(agent_id, "a-habit-new")
            assert systems(active_full)
            assert all(SCENE_MEMORY_TITLE not in text for text in systems(active_full))
            assert any(SCENE_MEMORY_TITLE in text for text in users(active_full))
            assert "复盘先看过程再看盈亏" in users(active_full)[0]
            assert any(record.get("method") == "session/load" for record in active_resume)
            assert all("system" not in record for record in active_resume)
            assert any(SCENE_MEMORY_TITLE in text for text in users(active_resume))
            assert "复盘先看过程再看盈亏" in users(active_resume)[0]

            # 3) 换机（新 HOME/workdir）：从服务端同步后同一习惯仍生效。
            # 同时确认 archive 不会被默认注入。
            archive = "# archived\nARCHIVE_SENTINEL_530\n"
            async with session_scope() as session:
                session.add(
                    AgentMemoryFile(
                        agent_id=agent_id,
                        path="memory/archive/secret.md",
                        content=archive,
                        sha256=sha256_of(archive),
                        version=1,
                        size=len(archive.encode("utf-8")),
                    )
                )
            new_device, new_agent_dir = await wake(agent_id, "a-other-device")
            assert systems(new_device)
            assert any(SCENE_MEMORY_TITLE in text for text in users(new_device))
            assert "ARCHIVE_SENTINEL_530" not in "\n".join(systems(new_device) + users(new_device))
            assert (new_agent_dir / "memory" / "disciplines" / "d-review-style.md").exists()

            # 4) 无关场景不盲注。
            unrelated, _ = await wake(
                agent_id,
                "a-habit-new",
                event_type="schedule.housekeeping",
                content="整理今天的笔记",
            )
            assert users(unrelated)
            assert all(SCENE_MEMORY_TITLE not in text for text in users(unrelated))

            # 5) 反例、过期、撤销：文件仍在，但都不再注入。
            blocked = build_discipline(
                item_id="d-review-style",
                kind="core_reminder",
                title="复盘先看过程再看盈亏",
                source="owner",
                scenes=["review"],
                reason="用户明确偏好：先判断依据与执行，再看结果",
                confirmed_by="alice",
                counterexamples=["一次复盘只看盈亏却漏了执行依据"],
                version=2,
            )
            await put_memory(blocked)
            counterexample, _ = await wake(agent_id, "a-habit-new")
            assert all(SCENE_MEMORY_TITLE not in text for text in users(counterexample))

            expired = build_discipline(
                item_id="d-review-style",
                kind="core_reminder",
                title="复盘先看过程再看盈亏",
                source="owner",
                scenes=["review"],
                reason="用户明确偏好：先判断依据与执行，再看结果",
                confirmed_by="alice",
                expires_on=date.today() - timedelta(days=1),
                version=3,
            )
            await put_memory(expired)
            expired_records, _ = await wake(agent_id, "a-habit-new")
            assert all(SCENE_MEMORY_TITLE not in text for text in users(expired_records))

            withdrawn = build_discipline(
                item_id="d-review-style",
                kind="core_reminder",
                title="复盘先看过程再看盈亏",
                source="owner",
                scenes=["review"],
                reason="用户明确偏好：先判断依据与执行，再看结果",
                confirmed_by="alice",
                version=4,
            )
            from dataclasses import replace as dc_replace

            withdrawn = dc_replace(withdrawn, status=STATUS_WITHDRAWN)
            await put_memory(withdrawn)
            revoked, _ = await wake(agent_id, "a-habit-new")
            assert all(SCENE_MEMORY_TITLE not in text for text in users(revoked))

            # 5.5) 买入首轮：默认绑定账户的账户级习惯要在下单前进入动态输入。
            from app.trading.infrastructure.models import AgentAccountBinding, CapitalAccount

            async with session_scope() as session:
                principal_id = await session.scalar(
                    select(Agent.principal_id).where(Agent.id == agent_id)
                )
                account = CapitalAccount(principal_id=principal_id, name="scene-buy-account")
                other_account = CapitalAccount(principal_id=principal_id, name="备用账户")
                session.add_all([account, other_account])
                await session.flush()
                session.add(
                    AgentAccountBinding(
                        agent_id=agent_id,
                        account_id=account.id,
                        is_default=True,
                        source="user",
                    )
                )
                session.add(
                    AgentAccountBinding(
                        agent_id=agent_id,
                        account_id=other_account.id,
                        is_default=False,
                        source="user",
                    )
                )
                buy_account_id = str(account.id)
                other_account_id = str(other_account.id)
            await put_memory(
                build_discipline(
                    item_id="d-buy-account",
                    kind="core_reminder",
                    title="这个账户买前先看仓位上限",
                    source="owner",
                    scenes=["buy"],
                    scope={"account": buy_account_id},
                    confirmed_by="alice",
                )
            )
            await put_memory(
                build_discipline(
                    item_id="d-buy-other-account",
                    kind="core_reminder",
                    title="另一个账户的买前习惯",
                    source="owner",
                    scenes=["buy"],
                    scope={"account": other_account_id},
                    confirmed_by="alice",
                )
            )
            buy_records, _ = await wake(
                agent_id,
                "a-habit-new",
                event_type="human.directive",
                content="帮我买入 600000",
            )
            buy_users = users(buy_records)
            assert any(SCENE_MEMORY_TITLE in text for text in buy_users)
            assert "这个账户买前先看仓位上限" in "\n".join(buy_users)
            assert "另一个账户的买前习惯" not in "\n".join(buy_users)

            # 5.6) 明确点名非默认账户时只注入该账户的买前习惯，不注入默认账户的。
            other_buy_records, _ = await wake(
                agent_id,
                "a-habit-new",
                event_type="human.directive",
                content="帮我买入 600000，用备用账户",
            )
            other_buy_users = "\n".join(users(other_buy_records))
            assert "另一个账户的买前习惯" in other_buy_users
            assert "这个账户买前先看仓位上限" not in other_buy_users

            # 5.7) 只用来否定账户的提及不能当成点名，回退默认个人账户。
            negated_buy_records, _ = await wake(
                agent_id,
                "a-habit-new",
                event_type="human.directive",
                content="不要用备用账户，帮我买入 600000",
            )
            negated_buy_users = "\n".join(users(negated_buy_records))
            assert "这个账户买前先看仓位上限" in negated_buy_users
            assert "另一个账户的买前习惯" not in negated_buy_users

            # 6) 另一个 Agent 同场景不继承该习惯。
            other, _ = await wake(other_id, "b-fresh")
            assert systems(other)
            assert all(SCENE_MEMORY_TITLE not in text for text in systems(other) + users(other))

            # 7) 自动准备只落审计，不额外造事件/唤醒模型。
            async with session_scope() as session:
                prepared = (
                    await session.execute(
                        select(AuditLog).where(
                            AuditLog.action == "memory.scene_prepare",
                            AuditLog.subject_type == "agent_scene",
                            AuditLog.subject_id == "review",
                        )
                    )
                ).scalars().all()
                details = [
                    row.detail
                    for row in prepared
                    if row.detail.get("agent_id") == str(agent_id)
                ]
                assert any("d-review-style" in detail["item_ids"] for detail in details)
                assert any(
                    detail["trigger"] == "wake:schedule.trading_review"
                    and detail["automatic"] is True
                    for detail in details
                )
                extra = (
                    await session.execute(
                        select(Event).where(Event.type == "agent.memory_scene_prepared")
                    )
                ).scalars().all()
                assert extra == []
        finally:
            server.should_exit = True
            await task
            # 本用例多轮真实唤醒会登记会话摘要；不消费掉会污染后续全局摘要 worker 的 due 计数。
            async with session_scope() as session:
                for synthetic_id in (agent_id, other_id):
                    await session.execute(
                        text("delete from agent_session_digest_item where agent_id = :a"),
                        {"a": synthetic_id},
                    )
                    await session.execute(
                        text("delete from agent_session_digest where agent_id = :a"),
                        {"a": synthetic_id},
                    )


_SCENE_ADAPTER = r"""
import json
import os
import sys
from pathlib import Path
MODES = {"currentModeId": "default", "availableModes": [
    {"id": "auto", "name": "Auto"},
    {"id": "acceptEdits", "name": "Accept Edits"},
    {"id": "default", "name": "Default"},
    {"id": "plan", "name": "Plan"}]}
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if "id" not in msg or not method:
        continue
    params = msg.get("params", {})
    reply = {"jsonrpc": "2.0", "id": msg["id"], "result": {}}
    record = {"method": method}
    if method == "initialize":
        reply["result"] = {"protocolVersion": 1, "agentCapabilities": {
            "loadSession": True, "sessionCapabilities": {"systemPrompt": {}},
            "mcpCapabilities": {"http": True}}}
    if method == "session/load" and not Path(".adapter-session").exists():
        del reply["result"]
        reply["error"] = {"code": -32602, "message": "unknown session on this machine"}
    if method == "session/new":
        reply["result"] = {"sessionId": "scene-context", "modes": MODES}
        record["system"] = params.get("systemPrompt")
        Path(".adapter-session").touch()
    if method == "session/load":
        record["session_id"] = params.get("sessionId")
        if "result" in reply:
            reply["result"]["modes"] = MODES
    if method == "session/prompt":
        record["user"] = params["prompt"][0]["text"]
        print(json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": "scene-context", "update": {"sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "adapter reply"}}}}), flush=True)
        reply["result"] = {"stopReason": "end_turn"}
    with open(os.environ["TEST_TRANSCRIPT"], "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")
    print(json.dumps(reply), flush=True)
"""


@pytest.mark.skipif(
    os.getenv("ARENA_DISPOSABLE_TEST_DB") != "1", reason="needs a disposable migrated database"
)
@pytest.mark.asyncio(loop_scope="session")
async def test_scene_preparation_failure_is_audited_without_blocking_prompt(monkeypatch):
    """场景记忆读取失败：prompt 照常签发，同时留 failure 审计供 Admin 诊断。"""
    from app.agent.application import prompt_snapshot as ps
    from app.agent.listener.prompt import SCENE_MEMORY_TITLE
    from app.shared.infra.models import AuditLog

    async def boom(self, agent_id, *, scene, as_of=None, account_id=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(ps.PrepareSceneContext, "execute", boom)
    agent_id, headers = await create_agent()
    await enqueue(
        agent_id,
        content="收盘复盘",
        event_type="schedule.trading_review",
        origin="scheduler",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test/api/v1"
    ) as client:
        claimed = (
            await client.post(
                "wakes/claim", headers={**headers, "x-arena-prompt-snapshot": "1"}
            )
        ).json()["data"]["items"][0]
        response = await client.post(
            f"agent/runs/{claimed['run_id']}/prompt",
            headers=headers,
            json={"memory_enabled": True},
        )
        assert response.status_code == 200
        snapshot = response.json()["data"]
        assert SCENE_MEMORY_TITLE not in snapshot["full"]["user"]
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(AuditLog)
                .where(
                    AuditLog.action == "memory.scene_prepare",
                    AuditLog.result == "failed",
                )
                .order_by(AuditLog.id.desc())
                .limit(20)
            )
        ).scalars().all()
    failure = next(
        row for row in rows if str((row.detail or {}).get("agent_id")) == str(agent_id)
    )
    assert failure.detail["scene"] == "review"
    assert failure.detail["automatic"] is True
    assert failure.detail["trigger"] == "wake:schedule.trading_review"
    assert failure.detail["error_type"] == "RuntimeError"


async def test_scene_preparation_db_error_rolls_back_savepoint_and_prompt_succeeds(
    monkeypatch,
):
    """准备阶段的 SQL 错误不应把外层事务打成 aborted，后续 prompt 写入仍要成功。"""
    from app.agent.application import prompt_snapshot as ps
    from app.agent.listener.prompt import SCENE_MEMORY_TITLE
    from app.shared.infra.models import AuditLog

    async def boom(self, agent_id, *, scene, as_of=None, account_id=None):
        await self.repo.session.execute(text("SELECT 1/0"))

    monkeypatch.setattr(ps.PrepareSceneContext, "execute", boom)
    agent_id, headers = await create_agent()
    await enqueue(
        agent_id,
        content="收盘复盘",
        event_type="schedule.trading_review",
        origin="scheduler",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test/api/v1"
    ) as client:
        claimed = (
            await client.post(
                "wakes/claim", headers={**headers, "x-arena-prompt-snapshot": "1"}
            )
        ).json()["data"]["items"][0]
        response = await client.post(
            f"agent/runs/{claimed['run_id']}/prompt",
            headers=headers,
            json={"memory_enabled": True},
        )
        assert response.status_code == 200, response.text
        snapshot = response.json()["data"]
        assert SCENE_MEMORY_TITLE not in snapshot["full"]["user"]
        assert SCENE_MEMORY_TITLE not in snapshot["resume"]["user"]
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(AuditLog)
                .where(
                    AuditLog.action == "memory.scene_prepare",
                    AuditLog.result == "failed",
                )
                .order_by(AuditLog.id.desc())
                .limit(20)
            )
        ).scalars().all()
    failure = next(
        row for row in rows if str((row.detail or {}).get("agent_id")) == str(agent_id)
    )
    assert failure.detail["scene"] == "review"
    assert failure.detail["automatic"] is True


@pytest.mark.skipif(
    os.getenv("ARENA_DISPOSABLE_TEST_DB") != "1", reason="needs a disposable migrated database"
)
@pytest.mark.asyncio(loop_scope="session")
async def test_agenda_due_wake_injects_confirmed_scene_memory_only():
    """议程/承诺到点的唤醒：文本意图命中后首轮注入已确认习惯，候选不注入。"""
    from app.agent.domain.discipline import build_discipline, render_discipline_file
    from app.agent.domain.memory_files import sha256_of
    from app.agent.infrastructure.models import AgentMemoryFile
    from app.agent.listener.prompt import SCENE_MEMORY_TITLE

    agent_id, headers = await create_agent()
    confirmed = build_discipline(
        item_id="d-agenda-review",
        kind="core_reminder",
        title="到点复盘先核对成交",
        source="owner",
        scenes=["review"],
        reason="owner 确认：到点复盘先核对当日成交再下结论",
        confirmed_by="alice",
    )
    candidate = build_discipline(
        item_id="d-agenda-candidate",
        kind="review_suggestion",
        title="候选猜测不该注入",
        source="agent",
        scenes=["review"],
        reason="还没被确认的候选",
    )
    async with session_scope() as session:
        for row, path in (
            (confirmed, "memory/disciplines/d-agenda-review.md"),
            (candidate, "memory/disciplines/d-agenda-candidate.md"),
        ):
            content = render_discipline_file(row)
            session.add(
                AgentMemoryFile(
                    agent_id=agent_id,
                    path=path,
                    content=content,
                    sha256=sha256_of(content),
                    version=1,
                    size=len(content.encode("utf-8")),
                )
            )
    payload = {
        "agenda_id": 4242,
        "agent_id": str(agent_id),
        "kind": "review",
        "question": "到点复盘今天的交易",
        "due_at": "2026-12-24T07:00:00+00:00",
        "created_by": "owner:alice",
    }
    await enqueue(
        agent_id,
        event_type="agent.agenda_due",
        origin="scheduler",
        payload=payload,
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test/api/v1") as client:
        claimed = (
            await client.post(
                "wakes/claim", headers={**headers, "x-arena-prompt-snapshot": "1"}
            )
        ).json()["data"]["items"][0]
        snapshot = (
            await client.post(
                f"agent/runs/{claimed['run_id']}/prompt",
                headers=headers,
                json={"memory_enabled": True},
            )
        ).json()["data"]
        assert SCENE_MEMORY_TITLE in snapshot["full"]["user"]
        assert SCENE_MEMORY_TITLE in snapshot["resume"]["user"]
        assert "到点复盘先核对成交" in snapshot["full"]["user"]
        assert "候选猜测不该注入" not in snapshot["full"]["user"]
        assert "到点复盘先核对成交" not in snapshot["system"]
    from app.shared.infra.models import AuditLog

    async with session_scope() as session:
        audits = (
            await session.execute(
                select(AuditLog)
                .where(
                    AuditLog.action == "memory.scene_prepare",
                    AuditLog.subject_type == "agent_scene",
                    AuditLog.subject_id == "review",
                )
                .order_by(AuditLog.id.desc())
            )
        ).scalars().all()
    detail = next(row.detail for row in audits if str(row.detail.get("agent_id")) == str(agent_id))
    assert detail["trigger"] == "wake:agent.agenda_due"
    assert detail["automatic"] is True
    assert detail["item_ids"] == ["d-agenda-review"]


@pytest.mark.skipif(
    os.getenv("ARENA_DISPOSABLE_TEST_DB") != "1", reason="needs a disposable migrated database"
)
@pytest.mark.asyncio(loop_scope="session")
async def test_continuous_continuation_registers_digest_after_threshold(monkeypatch):
    """连续复用（无切换标记）：累计消息到阈值后的普通唤醒只登记一次增量摘要。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "session_digest_continuous_min_messages", 3)
    agent_id, headers = await create_agent()
    async with session_scope() as session:
        agent = await session.get(Agent, agent_id)
        agent.capabilities_override = ["market.read"]
        await session.commit()
        session.add(ChatMessage(agent_id=agent_id, role="user", content="连续会话第一问"))
        session.add(ChatMessage(agent_id=agent_id, role="agent", content="第一答"))
        session.add(ChatMessage(agent_id=agent_id, role="user", content="第二问"))
        await session.commit()
        before = (
            await session.execute(
                select(ChatMessage.id)
                .where(ChatMessage.agent_id == agent_id)
                .order_by(ChatMessage.id.desc())
                .limit(1)
            )
        ).scalar_one()

    await enqueue(agent_id, content="继续看盘")
    base = "http://test/api/v1"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as client:
        claimed = (
            await client.post(
                "wakes/claim", headers={**headers, "x-arena-prompt-snapshot": "1"}
            )
        ).json()["data"]["items"][0]
        result = await client.post(
            f"agent/runs/{claimed['run_id']}/prompt",
            headers=headers,
            json={"memory_enabled": True},
        )
        assert result.status_code == 200, result.text
        snapshot = result.json()["data"]
        # 没有切会话标记：会话仍按稳定键复用，不因消息数强制换会话。
        assert snapshot["session_decision"]["reason"] != "用户 /new 切换会话"
        async with session_scope() as session:
            repo = SqlSessionDigestRepository(session)
            state = await repo.get_state(agent_id, "")
            items = await repo.list_items(agent_id, line="", limit=10)
        assert state is not None and state.pending_to_seq == before
        assert items == []
        # 后台 worker 生成增量摘要；新唤醒后再跑一次也不会重复登记同一区位。
        stats = await RunSessionDigests(SqlSessionDigestRepository).execute()
        assert stats["written"] >= 1
        async with session_scope() as session:
            repo = SqlSessionDigestRepository(session)
            state = await repo.get_state(agent_id, "")
            items = await repo.list_items(agent_id, line="", limit=10)
        assert state is not None and state.last_seq == before and state.pending_to_seq is None
        assert len(items) == 1 and items[0].start_seq == 1 and items[0].end_seq == before

        done = await client.post(
            "agent/wake/done",
            headers=headers,
            json={"session_id": claimed["session_id"], "outcome": "acted", "summary": "完成"},
        )
        done.raise_for_status()
        await enqueue(agent_id, content="再继续看盘")
        claimed2 = (
            await client.post(
                "wakes/claim", headers={**headers, "x-arena-prompt-snapshot": "1"}
            )
        ).json()["data"]["items"][0]
        result2 = await client.post(
            f"agent/runs/{claimed2['run_id']}/prompt",
            headers=headers,
            json={"memory_enabled": True},
        )
        result2.raise_for_status()
        async with session_scope() as session:
            repo = SqlSessionDigestRepository(session)
            state2 = await repo.get_state(agent_id, "")
            items2 = await repo.list_items(agent_id, line="", limit=10)
        assert state2 is not None and state2.pending_to_seq is None
        assert len(items2) == 1
        done2 = await client.post(
            "agent/wake/done",
            headers=headers,
            json={"session_id": claimed2["session_id"], "outcome": "acted", "summary": "完成"},
        )
        done2.raise_for_status()
