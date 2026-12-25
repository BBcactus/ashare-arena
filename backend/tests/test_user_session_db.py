"""用户会话撤销真库回归（item 224，`docs/security.md` §一「会话撤销与刷新族」）。

九条用例逐条对应「先红后绿」判据（摘除点见各用例 docstring）：

1. 登出后旧 access 立即 401；
2. refresh 轮换正常、旧票重放触发整族撤销 + 审计；
3. 管理员重置与 `token_version` 同事务撤销会话表（行为一致）；
4. 管理员停用同口径；
5. 无 `jti` 旧 token 兼容窗口：登出不影响、改口令即失效；
6. SSE 已建立连接在下一次复查内断流并推 `auth_revoked`；
7. 审计写失败 → 撤销不落库（同事务回滚）；
8. 过期回收分批不误删未过期/保留期内行、批次封顶生效；
9. `logout all=true` 撤该用户全部族；
10. `/mcp/account` 继承撤销判定（`AccountMcpAuthMiddleware` 走 `user_from_token`）。

迁移 `upgrade/downgrade` 往返与「存量不回填」按 `tests/test_migrations.py` 的既有口径
在真库手工实测（命令与结果见 PR 描述），本文件用已升好头的库跑。
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from starlette.requests import Request

from app.agent.api import routes as agent_routes
from app.identity.api.deps import user_identity
from app.identity.application.admin_users import ResetUserPassword, SetUserStatus
from app.identity.application.user_sessions import PurgeExpiredUserSessions
from app.identity.application.users import RegisterUser
from app.identity.infrastructure.session_repository import SqlUserSession
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.jwt import encode_token
from app.shared.kernel.time import now_utc

LOOP_SCOPE = "session"
module_loop = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

PASSWORD = "correct-pass-1"
NEW_PASSWORD = "reset-pass-2"
REFRESH_COOKIE = "arena_refresh"
AUTH_REVOKED = "event: auth_revoked"


def _tag() -> str:
    return "ses" + uuid.uuid4().hex[:10]


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _seed_user(client: AsyncClient, username: str) -> uuid.UUID:
    """用例层建用户（对齐 `test_user_token_version`）：路由注册有 IP 配额，
    本文件用例数超过 5 个窗口限额，注册不属于本片被测行为，不走 HTTP。"""
    async with session_scope() as session:
        user = await RegisterUser(SqlIdentityRepository(session)).execute(
            username=username, password=PASSWORD
        )
        return user.id


def _refresh_from_headers(headers) -> str:
    for raw in headers.get_list("set-cookie"):
        if raw.startswith(f"{REFRESH_COOKIE}="):
            return raw.split(";", 1)[0].split("=", 1)[1]
    raise AssertionError("登录/刷新响应没有 refresh Cookie")


async def _login(client: AsyncClient, username: str, password: str = PASSWORD) -> tuple[str, str]:
    """返回 (access_token, refresh 明文)。refresh 从 Set-Cookie 头取，
    后续出示旧票一律显式 `Cookie:` 头（httpx 仅在无显式头时才用 jar）。"""
    resp = await client.post(
        "/api/v1/auth/login", json={"username": username, "password": password}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["access_token"], _refresh_from_headers(resp.headers)


async def _me(client: AsyncClient, token: str):
    return await client.get("/api/v1/auth/me", headers=_bearer(token))


async def _session_rows(user_id: uuid.UUID) -> list:
    async with session_scope() as session:
        return (
            await session.execute(
                text(
                    "SELECT id, family_id, revoked_at, revoke_reason FROM user_session"
                    " WHERE user_id = :uid ORDER BY created_at"
                ),
                {"uid": str(user_id)},
            )
        ).fetchall()


async def _seed_agent(user_id: uuid.UUID, tag: str) -> uuid.UUID:
    """直接落一个归属该用户的 agent（对齐 `test_user_token_version` 的写法）。"""
    async with session_scope() as session:
        principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('agent', :name) RETURNING id"
                ),
                {"name": f"{tag}-agent"},
            )
        ).scalar_one()
        return (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, "
                    "owner_user_id) VALUES (:pid, :name, '稳健打板手', :ns, :owner) "
                    "RETURNING id"
                ),
                {
                    "pid": principal_id,
                    "name": f"{tag}-agent",
                    "ns": f"agent.{tag}",
                    "owner": user_id,
                },
            )
        ).scalar_one()


# ------------------------------------------------------------------ 1 登出即失效


@module_loop
async def test_logout_revokes_access_immediately(api_client: AsyncClient) -> None:
    """摘除点：`deps.user_from_token` 里删掉 `_ensure_access_session_live` → 本用例红
    （旧 access 登出后仍 200）。同时验证同族 refresh 一并作废。"""
    name = _tag()
    await _seed_user(api_client, name)
    access, refresh = await _login(api_client, name)
    assert (await _me(api_client, access)).status_code == 200

    resp = await api_client.post(
        "/api/v1/auth/logout", json={}, headers=_bearer(access)
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["revoked"] >= 1

    blocked = await _me(api_client, access)
    assert blocked.status_code == 401
    assert blocked.json()["data"]["code"] == "auth.token_invalid"

    # 撤销是族级的：登出后再出示这次登录的 refresh，也换不出新票。
    stale = await api_client.post(
        "/api/v1/auth/refresh", headers={"Cookie": f"{REFRESH_COOKIE}={refresh}"}
    )
    assert stale.status_code == 401
    assert stale.json()["data"]["code"] == "auth.token_invalid"


# --------------------------------------------------- 1.5 令牌时长与 Cookie 属性（spec §2）


@module_loop
async def test_login_token_lifetimes_and_cookie_flags(api_client: AsyncClient) -> None:
    """默认 access 15 分钟 / refresh 30 天 / Cookie HttpOnly+SameSite=Lax+Path。

    摘除点：`config.user_access_ttl_minutes` 或 `user_refresh_ttl_days` 默认值改动、
    `LoginUser` 传参错位、Cookie 漏 `HttpOnly`/`Path` → 相应断言红。
    """
    from datetime import UTC, datetime

    from app.core.config import settings
    from app.shared.kernel.jwt import decode_token

    name = _tag()
    user_id = await _seed_user(api_client, name)
    resp = await api_client.post(
        "/api/v1/auth/login", json={"username": name, "password": PASSWORD}
    )
    assert resp.status_code == 200, resp.text
    access = resp.json()["data"]["access_token"]
    body_exp = datetime.fromisoformat(resp.json()["data"]["expires_at"])

    # access 载荷 `exp` 与响应 `expires_at` 都按 `USER_ACCESS_TTL_MINUTES`（默认 15 分）。
    payload = decode_token(access, secret=settings.user_jwt_secret)
    assert payload["typ"] == "access"
    assert payload.get("jti")
    access_claims_exp = datetime.fromtimestamp(payload["exp"], tz=UTC)
    access_issued_at = datetime.fromtimestamp(payload["iat"], tz=UTC)
    minutes = (access_claims_exp - access_issued_at).total_seconds() / 60
    assert abs(minutes - settings.user_access_ttl_minutes) < 1.0
    assert abs((body_exp - access_issued_at).total_seconds() / 60 - settings.user_access_ttl_minutes) < 1.0

    # 行的 `expires_at` 按 refresh 天数（默认 30 天），远长于 access。
    async with session_scope() as session:
        row_exp = (
            await session.execute(
                text("SELECT expires_at FROM user_session WHERE user_id = :uid"),
                {"uid": str(user_id)},
            )
        ).scalar_one()
    days = (row_exp - now_utc()).total_seconds() / 86400
    assert abs(days - settings.user_refresh_ttl_days) < 1.0

    # Cookie 属性：HttpOnly + SameSite=Lax + Path=/api/v1/auth（Secure 由 dev 推导为 False）。
    cookie = next(
        raw
        for raw in resp.headers.get_list("set-cookie")
        if raw.startswith(f"{REFRESH_COOKIE}=")
    )
    assert "HttpOnly" in cookie
    assert "samesite=lax" in cookie.lower()
    assert "Path=/api/v1/auth" in cookie
    # refresh 明文绝不进响应体（前端脚本读不到）。
    assert "refresh" not in resp.json()["data"]


# ------------------------------------------------------------------ 2 轮换与重放


@module_loop
async def test_refresh_reuse_revokes_whole_family_and_audits(
    api_client: AsyncClient,
) -> None:
    """摘除点：删掉 `RefreshUserSession.execute` 的 `row.revoked` 重用分支 →
    重放旧票会拿到新票、族不撤销、审计没有，本用例红。"""
    name = _tag()
    user_id = await _seed_user(api_client, name)
    old_access, old_refresh = await _login(api_client, name)

    rotated = await api_client.post("/api/v1/auth/refresh")
    assert rotated.status_code == 200, rotated.text
    new_access = rotated.json()["data"]["access_token"]
    new_refresh = _refresh_from_headers(rotated.headers)
    assert (await _me(api_client, new_access)).status_code == 200
    # 轮换即作废旧 access（一行同时锚 access 与 refresh）。
    assert (await _me(api_client, old_access)).status_code == 401

    # 重用检测：旧 refresh 再出示 → 整族撤销 + 审计。
    replay = await api_client.post(
        "/api/v1/auth/refresh", headers={"Cookie": f"{REFRESH_COOKIE}={old_refresh}"}
    )
    assert replay.status_code == 401, replay.text
    assert replay.json()["data"]["code"] == "auth.token_invalid"

    # 族级后果：链上的新 access / 新 refresh 也全灭。
    assert (await _me(api_client, new_access)).status_code == 401
    poisoned = await api_client.post(
        "/api/v1/auth/refresh", headers={"Cookie": f"{REFRESH_COOKIE}={new_refresh}"}
    )
    assert poisoned.status_code == 401

    rows = await _session_rows(user_id)
    assert rows and all(row.revoked_at is not None for row in rows)
    reasons = {row.revoke_reason for row in rows}
    assert {"rotated", "reuse_detected"} <= reasons

    async with session_scope() as session:
        audit = (
            await session.execute(
                text(
                    "SELECT result, detail FROM audit_log"
                    " WHERE action='auth.session.reuse_detected'"
                    " AND subject_id IN (SELECT DISTINCT family_id::text FROM user_session"
                    " WHERE user_id = :uid)"
                ),
                {"uid": str(user_id)},
            )
        ).fetchall()
    assert audit, "重用检测必须落审计（盗用信号可追）"
    assert audit[0].result == "rejected"
    assert "revoked_rows" in str(audit[0].detail)


# ------------------------------------------------------------------ 3/4 管理面撤销一致


@module_loop
async def test_admin_reset_revokes_session_table_with_watermark(
    api_client: AsyncClient,
) -> None:
    """摘除点：`ResetUserPassword` 里删掉 `revoke_all_for_user` → 表状态断言红
    （行仍活）而 HTTP 断言仍绿——只测 401 测不出撤销表与水位脱节，
    两条机制必须同事务、同结果。"""
    name = _tag()
    user_id = await _seed_user(api_client, name)
    access, refresh = await _login(api_client, name)
    assert (await _me(api_client, access)).status_code == 200

    async with session_scope() as session:
        await ResetUserPassword(
            SqlIdentityRepository(session), sessions=SqlUserSession(session)
        ).execute(user_id, password=NEW_PASSWORD)

    rows = await _session_rows(user_id)
    assert rows and all(row.revoked_at is not None for row in rows)
    assert all(row.revoke_reason == "password_reset" for row in rows)

    blocked = await _me(api_client, access)
    assert blocked.status_code == 401
    assert blocked.json()["data"]["code"] == "auth.token_invalid"
    stale_refresh = await api_client.post(
        "/api/v1/auth/refresh", headers={"Cookie": f"{REFRESH_COOKIE}={refresh}"}
    )
    assert stale_refresh.status_code == 401

    # 新口令重登正常（新族新票）。
    access2, _ = await _login(api_client, name, NEW_PASSWORD)
    assert (await _me(api_client, access2)).status_code == 200


@module_loop
async def test_admin_disable_revokes_rows_and_blocks_channel(
    api_client: AsyncClient,
) -> None:
    """摘除点：`SetUserStatus` 的撤销分支删掉 → 行仍活，表断言红。"""
    name = _tag()
    user_id = await _seed_user(api_client, name)
    access, _ = await _login(api_client, name)

    async with session_scope() as session:
        await SetUserStatus(
            SqlIdentityRepository(session), sessions=SqlUserSession(session)
        ).execute(user_id, status="disabled")

    rows = await _session_rows(user_id)
    assert rows and all(row.revoked_at is not None for row in rows)
    assert all(row.revoke_reason == "admin_disabled" for row in rows)
    resp = await _me(api_client, access)
    # 停用通道既有口径：`load_user` 报 403 `auth.user_disabled`（不是重新发明 401）；
    # 撤销表此时同样已落终态，两条机制行为一致（重启用后必须重新登录拿新票）。
    assert resp.status_code == 403
    assert resp.json()["data"]["code"] == "auth.user_disabled"


# ------------------------------------------------------------------ 5 兼容窗口


@module_loop
async def test_legacy_token_without_jti_survives_logout_dies_on_reset(
    api_client: AsyncClient,
) -> None:
    """升级前签发的无 `jti` token：兼容窗口内继续按 `token_version` 水位校验。

    摘除点：把 `_ensure_access_session_live` 改成「缺 `jti` 一律拒」→ 第一段断言红
    （老用户被大爆炸踢下线）；删掉水位比对 → 第二段断言红。
    这正是要在文档写清的边界：**登出类撤销只对带 `jti` 的新 token 生效**，
    要立刻清场走「改口令推水位」这条既有原子路径。
    """
    from app.core.config import settings

    name = _tag()
    user_id = await _seed_user(api_client, name)
    async with session_scope() as session:
        user = await SqlIdentityRepository(session).get_user_by_id(user_id)
    legacy_token, _ = encode_token(
        subject=user.principal_id,
        claims={"uid": str(user.id), "name": user.username, "ver": user.token_version},
        secret=settings.user_jwt_secret,
        ttl_hours=1,  # 旧形态：typ=user、无 jti
    )
    assert (await _me(api_client, legacy_token)).status_code == 200

    logout = await api_client.post(
        "/api/v1/auth/logout", json={"all": True}, headers=_bearer(legacy_token)
    )
    assert logout.status_code == 200, logout.text
    assert logout.json()["data"]["revoked"] == 0
    assert (await _me(api_client, legacy_token)).status_code == 200

    async with session_scope() as session:
        await ResetUserPassword(
            SqlIdentityRepository(session), sessions=SqlUserSession(session)
        ).execute(user_id, password=NEW_PASSWORD)
    revoked = await _me(api_client, legacy_token)
    assert revoked.status_code == 401
    assert revoked.json()["data"]["code"] == "auth.token_invalid"


# ------------------------------------------------------------------ 6 SSE 复查


def _stream_request() -> Request:
    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(
        {"type": "http", "method": "GET", "path": "/", "headers": []}, receive
    )


@module_loop
async def test_sse_stream_stops_on_next_recheck_after_logout(
    api_client: AsyncClient, monkeypatch
) -> None:
    """摘除点：`identity_credentials_current` 的用户 JWT 分支删掉 jti 复查（或建流时
    没带 `auth_jti`）→ 流永不断，本用例超时红。"""
    monkeypatch.setattr(agent_routes, "SSE_AUTH_RECHECK_SECONDS", 0.0)
    name = _tag()
    user_id = await _seed_user(api_client, name)
    access, _ = await _login(api_client, name)
    agent_id = await _seed_agent(user_id, name)
    identity = await user_identity(access, str(agent_id))
    assert identity.auth_jti is not None  # 建流身份必须携带撤销锚点

    response = agent_routes.stream_chat_messages(
        request=_stream_request(), identity=identity, after_id=0, limit=100
    )

    async def drain() -> str:
        chunks: list[str] = []
        async for chunk in response.body_iterator:
            chunks.append(chunk if isinstance(chunk, str) else chunk.decode())
        return "".join(chunks)

    task = asyncio.create_task(drain())
    await asyncio.sleep(0.2)  # 生成器进入流式循环（连接「已建立」）

    logout = await api_client.post(
        "/api/v1/auth/logout", json={}, headers=_bearer(access)
    )
    assert logout.status_code == 200, logout.text

    out = await asyncio.wait_for(task, timeout=10)
    assert AUTH_REVOKED in out
    assert '"code": "auth.token_invalid"' in out


# ------------------------------------------------------------------ 7 审计同事务


@module_loop
async def test_logout_audit_failure_rolls_back_revoke(
    api_client: AsyncClient, monkeypatch
) -> None:
    """反向注入：若登出先 commit 撤销、再写审计，这里审计炸了撤销也已经落了库——
    「行保持未撤销 + 旧票仍可用」才证明撤销与审计真的在同一事务。"""
    name = _tag()
    user_id = await _seed_user(api_client, name)
    access, _ = await _login(api_client, name)

    from app.identity.api import user_routes

    async def _boom(*args, **kwargs):
        raise RuntimeError("audit down (injected)")

    monkeypatch.setattr(user_routes, "audit_record", _boom)
    with pytest.raises(RuntimeError, match="audit down"):
        await api_client.post(
            "/api/v1/auth/logout", json={}, headers=_bearer(access)
        )

    assert (await _me(api_client, access)).status_code == 200
    rows = await _session_rows(user_id)
    assert rows and all(row.revoked_at is None for row in rows)


# ------------------------------------------------------------------ 8 回收安全


@module_loop
async def test_purge_expired_batches_never_touch_live_rows(
    api_client: AsyncClient,
) -> None:
    """摘除点：cutoff 若漏减保留期（用 `now`）→ 保留期内行被删，断言红；
    去掉批次封顶 → 一次删光，`deleted == 4` 断言红。"""
    name = _tag()
    user_id = await _seed_user(api_client, name)
    now = now_utc()
    ids: dict[str, uuid.UUID] = {}

    async with session_scope() as session:
        store = SqlUserSession(session)
        specs = {
            "live": now + timedelta(days=20),          # 未过期：绝不许删
            "in_retention": now - timedelta(days=1),   # 过期但在 7 天保留期内
            "gone_a": now - timedelta(days=8),         # 超保留期（最年轻的过期行，封顶后幸存）
            "gone_b": now - timedelta(days=9),
            "gone_c": now - timedelta(days=30),
            "gone_d": now - timedelta(days=40),
            "gone_e": now - timedelta(days=50),
        }
        for key, expires_at in specs.items():
            ids[key] = uuid.uuid4()
            await store.create(
                session_id=ids[key],
                user_id=user_id,
                family_id=uuid.uuid4(),
                refresh_hash=f"hash-{key}-{uuid.uuid4().hex}",
                expires_at=expires_at,
                device_label="test",
                ip_token=None,
                now=now,
            )
        await session.commit()

    async with session_scope() as session:
        deleted = await PurgeExpiredUserSessions(
            SqlUserSession(session),
            retention_days=7,
            batch_size=2,
            max_batches=2,  # 5 张超期票、每批 2 张、封顶 2 批 → 只删 4，最年轻的过期行幸存
        ).execute(now=now)
    assert deleted == 4

    async with session_scope() as session:
        left = set(
            (
                await session.execute(
                    text("SELECT id FROM user_session WHERE user_id = :uid"),
                    {"uid": str(user_id)},
                )
            )
            .scalars()
            .all()
        )
    assert left == {ids["live"], ids["in_retention"], ids["gone_a"]}

    # 再跑一轮（封顶放开），确认「删到 0 才停」且活票/保留期内行始终不动。
    async with session_scope() as session:
        deleted_more = await PurgeExpiredUserSessions(
            SqlUserSession(session),
            retention_days=7,
            batch_size=10,
            max_batches=10,
        ).execute(now=now)
    assert deleted_more == 1
    async with session_scope() as session:
        left = set(
            (
                await session.execute(
                    text("SELECT id FROM user_session WHERE user_id = :uid"),
                    {"uid": str(user_id)},
                )
            )
            .scalars()
            .all()
        )
    assert left == {ids["live"], ids["in_retention"]}


# ------------------------------------------------------------------ 9 all=true


@module_loop
async def test_logout_all_revokes_every_family(api_client: AsyncClient) -> None:
    """摘除点：`LogoutUserSession.execute` 的 `all_sessions` 若只撤单族 →
    第二台「设备」的族还活着，断言红。"""
    name = _tag()
    user_id = await _seed_user(api_client, name)
    access_a, _ = await _login(api_client, name)  # 族 1
    access_b, _ = await _login(api_client, name)  # 族 2

    logout = await api_client.post(
        "/api/v1/auth/logout", json={"all": True}, headers=_bearer(access_a)
    )
    assert logout.status_code == 200, logout.text
    assert logout.json()["data"]["revoked"] >= 2

    assert (await _me(api_client, access_a)).status_code == 401
    assert (await _me(api_client, access_b)).status_code == 401
    rows = await _session_rows(user_id)
    assert rows and all(row.revoked_at is not None for row in rows)
    assert {row.revoke_reason for row in rows} == {"logout_all"}


# ------------------------------------------------------------------ 10 MCP 继承


@module_loop
async def test_mcp_account_inherits_revocation(api_client: AsyncClient) -> None:
    """`/mcp/account` 走 `user_from_token`，撤销判定自动继承（不许各写一份）。

    摘除点：中间件若绕过 `user_from_token` 只验签 → 登出后的票仍能过闸，断言红。
    """
    name = _tag()
    await _seed_user(api_client, name)
    access, _ = await _login(api_client, name)

    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "0"},
        },
    }
    headers = {
        **_bearer(access),
        "Accept": "application/json, text/event-stream",
    }
    try:
        ok = await api_client.post("/mcp/account", json=init, headers=headers)
        # 测试夹具不跑 MCP lifespan（task group 未初始化），有效票会穿透鉴权层后
        # 在传输层炸 RuntimeError——这本身就证明鉴权放行了；有响应则只要不是 401。
        assert ok.status_code != 401, f"有效票不该被账户 MCP 拒：{ok.status_code}"
    except RuntimeError as exc:  # pragma: no cover - 取决于 mcp 版本行为
        assert "Task group is not initialized" in str(exc)

    logout = await api_client.post(
        "/api/v1/auth/logout", json={}, headers=_bearer(access)
    )
    assert logout.status_code == 200, logout.text

    denied = await api_client.post("/mcp/account", json=init, headers=headers)
    assert denied.status_code == 401


@module_loop
async def test_agent_channel_rejects_after_logout(api_client: AsyncClient) -> None:
    """用户 JWT 的 agent 工具通道（`_resolve_agent → user_identity`，MCP 工具转 REST
    走的正是这条路）：登出后必须立即 401，与 REST 用户通道同闸。

    摘除点：删掉 `user_identity` 里的 `_ensure_access_session_live` → 本用例红
    （登出后 `/wakes` 仍 200，agent 通道成了撤销的漏网入口）。
    """
    name = _tag()
    user_id = await _seed_user(api_client, name)
    access, _ = await _login(api_client, name)
    agent_id = await _seed_agent(user_id, name)
    headers = {**_bearer(access), "X-Arena-Agent": str(agent_id)}
    ok = await api_client.get("/api/v1/wakes", headers=headers)
    assert ok.status_code == 200, ok.text

    logout = await api_client.post(
        "/api/v1/auth/logout", json={}, headers=_bearer(access)
    )
    assert logout.status_code == 200, logout.text

    blocked = await api_client.get("/api/v1/wakes", headers=headers)
    assert blocked.status_code == 401
    assert blocked.json()["data"]["code"] == "auth.token_invalid"
