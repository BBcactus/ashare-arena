"""下单授权的 fail-closed 判定：谁能置 full、会话头什么时候才作数。

背景一（item 129）：给 held 会话加了「每日 N 笔」额度，但此前 REST 的判据是「没有
`X-Arena-Session` 头 = full」。agent 拿 apikey 直连 REST（绕开 MCP 的会话头注入）
就回到 full，N 形同虚设——所以改成：

- 有会话头：按 run 的 origin 授权（`human:*` = full，平台事件 = held）；
- 没有会话头：**只有 owner 身份**（用户 JWT / 本地 dev）是 full，**apikey 一律 held**。

身份是凭证带出来的，不是请求头自愿声明的——agent 不能靠省略请求头给自己提权。

背景二（item 138）：会话号是 `wake:{id}`（可枚举的整数），所以「查得到 run」不足以
授权：还要 `run.agent_id` 就是当前 agent、且 run 还在跑。任何一条不满足 → 会话头
不作数（等价于没带头）→ apikey 降级 held、owner 仍 full，**不 403**。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from starlette.requests import Request

from app.identity.domain.models import AgentIdentity
from app.shared.events.domain.models import AccessLevel
from app.shared.events.infrastructure import access as access_module
from app.shared.events.infrastructure.access import access_of_session
from app.shared.kernel.errors import Forbidden
from app.shared.kernel.time import CN_TZ
from app.trading.api import routes as trading_routes
from app.trading.application.orders import PlaceOrderCommand, place_order
from app.trading.application.session_window import CODE_HELD_QUOTA_EXCEEDED
from tests.identity_fixtures import agent_uuid
from tests.test_trading_order_flow import FakeMarket, _quote, _settings, _setup

AGENT_ID = agent_uuid(1)

class _Agent:
    """只用到三个字段：id（会话归属校验）+ apikey 标记 + 每日自主额度。"""

    def __init__(self, quota: int, agent_id: UUID = AGENT_ID) -> None:
        self.id = agent_id
        self.max_held_orders_per_day = quota


def _identity(
    *, api_key_id: int | None, user_id: int | None = None, quota: int = 3, agent_id: UUID = AGENT_ID
):
    return AgentIdentity(
        principal=None,  # type: ignore[arg-type]  # 只验证授权判定，不碰 principal
        agent=_Agent(quota, agent_id),  # type: ignore[arg-type]
        api_key_id=api_key_id,
        user_id=user_id,
    )


def _request(session_id: str | None = None) -> Request:
    headers = [(b"accept", b"application/json")]
    if session_id is not None:
        headers.append((b"x-arena-session", session_id.encode()))
    return Request({"type": "http", "method": "POST", "path": "/api/v1/order", "headers": headers})


def _at(hh: int, mm: int) -> datetime:
    return datetime(2026, 11, 19, hh, mm, tzinfo=CN_TZ)


@pytest.fixture()
def run_db(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """`access_of_session` 的真查询跑在 sqlite 上（只建回查用到的列）。

    run_record 真实 DDL 带 PostgreSQL 的 `::jsonb`/时区默认值，sqlite 建不出来；
    这里手写最小列，`SELECT ... WHERE session_id = ?` 照真跑——校验的是归属/活性逻辑，
    不是 SQL 方言。
    """
    engine = create_engine(f"sqlite:///{tmp_path / 'access.db'}")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE run_record ("
                "id BIGINT PRIMARY KEY, agent_id CHAR(32) NOT NULL, "
                "session_id VARCHAR(128) NOT NULL, state VARCHAR(16) NOT NULL, "
                "outcome VARCHAR(16), failure_reason VARCHAR(255), "
                "token_used BIGINT NOT NULL DEFAULT 0, "
                # 成本列（item 111 / S1）：`_run()` 的 SELECT 会读到，缺列整条查询报错
                "token_measured BOOLEAN NOT NULL DEFAULT 0, "
                "token_input BIGINT NOT NULL DEFAULT 0, "
                "token_output BIGINT NOT NULL DEFAULT 0, "
                "token_cache_read BIGINT NOT NULL DEFAULT 0, "
                "token_cache_write BIGINT NOT NULL DEFAULT 0, "
                "token_billed BIGINT NOT NULL DEFAULT 0, "
                # 进度列（item 111 / S3）：`_run()` 的 SELECT 会读到
                "token_live BIGINT NOT NULL DEFAULT 0, "
                "usage_source VARCHAR(64) NOT NULL DEFAULT '', room_id BIGINT, "
                "origin VARCHAR(64) NOT NULL DEFAULT '', "
                "access VARCHAR(16) NOT NULL DEFAULT 'held', "
                "started_at DATETIME, last_heartbeat_at DATETIME, ended_at DATETIME)"
            )
        )
    session = Session(engine)

    class _Adapter:
        async def execute(self, statement):
            return session.execute(statement)

    @asynccontextmanager
    async def _fake_scope():
        yield _Adapter()

    monkeypatch.setattr(access_module, "session_scope", _fake_scope)

    def seed(
        *, session_id: str, agent_id: UUID, access: str = "held", state: str = "running"
    ) -> None:
        session.execute(
            text(
                "INSERT INTO run_record (id, agent_id, session_id, state, access)"
                " VALUES (:id, :agent_id, :session_id, :state, :access)"
            ),
            {
                "id": abs(hash(session_id)) % 10_000,
                "agent_id": agent_id.hex,
                "session_id": session_id,
                "state": state,
                "access": access,
            },
        )
        session.commit()

    try:
        yield seed
    finally:
        session.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_apikey_without_session_header_is_held() -> None:
    """堵住的口子：agent 的 apikey 不带会话头 → held（此前是 full）。"""
    access, session_id = await trading_routes._session_access(
        _request(), _identity(api_key_id=7)
    )
    assert access is AccessLevel.HELD
    assert session_id == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("run_access", "expected"),
    [("held", AccessLevel.HELD), ("full", AccessLevel.FULL)],
)
async def test_apikey_with_session_header_follows_origin(
    run_access: str, expected: AccessLevel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """自己的、还在跑的会话：按原 origin 规则（平台事件 = held，owner 指令 = full）。"""

    async def fake_access_of_session(session_id: str, *, agent_id: UUID) -> AccessLevel:
        assert session_id == "run-1"
        assert agent_id == AGENT_ID, "会话归属必须按当前 agent 校验"
        return AccessLevel(run_access)

    monkeypatch.setattr(trading_routes, "access_of_session", fake_access_of_session)
    access, session_id = await trading_routes._session_access(
        _request("run-1"), _identity(api_key_id=7)
    )
    assert access is expected
    assert session_id == "run-1"


@pytest.mark.asyncio
async def test_unusable_session_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """会话不可用（伪造 / 别人的 / 已收尾）→ api-key 调用降级 held，不因为「给了头」放行。"""

    async def fake_access_of_session(session_id: str, *, agent_id: UUID) -> None:
        return None

    monkeypatch.setattr(trading_routes, "access_of_session", fake_access_of_session)
    access, _ = await trading_routes._session_access(_request("run-gone"), _identity(api_key_id=7))
    assert access is AccessLevel.HELD


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id", [42, None])
async def test_owner_credential_without_session_header_is_full(user_id: int | None) -> None:
    """owner 身份（用户 JWT）与本地 dev 无凭证兜底：不带会话头仍是 full。"""
    identity = _identity(api_key_id=None, user_id=user_id)
    access, session_id = await trading_routes._session_access(_request(), identity)
    assert access is AccessLevel.FULL
    assert session_id == ""


@pytest.mark.asyncio
async def test_own_running_full_session_is_full(run_db) -> None:
    """绑定正向：本人 agent 名下、还在跑的 owner 指令 run → full。"""
    run_db(session_id="wake:7", agent_id=AGENT_ID, access="full", state="running")
    assert await access_of_session("wake:7", agent_id=AGENT_ID) is AccessLevel.FULL


@pytest.mark.asyncio
async def test_foreign_session_is_not_usable(run_db) -> None:
    """item 138 的核心断言：别人的 full 会话号（`wake:{id}` 挨个试）不授权。

    会话号可枚举，所以「查得到 → 按 full」就是把别人的 owner 指令借来下单。
    """
    run_db(session_id="wake:7", agent_id=agent_uuid(2), access="full", state="running")
    assert await access_of_session("wake:7", agent_id=AGENT_ID) is None


@pytest.mark.asyncio
async def test_closed_run_session_is_not_usable(run_db) -> None:
    """run 收尾后会话号仍查得到：不判活性的话历史 full run 可以永久复用。"""
    run_db(session_id="wake:7", agent_id=AGENT_ID, access="full", state="ok")
    assert await access_of_session("wake:7", agent_id=AGENT_ID) is None


@pytest.mark.asyncio
async def test_foreign_session_degrades_to_held_end_to_end(run_db) -> None:
    """链路断言：别人的 full 会话头 → 本次下单按 held 走（不 403，但拿不到 full）。"""
    run_db(session_id="wake:7", agent_id=agent_uuid(2), access="full", state="running")
    identity = _identity(api_key_id=7, agent_id=AGENT_ID)
    access, session_id = await trading_routes._session_access(_request("wake:7"), identity)
    assert access is AccessLevel.HELD
    # 会话号照样带下去落审计：事后要看得出「它声称是哪条会话」。
    assert session_id == "wake:7"


@pytest.mark.asyncio
async def test_apikey_without_header_exhausts_quota_while_owner_does_not() -> None:
    """端到端：同一条链路（_session_access → place_order），apikey 无头会被 N 拦住。"""
    repo, _ = _setup()
    now = _at(10, 0)
    market = FakeMarket(replace(_quote(), as_of=now))
    agent = _identity(api_key_id=7, quota=1)
    owner = _identity(api_key_id=None, user_id=42, quota=1)

    async def place(identity: AgentIdentity) -> None:
        access, session_id = await trading_routes._session_access(_request(), identity)
        cmd = PlaceOrderCommand(
            code="600000",
            side="buy",
            price=Decimal("10.00"),
            qty=100,
            session_access=access.value,
            session_id=session_id or None,
            held_order_quota=identity.agent.max_held_orders_per_day,
        )
        await place_order(repo, market, _settings(), cmd, now=now)

    await place(agent)  # 第 1 笔用掉当日自主额度
    with pytest.raises(Forbidden) as excinfo:
        await place(agent)  # 第 2 笔：apikey 没有会话头也算 held，超 N 被拒
    assert excinfo.value.code == CODE_HELD_QUOTA_EXCEEDED
    assert "1/1" in excinfo.value.message

    await place(owner)  # owner 身份不受 N 约束
    assert len(repo.orders) == 2
