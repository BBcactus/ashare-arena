"""真实入口的承诺履约 E2E：uvicorn + MCP + 受控 ACP adapter + 自建只读工具。

这条用例只证明**接口与证据链**，不调用真实行情、不安装 Listener、不写共享库：

- 承诺由 agent 的 MCP 工具 `commitment_add` 创建，落到真实 `agent_commitment` /
  `agenda_item`；
- 到点由真实的 `AgendaDispatcher` 派发，新 run 通过 `/wakes/claim` 认领；
- prompt 快照必须给出本次承诺、必调工具、截止时间与议程 id；
- 受控 ACP adapter 真的通过 MCP 调 `emotion_synthetic`（测试用自建只读工具）、
  `output_write`、`agenda_done`，结果按 ACP 形状回写；
- 用户 REST、Admin REST、Agent MCP 三个入口看到同一份 verified 证据。

`emotion_synthetic` 是测试进程注册的只读工具名，不是平台内置行情工具；它的结果由
adapter 里的本地函数生成，**不代表任何真实市场数据**。生产里同名工具只能由 owner
授权后使用，未授权时 `commitment_add` 会拒绝。

环境要求：隔离 PG（`ARENA_TEST_DATABASE_URL`）+ 已迁移到本分支 head；不连真实环境。
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import textwrap
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text

from app.agent.application.commitments import ListCommitments
from app.agent.application.wake import AgendaDispatcher
from app.agent.domain.commitment import FulfillmentStatus
from app.agent.infrastructure.commitment_repository import (
    SqlCommitmentEvidenceRepository,
)
from app.agent.infrastructure.sql_repository import SqlAgentRepository
from app.agent.listener import acp
from app.agent.listener.acp import run_acp_streaming
from app.agent.listener.client import ArenaClient
from app.agent.listener.turn import TurnWriter
from app.identity.application.admin_auth import hash_session_token
from app.identity.application.agents import IssueApiKey
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.events.domain.defaults import DEFAULT_SUBSCRIPTIONS
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import session_scope
from app.shared.kernel.jwt import encode_token
from app.shared.kernel.time import CN_TZ, to_beijing_iso

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

ADMIN_COOKIE = "admin_session"

# 固定交易日（2026-12-15 周二，非休市日）盘前 07:30：E2E 的承诺到期/履约判定依赖交易日，
# 冻结测试进程与隔离服务端时钟，避免周末/节假日运行时结果漂移。服务端必须沿用同一时点。
FROZEN_NOW = datetime(2026, 12, 15, 7, 30, tzinfo=CN_TZ)


# ---------------------------------------------------------------------------
# 受控 ACP adapter：真正的 MCP client，工具结果按 ACP session/update 回写。
# ---------------------------------------------------------------------------

_FAKE_TOOL = r'''
"""测试用自建只读工具：只返回合成情绪值，不访问行情/网络/真实数据。"""
import json

from mcp.server.mcpserver import MCPServer

server = MCPServer("local-emotion")


@server.tool()
def emotion_synthetic(date: str) -> str:
    """按给定交易日返回合成市场情绪分（仅测试用的受控只读工具）。"""
    return json.dumps(
        {
            "fact": {"date": date, "score": 51.2, "label": "中性偏暖"},
            "gap": "合成数据，不是真实行情",
            "evidence": "e2e controlled read-only local tool",
            "as_of": f"{date}T07:30:00+08:00",
        },
        ensure_ascii=False,
    )


if __name__ == "__main__":
    server.run(transport="stdio")
'''

_FAKE_ACP = r'''
import asyncio
import json
import os
import re
import sys

sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.client.stdio import stdio_client, StdioServerParameters
import httpx2

MODE = os.environ.get("FAKE_ACP_MODE", "happy")
TOOL = "emotion_synthetic"
OUTPUT_PATH = os.environ.get("FAKE_OUTPUT_PATH", "outputs/note/2026-12-17-e2e-emotion.md")
DATE = os.environ.get("FAKE_DATE", "2026-12-17")
session = {}
call_seq = 0


def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def update(payload):
    send({"jsonrpc": "2.0", "method": "session/update",
          "params": {"sessionId": session["id"], "update": payload}})


def prompt_text(params):
    blocks = params.get("prompt") or []
    return "\n".join(
        str(block.get("text") or "") for block in blocks if isinstance(block, dict)
    )


async def mcp_call(name, arguments):
    local = next(
        (item for item in session["mcp"] if item.get("name") == "local-emotion"),
        None,
    )
    if name == "emotion_synthetic":
        env = {item["name"]: item["value"] for item in local.get("env") or []}
        params = StdioServerParameters(
            command=local["command"], args=local.get("args") or [], env=env or None
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()
                result = await client.call_tool(name, arguments=arguments)
                text = "\n".join(
                    part.text for part in result.content if getattr(part, "type", "") == "text"
                )
                return text, bool(result.is_error)
    server = next(item for item in session["mcp"] if item.get("name") == "ashare-arena")
    headers = {item["name"]: item["value"] for item in server.get("headers") or []}
    async with httpx2.AsyncClient(headers=headers, timeout=60) as http:
        async with streamable_http_client(server["url"], http_client=http) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()
                result = await client.call_tool(name, arguments=arguments)
                text = "\n".join(
                    part.text for part in result.content if getattr(part, "type", "") == "text"
                )
                return text, bool(result.is_error)


async def call_and_report(name, arguments):
    global call_seq
    call_seq += 1
    call_id = f"call-{call_seq}"
    update({"sessionUpdate": "tool_call", "toolCallId": call_id,
            "name": f"mcp__local-emotion__{name}" if name == "emotion_synthetic"
                    else f"mcp__ashare-arena__{name}",
            "title": f"mcp__local-emotion__{name}" if name == "emotion_synthetic"
                    else f"mcp__ashare-arena__{name}", "kind": "mcp",
            "status": "in_progress", "rawInput": arguments,
            "_meta": {"claudeCode": {"toolName": f"mcp__local-emotion__{name}" if name == "emotion_synthetic" else f"mcp__ashare-arena__{name}"}}})
    text, is_error = await mcp_call(name, arguments)
    if MODE == "call_only":
        # 记录发生了调用，但故意不回报结果：证据链必须判未证实，不能靠 call 借结果。
        return text
    update({"sessionUpdate": "tool_call_update", "toolCallId": call_id,
            "status": "failed" if is_error else "completed",
            "content": [{"type": "text", "text": text}]})
    return text


async def run_mode(prompt, agenda_id):
    if MODE == "happy":
        await call_and_report(TOOL, {"date": DATE})
        await call_and_report("output_write", {
            "path": OUTPUT_PATH,
            "kind": "note",
            "title": "盘前市场情绪（合成）",
            "content": "合成市场情绪 51.2；本结果由测试只读工具生成，不是真实行情。",
        })
        await call_and_report("agenda_done", {"agenda_id": agenda_id})
    elif MODE == "artifact_only":
        await call_and_report("output_write", {
            "path": OUTPUT_PATH,
            "kind": "note",
            "title": "只写了产物",
            "content": "只有产物，没有调用指定工具。",
        })
        await call_and_report("agenda_done", {"agenda_id": agenda_id})
    elif MODE == "call_only":
        await call_and_report(TOOL, {"date": DATE})
        await call_and_report("agenda_done", {"agenda_id": agenda_id})
    elif MODE == "declare_only":
        await call_and_report("agenda_done", {"agenda_id": agenda_id})
    elif MODE == "tool_only":
        await call_and_report(TOOL, {"date": DATE})
        await call_and_report("agenda_done", {"agenda_id": agenda_id})
    else:
        raise RuntimeError(f"unknown FAKE_ACP_MODE={MODE}")


for raw in sys.stdin:
    msg = json.loads(raw)
    method = msg.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {
            "protocolVersion": 1,
            "agentCapabilities": {"mcpCapabilities": {"http": True, "sse": True}},
        }})
    elif method == "session/new":
        session["id"] = "sess-e2e-1"
        session["mcp"] = msg["params"].get("mcpServers") or []
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": session["id"]}})
    elif method == "session/prompt":
        session["prompt_id"] = msg["id"]
        prompt = prompt_text(msg["params"])
        match = re.search(r"议程 id：`(\d+)`", prompt)
        if match is None:
            raise RuntimeError("prompt 里没有承诺议程 id")
        agenda_id = int(match.group(1))
        asyncio.run(run_mode(prompt, agenda_id))
        update({"sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "本轮承诺已按证据链执行。"}})
        send({"jsonrpc": "2.0", "id": session["prompt_id"], "result": {
            "stopReason": "end_turn",
            "usage": {"inputTokens": 10, "outputTokens": 20, "totalTokens": 30},
        }})
'''


# ---------------------------------------------------------------------------
# 隔离服务与夹具
# ---------------------------------------------------------------------------


_FROZEN_SERVER = r'''
"""仅测试用启动器：冻结 app.shared.kernel.time 与 ORM 的 now() 列默认值。"""
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import app.shared.kernel.time as kernel_time

_CN = ZoneInfo("Asia/Shanghai")
_FROZEN_CN = datetime(2026, 12, 15, 7, 30, tzinfo=_CN)
_FROZEN_UTC = _FROZEN_CN.astimezone(timezone.utc)
kernel_time.now_cn = lambda: _FROZEN_CN
kernel_time.now_utc = lambda: _FROZEN_UTC


def _freeze_orm_now_defaults() -> None:
    from sqlalchemy.schema import ColumnDefault

    from app.shared.infra.db import Base

    def frozen_now() -> datetime:
        return _FROZEN_CN

    for table in Base.metadata.tables.values():
        for column in table.columns:
            server_default = column.server_default
            if server_default is not None and "now" in str(
                getattr(server_default, "arg", server_default)
            ).lower():
                column.default = ColumnDefault(frozen_now)
            onupdate = column.onupdate
            if onupdate is not None and "now" in str(
                getattr(onupdate, "arg", onupdate)
            ).lower():
                column.onupdate = ColumnDefault(frozen_now)


def main() -> None:
    import app.main as app_main
    import uvicorn

    _freeze_orm_now_defaults()
    host, port = sys.argv[1], int(sys.argv[2])
    uvicorn.run(app_main.app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
'''


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class Env:
    def __init__(self, agent_id, principal_id, owner_id, owner_principal_id, api_key, token):
        self.agent_id = agent_id
        self.principal_id = principal_id
        self.owner_id = owner_id
        self.owner_principal_id = owner_principal_id
        self.api_key = api_key
        self.token = token


class Server:
    def __init__(self, base_url: str, process: asyncio.subprocess.Process, log_path: Path):
        self.base_url = base_url
        self.process = process
        self.log_path = log_path


@pytest_asyncio.fixture(loop_scope="session")
async def server(tmp_path: Path) -> AsyncIterator[Server]:
    database_url = os.environ.get("ARENA_TEST_DATABASE_URL", "").strip()
    if not database_url:
        pytest.skip("需要 ARENA_TEST_DATABASE_URL 指向隔离 PG")
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    log_path = tmp_path / "uvicorn.log"
    launcher_path = tmp_path / "frozen_server.py"
    launcher_path.write_text(textwrap.dedent(_FROZEN_SERVER), encoding="utf-8")
    env = dict(os.environ)
    env.update(
        {
            "APP_ENV": "dev",
            "DATABASE_URL": database_url,
            "SCHEDULER_ENABLED": "false",
            "PUBLIC_BASE_URL": base_url,
            "ARENA_INTERNAL_BASE_URL": base_url,
            "ADMIN_COOKIE_SECURE": "false",
            "LOG_LEVEL": "warning",
            "PYTHONUNBUFFERED": "1",
        }
    )
    log_file = log_path.open("w", encoding="utf-8")
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(launcher_path),
        "127.0.0.1",
        str(port),
        cwd=str(Path(__file__).resolve().parents[1]),
        env=env,
        stdout=log_file,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            for _ in range(120):
                if process.returncode is not None:
                    break
                try:
                    response = await client.get(f"{base_url}/health")
                    if response.status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.5)
            else:
                raise AssertionError(f"服务未在 60s 内启动：{log_path.read_text(encoding='utf-8')}")
        if process.returncode is not None:
            raise AssertionError(
                f"服务启动失败 rc={process.returncode}：{log_path.read_text(encoding='utf-8')}"
            )
        yield Server(base_url, process, log_path)
    finally:
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=15)
        except TimeoutError:
            process.kill()
            await process.wait()
        log_file.close()


async def _spawn(server: Server) -> Env:
    tag = f"cm-e2e-{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        owner_principal_id = (
            await session.execute(
                text(
                    "insert into principal (kind, display_name) "
                    "values ('owner', :name) returning id"
                ),
                {"name": tag},
            )
        ).scalar_one()
        owner_id = (
            await session.execute(
                text(
                    "insert into user_account "
                    "(principal_id, username, password_hash, display_name) "
                    "values (:pid, :username, 'x', :name) returning id"
                ),
                {"pid": owner_principal_id, "username": tag, "name": tag},
            )
        ).scalar_one()
        principal_id = (
            await session.execute(
                text(
                    "insert into principal (kind, display_name) "
                    "values ('agent', :name) returning id"
                ),
                {"name": tag},
            )
        ).scalar_one()
        agent_id = (
            await session.execute(
                text(
                    "insert into agent "
                    "(principal_id, name, role, memory_namespace, owner_user_id, status) "
                    "values (:pid, :name, '稳健打板手', :ns, :owner, 'active') returning id"
                ),
                {
                    "pid": principal_id,
                    "name": tag,
                    "ns": f"agent.{tag}",
                    "owner": owner_id,
                },
            )
        ).scalar_one()
        await session.execute(
            text(
                "insert into wake_policy (agent_id, \"on\", \"where\", priority, budget) "
                "values (:agent, cast(:on as jsonb), '{}'::jsonb, 2, '{}'::jsonb)"
            ),
            {"agent": agent_id, "on": json.dumps(list(DEFAULT_SUBSCRIPTIONS))},
        )
        await session.execute(
            text(
                "insert into bridge_channel (agent_id, kind, status, last_seen_at) "
                "values (:agent, 'sse', 'connected', :at)"
            ),
            {"agent": agent_id, "at": FROZEN_NOW},
        )
        await session.commit()
    async with session_scope() as session:
        api_key, _ = await IssueApiKey(SqlIdentityRepository(session)).execute(
            agent_id=agent_id, name="e2e", ttl_days=1, now=FROZEN_NOW
        )
    from app.core.config import settings

    token, _ = encode_token(
        subject=owner_principal_id,
        claims={"uid": str(owner_id), "ver": 0},
        secret=settings.user_jwt_secret,
        ttl_hours=1,
    )
    return Env(agent_id, principal_id, owner_id, owner_principal_id, api_key, token)


async def _cleanup(env: Env) -> None:
    async with session_scope() as session:
        for table, column, value in (
            ("admin_session", "admin_user_id", None),
        ):
            _ = table, column, value
        await session.execute(
            text("delete from agent_readonly_tool where agent_id = :agent"),
            {"agent": env.agent_id},
        )
        await session.execute(
            text("delete from agent_commitment where agent_id = :agent"),
            {"agent": env.agent_id},
        )
        await session.execute(
            text("delete from agenda_item where agent_id = :agent"),
            {"agent": env.agent_id},
        )
        await session.execute(
            text("delete from agent_output where agent_id = :agent"),
            {"agent": env.agent_id},
        )
        await session.execute(
            text("delete from run_record where agent_id = :agent"),
            {"agent": env.agent_id},
        )
        await session.execute(
            text(
                "delete from agent_conversation_events where conversation_id in "
                "(select id from agent_conversation where agent_id = :agent)"
            ),
            {"agent": env.agent_id},
        )
        await session.execute(
            text("delete from agent_conversation where agent_id = :agent"),
            {"agent": env.agent_id},
        )
        await session.execute(
            text("delete from wake_queue where agent_id = :agent"),
            {"agent": env.agent_id},
        )
        await session.execute(
            text("delete from chat_message where agent_id = :agent"),
            {"agent": env.agent_id},
        )
        await session.execute(
            text("delete from bridge_channel where agent_id = :agent"),
            {"agent": env.agent_id},
        )
        await session.execute(
            text("delete from user_account where id = :owner"), {"owner": env.owner_id}
        )
        await session.execute(
            text("delete from agent where id = :agent"), {"agent": env.agent_id}
        )
        await session.execute(
            text("delete from principal where id in (:pid, :opid)"),
            {"pid": env.principal_id, "opid": env.owner_principal_id},
        )
        await session.commit()


@pytest_asyncio.fixture(loop_scope="session")
async def env(server: Server) -> AsyncIterator[Env]:
    spawned = await _spawn(server)
    try:
        yield spawned
    finally:
        await _cleanup(spawned)


async def _grant(agent_id: uuid.UUID, name: str) -> None:
    async with session_scope() as session:
        await SqlAgentRepository(session).grant_readonly_tool(
            agent_id=agent_id, owner_user_id=await _owner_of(session, agent_id), name=name
        )
        await session.commit()


async def _owner_of(session, agent_id: uuid.UUID) -> uuid.UUID:
    return (
        await session.execute(
            text("select owner_user_id from agent where id = :agent"), {"agent": agent_id}
        )
    ).scalar_one()


async def _admin_cookie(server: Server, agent_id: uuid.UUID) -> str:
    """直接造一条后台会话（不经登录/CSRF），只用于读取验证。"""
    token = f"e2e-admin-{uuid.uuid4().hex}"
    async with session_scope() as session:
        await session.execute(
            text(
                "insert into admin_role (name, description, permissions) "
                "values ('e2e_commitment_reader', 'e2e', cast(:permissions as jsonb)) "
                "on conflict (name) do update set permissions = excluded.permissions"
            ),
            {"permissions": json.dumps(["agent:agent:read"])},
        )
        admin_id = (
            await session.execute(
                text(
                    "insert into admin_user "
                    "(username, password_hash, display_name, role, status) "
                    "values (:username, 'x', 'e2e', 'e2e_commitment_reader', 'active') "
                    "returning id"
                ),
                {"username": f"e2e-{uuid.uuid4().hex[:12]}"},
            )
        ).scalar_one()
        now = FROZEN_NOW
        await session.execute(
            text(
                "insert into admin_session "
                "(id, admin_user_id, token_hash, expires_at, idle_expires_at) "
                "values (:id, :admin, :hash, :expires, :idle)"
            ),
            {
                "id": uuid.uuid4(),
                "admin": admin_id,
                "hash": hash_session_token(token),
                "expires": now + timedelta(hours=1),
                "idle": now + timedelta(minutes=30),
            },
        )
        await session.commit()
    return token


async def _drop_admin(server: Server, token: str) -> None:
    async with session_scope() as session:
        row = (
            await session.execute(
                text("select admin_user_id from admin_session where token_hash = :hash"),
                {"hash": hash_session_token(token)},
            )
        ).scalar_one_or_none()
        if row is None:
            return
        await session.execute(
            text("delete from admin_session where admin_user_id = :admin"), {"admin": row}
        )
        await session.execute(text("delete from admin_user where id = :admin"), {"admin": row})
        await session.commit()


async def _mcp_call(
    server: Server, api_key: str, session_id: str, name: str, arguments: dict
) -> tuple[dict, bool]:
    import httpx2
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    headers = {
        "Authorization": f"Bearer {api_key}",
        "X-Arena-Session": session_id,
    }
    async with httpx2.AsyncClient(headers=headers, timeout=60) as http, streamable_http_client(
        f"{server.base_url}/mcp", http_client=http
    ) as (read, write), ClientSession(read, write) as client:
        await client.initialize()
        result = await client.call_tool(name, arguments=arguments)
        raw = "\n".join(
            getattr(part, "text", "") for part in result.content
        )
        return json.loads(raw), bool(result.is_error)


async def _get(server: Server, path: str, headers: dict) -> dict:
    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.get(f"{server.base_url}{path}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def _next_trading_day(after) -> datetime:
    day = after.date() + timedelta(days=1)
    while not is_trading_day(day):
        day += timedelta(days=1)
    return datetime(day.year, day.month, day.day, 7, 30, tzinfo=CN_TZ)


async def _create_via_mcp(
    server: Server, env: Env, *, title: str, due_at: datetime, cadence: str, tools: list[str],
    artifacts: list[str],
) -> dict:
    payload, is_error = await _mcp_call(
        server,
        env.api_key,
        "e2e-create",
        "commitment_add",
        {
            "title": title,
            "due_at": to_beijing_iso(due_at),
            "cadence": cadence,
            "required_tools": tools,
            "required_artifacts": artifacts,
            "execution_window_seconds": 3600,
        },
    )
    assert not is_error, payload
    return payload.get("fact") or payload


async def _move_due(
    server: Server, commitment_id: str, due: datetime, *, only_pending: bool = True
) -> None:
    async with session_scope() as session:
        await session.execute(
            text("update agent_commitment set due_at = :due where id = :cid"),
            {"due": due, "cid": commitment_id},
        )
        where = (
            "and status = 'pending'"
            if only_pending
            else ""
        )
        await session.execute(
            text(
                "update agenda_item set due_at = :due "
                f"where commitment_id = :cid {where}"
            ),
            {"due": due, "cid": commitment_id},
        )
        await session.commit()


async def _dispatch(now: datetime) -> int:
    async with session_scope() as session:
        count = await AgendaDispatcher(
            SqlAgentRepository(session), SqlEventStore(session)
        ).execute(now=now)
        await session.commit()
    return count


async def _claim(server: Server, env: Env) -> list[dict]:
    client = ArenaClient(server.base_url, env.api_key)
    try:
        return await client.claim(agent_id=str(env.agent_id))
    finally:
        await client.aclose()


async def _prompt(server: Server, env: Env, run_id: int) -> dict:
    client = ArenaClient(server.base_url, env.api_key)
    try:
        return await client.issued_prompt(run_id, {})
    finally:
        await client.aclose()


async def _run_agent_turn(
    server: Server,
    env: Env,
    *,
    item: dict,
    snapshot: dict,
    mode: str,
    tmp_path: Path,
    date_text: str,
) -> tuple[list[dict], list[dict], list[str]]:
    script = tmp_path / "fake_agent.py"
    script.write_text(textwrap.dedent(_FAKE_ACP), encoding="utf-8")
    tool_script = tmp_path / "local_emotion_tool.py"
    tool_script.write_text(textwrap.dedent(_FAKE_TOOL), encoding="utf-8")
    servers = acp.arena_mcp_servers(
        server.base_url, env.api_key, str(item["session_id"])
    )
    servers.append(
        {
            "type": "stdio",
            "name": "local-emotion",
            "command": sys.executable,
            "args": [str(tool_script)],
            "env": [{"name": "PYTHONIOENCODING", "value": "utf-8"}],
        }
    )
    client = ArenaClient(server.base_url, env.api_key)
    writer = TurnWriter(
        client,
        batch_id=str(item["batch_id"]),
        run_id=str(item["run_id"]),
        text_kind="text",
        native_ids=True,
    )
    tool_calls: list[dict] = []
    tool_results: list[dict] = []
    texts: list[str] = []

    async def on_tool_call(payload):
        tool_calls.append(payload)
        await writer.tool_call(payload)

    async def on_tool_result(payload):
        tool_results.append(payload)
        await writer.tool_result(payload)

    async def on_text(value):
        texts.append(value)
        await writer.delta(value)

    try:
        result = await run_acp_streaming(
            cli="claude",
            command=(sys.executable, str(script)),
            prompt=snapshot["full"]["user"],
            system_prompt=snapshot["system"],
            cwd=tmp_path,
            session_id=str(item["session_id"]),
            mcp_servers=servers,
            env={"FAKE_ACP_MODE": mode, "FAKE_DATE": date_text},
            timeout=90,
            # 本链路只测承诺/议程产出；无限制轮才保持默认 full（受限轮会降档/fail-closed）。
            allow_web=True,
            on_text=on_text,
            on_tool_call=on_tool_call,
            on_tool_result=on_tool_result,
        )
        if not result.ok:
            raise AssertionError(f"ACP 失败：{result.stderr}")
        await writer.done("本轮收尾")
        try:
            await client.done(
                session_id=str(item["session_id"]),
                outcome="acted",
                summary="按承诺执行",
                expected_run_id=int(item["run_id"]),
            )
        except httpx.HTTPStatusError as exc:
            raise AssertionError(f"wake/done {exc.response.status_code}: {exc.response.text}") from exc
    finally:
        await client.aclose()
    return tool_calls, tool_results, texts


async def _fact(server, env, text_value=None):
    if text_value is not None:
        return text_value
    async with session_scope() as session:
        return await ListCommitments(
            SqlAgentRepository(session), SqlCommitmentEvidenceRepository(session)
        ).execute(
            agent_id=env.agent_id,
            owner_user_id=env.owner_id,
            limit=20,
            now=FROZEN_NOW,
        )


def _occurrence(fact: dict, commitment_id: str, occurrence_at: datetime) -> dict:
    target = to_beijing_iso(occurrence_at)
    for item in fact["items"]:
        if item["commitment"]["commitment_id"] != commitment_id:
            continue
        for occurrence in item["occurrences"]:
            if occurrence["occurrence_at"] == target:
                return {**occurrence, "commitment": item["commitment"]}
    raise AssertionError(f"没有找到 {commitment_id} @ {target} 的 occurrence")


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------


async def test_agent_commitment_reaches_real_entry_and_three_views_agree(
    server: Server, env: Env, tmp_path: Path
) -> None:
    await _grant(env.agent_id, "emotion_synthetic")
    now = FROZEN_NOW
    future = await _next_trading_day(now)
    created = await _create_via_mcp(
        server,
        env,
        title="盘前跑市场情绪并落笔记",
        due_at=future,
        cadence="every_trading_day",
        tools=["emotion_synthetic"],
        artifacts=["note"],
    )
    commitment_id = created["commitment"]["commitment_id"]
    assert created["scheduled"] is True
    assert created["agenda_id"] is not None

    # 时间旅行：把本次触发挪到刚刚过去的一分钟，保留 1h 执行窗；下一次仍由真实派发补。
    due = now - timedelta(minutes=1)
    await _move_due(server, commitment_id, due)
    assert await _dispatch(now) >= 1

    claims = await _claim(server, env)
    assert len(claims) == 1, claims
    item = claims[0]
    assert item["event_type"] == "agent.agenda_due"
    payload = item["event_payload"]
    assert payload["commitment_id"] == commitment_id
    assert payload["required_tools"] == ["emotion_synthetic"]
    assert payload["deadline"] == to_beijing_iso(due + timedelta(hours=1))

    snapshot = await _prompt(server, env, int(item["run_id"]))
    dynamic = snapshot["full"]["user"] + "\n" + snapshot["resume"]["user"]
    assert "## 本轮任务：兑现承诺" in dynamic
    assert "盘前跑市场情绪并落笔记" in dynamic
    assert "`emotion_synthetic`" in dynamic
    assert f"议程 id：`{payload['agenda_id']}`" in dynamic
    deadline_text = to_beijing_iso(due + timedelta(hours=1))
    assert deadline_text is not None
    assert deadline_text[11:16] in dynamic

    calls, results, texts = await _run_agent_turn(
        server,
        env,
        item=item,
        snapshot=snapshot,
        mode="happy",
        tmp_path=tmp_path,
        date_text=due.date().isoformat(),
    )
    # 真实 MCP 调用：自建只读工具 + 产物 + 议程收尾，共 3 次；没有手工写 tool 事件。
    assert [call["name"] for call in calls] == [
        "mcp__local-emotion__emotion_synthetic",
        "mcp__ashare-arena__output_write",
        "mcp__ashare-arena__agenda_done",
    ]
    assert all(result["status"] == "ok" for result in results), results
    assert texts and "执行" in "".join(texts)
    assert "51.2" in results[0]["content"]

    fact = await _fact(server, env)
    occurrence = _occurrence(fact, commitment_id, due)
    assert occurrence["status"] == FulfillmentStatus.FULFILLED.value
    assert occurrence["verified"] is True
    assert occurrence["actionable"] is False
    assert occurrence["replay_allowed"] is False
    assert occurrence["tool_call_ids"] == ["call-1"]
    assert occurrence["artifact_ids"]
    assert occurrence["claims"]  # 声明仍在，只是不能单独证明

    # 下一次已经持久化（每交易日承诺），且是未来。
    assert fact["items"][0]["scheduled"] is True
    next_at = fact["items"][0]["next_trigger_at"]
    assert next_at and datetime.fromisoformat(next_at) > due

    # Agent 入口：MCP 读同一份 verdict。
    agent_payload, is_error = await _mcp_call(
        server, env.api_key, "e2e-read", "commitment_list", {"limit": 20}
    )
    assert not is_error
    agent_fact = agent_payload.get("fact") or agent_payload
    agent_occ = _occurrence(agent_fact, commitment_id, due)
    assert agent_occ["status"] == occurrence["status"]
    assert agent_occ["tool_call_ids"] == occurrence["tool_call_ids"]

    # Owner 入口。
    owner = await _get(
        server,
        f"/api/v1/agents/{env.agent_id}/commitments?limit=20",
        {"Authorization": f"Bearer {env.token}"},
    )
    owner_occ = _occurrence(owner["data"]["fact"], commitment_id, due)
    assert owner_occ["status"] == occurrence["status"]
    assert owner_occ["artifact_ids"] == occurrence["artifact_ids"]

    # Admin 入口（与用户端复用同一个 ListCommitments）。
    admin_token = await _admin_cookie(server, env.agent_id)
    try:
        admin = await _get(
            server,
            f"/api/v1/admin/agents/{env.agent_id}/commitments?limit=20",
            {"Cookie": f"{ADMIN_COOKIE}={admin_token}"},
        )
        admin_occ = _occurrence(admin["data"], commitment_id, due)
        assert admin_occ["status"] == occurrence["status"]
        assert admin_occ["run_ids"] == occurrence["run_ids"]
        assert admin_occ["tool_call_ids"] == occurrence["tool_call_ids"]
    finally:
        await _drop_admin(server, admin_token)


async def test_declaration_only_is_not_fulfilled(server: Server, env: Env, tmp_path: Path) -> None:
    await _grant(env.agent_id, "emotion_synthetic")
    now = FROZEN_NOW
    created = await _create_via_mcp(
        server,
        env,
        title="只口头说完成",
        due_at=await _next_trading_day(now),
        cadence="once",
        tools=["emotion_synthetic"],
        artifacts=["note"],
    )
    cid = created["commitment"]["commitment_id"]
    due = now - timedelta(minutes=1)
    await _move_due(server, cid, due)
    assert await _dispatch(now) >= 1
    item = (await _claim(server, env))[0]
    snapshot = await _prompt(server, env, int(item["run_id"]))
    await _run_agent_turn(
        server, env, item=item, snapshot=snapshot, mode="declare_only",
        tmp_path=tmp_path, date_text=due.date().isoformat(),
    )
    fact = await _fact(server, env)
    occurrence = _occurrence(fact, cid, due)
    assert occurrence["status"] != FulfillmentStatus.FULFILLED.value
    assert occurrence["verified"] is False


async def test_artifact_without_required_tool_is_not_fulfilled(
    server: Server, env: Env, tmp_path: Path
) -> None:
    await _grant(env.agent_id, "emotion_synthetic")
    now = FROZEN_NOW
    created = await _create_via_mcp(
        server,
        env,
        title="只写文件不算跑过工具",
        due_at=await _next_trading_day(now),
        cadence="once",
        tools=["emotion_synthetic"],
        artifacts=["note"],
    )
    cid = created["commitment"]["commitment_id"]
    due = now - timedelta(minutes=1)
    await _move_due(server, cid, due)
    assert await _dispatch(now) >= 1
    item = (await _claim(server, env))[0]
    snapshot = await _prompt(server, env, int(item["run_id"]))
    await _run_agent_turn(
        server, env, item=item, snapshot=snapshot, mode="artifact_only",
        tmp_path=tmp_path, date_text=due.date().isoformat(),
    )
    occurrence = _occurrence(await _fact(server, env), cid, due)
    assert occurrence["artifact_ids"]
    assert occurrence["tool_call_ids"] == []
    assert occurrence["verified"] is False


async def test_tool_call_without_result_is_not_fulfilled(
    server: Server, env: Env, tmp_path: Path
) -> None:
    await _grant(env.agent_id, "emotion_synthetic")
    now = FROZEN_NOW
    created = await _create_via_mcp(
        server,
        env,
        title="只有调用没有结果",
        due_at=await _next_trading_day(now),
        cadence="once",
        tools=["emotion_synthetic"],
        artifacts=[],
    )
    cid = created["commitment"]["commitment_id"]
    due = now - timedelta(minutes=1)
    await _move_due(server, cid, due)
    assert await _dispatch(now) >= 1
    item = (await _claim(server, env))[0]
    snapshot = await _prompt(server, env, int(item["run_id"]))
    await _run_agent_turn(
        server, env, item=item, snapshot=snapshot, mode="call_only",
        tmp_path=tmp_path, date_text=due.date().isoformat(),
    )
    occurrence = _occurrence(await _fact(server, env), cid, due)
    assert occurrence["tool_call_ids"] == []
    assert occurrence["verified"] is False


async def test_same_tool_two_commitments_do_not_share_evidence(
    server: Server, env: Env, tmp_path: Path
) -> None:
    await _grant(env.agent_id, "emotion_synthetic")
    now = FROZEN_NOW
    first = await _create_via_mcp(
        server, env, title="同一批承诺 A", due_at=await _next_trading_day(now),
        cadence="once", tools=["emotion_synthetic"], artifacts=[],
    )
    second = await _create_via_mcp(
        server, env, title="同一批承诺 B", due_at=await _next_trading_day(now),
        cadence="once", tools=["emotion_synthetic"], artifacts=[],
    )
    due = now - timedelta(minutes=1)
    for created in (first, second):
        await _move_due(server, created["commitment"]["commitment_id"], due)
    assert await _dispatch(now) >= 2
    # 服务端一次只给同一个 agent 一条逐事件唤醒，避免并发 run；两条承诺会先后被认领。
    claims = await _claim(server, env)
    assert len(claims) == 1
    first_item = claims[0]
    executed_id = first_item["event_payload"]["commitment_id"]
    other_id = (
        second["commitment"]["commitment_id"]
        if executed_id == first["commitment"]["commitment_id"]
        else first["commitment"]["commitment_id"]
    )
    snapshot = await _prompt(server, env, int(first_item["run_id"]))
    await _run_agent_turn(
        server, env, item=first_item, snapshot=snapshot, mode="tool_only",
        tmp_path=tmp_path, date_text=due.date().isoformat(),
    )
    # 第二条仍然在队列里；认领它会开一条自己的 run，但不会继承上一条的工具结果。
    second_claim = await _claim(server, env)
    assert len(second_claim) == 1
    assert second_claim[0]["event_payload"]["commitment_id"] == other_id
    fact = await _fact(server, env)
    a = _occurrence(fact, executed_id, due)
    b = _occurrence(fact, other_id, due)
    assert a["verified"] is True
    assert b["verified"] is False
    assert b["tool_call_ids"] == []


async def test_expired_occurrence_is_closed_without_replay_and_next_persisted(
    server: Server, env: Env
) -> None:
    await _grant(env.agent_id, "emotion_synthetic")
    now = FROZEN_NOW
    created = await _create_via_mcp(
        server,
        env,
        title="过期补看不重放",
        due_at=await _next_trading_day(now),
        cadence="every_trading_day",
        tools=["emotion_synthetic"],
        artifacts=[],
    )
    cid = created["commitment"]["commitment_id"]
    expired = now - timedelta(hours=2)
    await _move_due(server, cid, expired)
    dispatched = await _dispatch(now)
    assert dispatched == 0
    assert await _claim(server, env) == []
    rows = []
    async with session_scope() as session:
        rows = list(
            (
                await session.execute(
                    text(
                        "select due_at, status, dispatched_at from agenda_item "
                        "where commitment_id = :cid order by due_at"
                    ),
                    {"cid": cid},
                )
            ).mappings()
        )
    assert rows[0]["status"] == "done"
    assert rows[0]["dispatched_at"] is None
    assert len(rows) >= 2 and rows[-1]["due_at"] > now


async def test_revoked_tool_is_not_authorized(server: Server, env: Env) -> None:
    await _grant(env.agent_id, "emotion_synthetic")
    now = FROZEN_NOW
    created = await _create_via_mcp(
        server, env, title="撤权后不能补跑", due_at=await _next_trading_day(now),
        cadence="once", tools=["emotion_synthetic"], artifacts=[],
    )
    cid = created["commitment"]["commitment_id"]
    async with session_scope() as session:
        await SqlAgentRepository(session).revoke_readonly_tool(
            env.agent_id, "emotion_synthetic", revoked_at=now
        )
        await session.commit()
    fact = await _fact(server, env)
    item = next(
        item for item in fact["items"] if item["commitment"]["commitment_id"] == cid
    )
    assert item["scheduled"] is False or item["occurrences"][0]["status"] == "invalid"


async def test_duplicate_mcp_create_is_idempotent(server: Server, env: Env) -> None:
    due = await _next_trading_day(FROZEN_NOW)
    first = await _create_via_mcp(
        server, env, title="同一请求重试", due_at=due,
        cadence="once", tools=[], artifacts=[],
    )
    second = await _create_via_mcp(
        server, env, title="同一请求重试", due_at=due,
        cadence="once", tools=[], artifacts=[],
    )
    assert first["commitment"]["commitment_id"] == second["commitment"]["commitment_id"]
    assert second["idempotent_replay"] is True
    async with session_scope() as session:
        commitments = (
            await session.execute(
                text("select count(*) from agent_commitment where agent_id = :agent"),
                {"agent": env.agent_id},
            )
        ).scalar_one()
        agenda = (
            await session.execute(
                text(
                    "select count(*) from agenda_item where agent_id = :agent "
                    "and status = 'pending'"
                ),
                {"agent": env.agent_id},
            )
        ).scalar_one()
    assert commitments == 1
    assert agenda == 1
