"""下单授权的 fail-closed 判定（item 129 补丁）：谁能置 full。

背景：item 129 给 held 会话加了「每日 N 笔」额度，但此前 REST 的判据是「没有
`X-Arena-Session` 头 = full」。agent 拿 apikey 直连 REST（绕开 MCP 的会话头注入）
就回到 full，N 形同虚设——所以改成：

- 有会话头：按 run 的 origin 授权（`human:*` = full，平台事件 = held），查不到按 held；
- 没有会话头：**只有 owner 身份**（用户 JWT / 本地 dev）是 full，**apikey 一律 held**。

身份是凭证带出来的，不是请求头自愿声明的——agent 不能靠省略请求头给自己提权。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from decimal import Decimal

import pytest
from starlette.requests import Request

from app.identity.domain.models import AgentIdentity
from app.shared.events.domain.models import AccessLevel
from app.shared.kernel.errors import Forbidden
from app.shared.kernel.time import CN_TZ
from app.trading.api import routes as trading_routes
from app.trading.application.orders import PlaceOrderCommand, place_order
from app.trading.application.session_window import CODE_HELD_QUOTA_EXCEEDED
from tests.test_trading_order_flow import FakeMarket, _quote, _settings, _setup


class _Agent:
    """只用到两个字段：身份的 apikey 标记 + 每日自主额度。"""

    def __init__(self, quota: int) -> None:
        self.max_held_orders_per_day = quota


def _identity(*, api_key_id: int | None, user_id: int | None = None, quota: int = 3):
    return AgentIdentity(
        principal=None,  # type: ignore[arg-type]  # 只验证授权判定，不碰 principal
        agent=_Agent(quota),  # type: ignore[arg-type]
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
    """带头时按原 origin 规则：平台事件 = held，owner 指令（human 来源）= full。"""

    async def fake_access_of_session(session_id: str) -> AccessLevel:
        assert session_id == "run-1"
        return AccessLevel(run_access)

    monkeypatch.setattr(trading_routes, "access_of_session", fake_access_of_session)
    access, session_id = await trading_routes._session_access(
        _request("run-1"), _identity(api_key_id=7)
    )
    assert access is expected
    assert session_id == "run-1"


@pytest.mark.asyncio
async def test_unknown_session_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """会话查不到（已回收 / 伪造）→ held，不因为「查不到」就放行。"""

    async def fake_access_of_session(session_id: str) -> None:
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