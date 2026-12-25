"""用户会话撤销真库回归（item 224，`docs/security.md` §一「会话撤销与刷新族」）。

二十一条用例（第 17 条按三种撤销原因参数化，收集到 23 个用例）逐条对应「先红后绿」判据
（摘除点见各用例 docstring）：

1. 登出后旧 access 立即 401；
2. 登录签发的时长与 Cookie 属性：access 时长按 `USER_ACCESS_TTL_MINUTES`、行 `expires_at`
   按 `USER_REFRESH_TTL_DAYS`、Cookie 带 HttpOnly / SameSite=Lax / Path=`/api/v1/auth`，
   refresh 明文不进响应体；
3. 登录拿不到会话行 → 抛可诊断的 `RuntimeError`，而不是会被 `python -O` 剥掉的 `assert`；
4. 同一张旧 refresh 被两个请求同时出示 → 只签得出一条链、整族撤销 + 重用审计（并发双花）；
5. refresh 轮换正常、旧票重放触发整族撤销 + 审计；
6. 管理员重置与 `token_version` 同事务撤销会话表（行为一致）；
7. 管理员停用同口径；
8. 无 `jti` 旧 token 兼容窗口：登出不影响、改口令即失效；
9. `jti` 不是合法 UUID 的 access 调登出 → 幂等退到 refresh Cookie 支路或 401，不得 500；
10. SSE 已建立连接在下一次复查内断流并推 `auth_revoked`；
11. 审计写失败 → 撤销不落库（同事务回滚）；
12. 过期回收分批不误删未过期/保留期内行、批次封顶生效；
13. `logout all=true` 撤该用户全部族；
14. `/mcp/account` 继承撤销判定（`AccountMcpAuthMiddleware` 走 `user_from_token`）；
15. agent 工具通道（`_resolve_agent → user_identity`，MCP 工具转 REST 走这条）登出后立即 401，
    与 REST 用户通道同闸；
16. 「退出所有设备」后旧设备刷新 → 普通 401，**不写** `auth.session.reuse_detected`
    审计、不改写作废原因（N2：只有 `rotated` 再出示才算盗用）；
17. 因改口令 / 管理员停用 / 此前重用被撤的票再出示 → 同样只回 401、不写盗用审计（N2）；
18. refresh 的每条失败响应（无 Cookie / 未知票 / 重用）都带清 Cookie 的 `Set-Cookie`，
    属性与签发一致（N3：`raise` 路径上注入的 `Response` 头不会进最终响应）；
19. refresh 连续失败按来源 IP 节流到上限后回 429 + `Retry-After`（P3-4，复用既有
    `auth_throttle`，不新增表与配置项）；
20. 管理员重置路由：审计写失败 → 口令、`token_version`、`credential_version`、会话撤销
    **全部回滚**（N1：提交点上移到路由，撤销与审计同事务）；
21. 管理员停用路由同口径：状态、会话撤销、审计一起回滚（N1）。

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
                    "SELECT id, family_id, revoked_at, revoke_reason, last_used_at"
                    " FROM user_session WHERE user_id = :uid ORDER BY created_at"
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


async def _reuse_audit_count(user_id: uuid.UUID) -> int:
    """该用户名下族的重用审计条数（N2 的分流判据就看它的增量）。"""
    async with session_scope() as session:
        return (
            await session.execute(
                text(
                    "SELECT count(*) FROM audit_log"
                    " WHERE action='auth.session.reuse_detected'"
                    " AND subject_id IN (SELECT DISTINCT family_id::text FROM user_session"
                    " WHERE user_id = :uid)"
                ),
                {"uid": str(user_id)},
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
    assert len(audit) == 1, f"一次重放只该落一条盗用审计，实际 {len(audit)} 条"
    assert audit[0].result == "rejected"
    assert "revoked_rows" in str(audit[0].detail)


# ------------------------------------------------- 5a 正常撤销后的旧票不是盗用信号（N2）


@module_loop
async def test_logout_all_replay_is_plain_401_not_reuse(
    api_client: AsyncClient,
) -> None:
    """摘除点：把 `_is_rotated_reuse` 固定成 `True`（= 本片之前的口径「出示已撤销行即重用」）
    → 本用例红：这里会多出一条 `auth.session.reuse_detected` 审计、旧行被 `mark_used`。

    被盯的是告警口径：`docs/deployment.md` §五要求该审计「应接近 0、突增是盗用信号」。
    「退出所有设备」是设计内操作，N 台设备各落一条疑似盗用会让这条指标常年被自己的功能填满。
    """
    name = _tag()
    user_id = await _seed_user(api_client, name)
    access1, _refresh1 = await _login(api_client, name)
    _access2, refresh2 = await _login(api_client, name)  # 另一台设备 = 另一族

    out = await api_client.post(
        "/api/v1/auth/logout", json={"all": True}, headers=_bearer(access1)
    )
    assert out.status_code == 200, out.text
    assert out.json()["data"]["revoked"] >= 2
    before = await _reuse_audit_count(user_id)

    stale = await api_client.post(
        "/api/v1/auth/refresh", headers={"Cookie": f"{REFRESH_COOKIE}={refresh2}"}
    )
    assert stale.status_code == 401, stale.text
    assert stale.json()["data"]["code"] == "auth.token_invalid"

    assert await _reuse_audit_count(user_id) == before, (
        "因正常操作被撤的票再出示，不该记成疑似盗用"
    )
    rows = await _session_rows(user_id)
    assert rows and all(r.revoked_at is not None for r in rows)
    assert {r.revoke_reason for r in rows} == {"logout_all"}, (
        "分流后的普通 401 不能再改写作废原因（族已是 logout_all 终态）"
    )


@pytest.mark.parametrize("reason", ["password_reset", "admin_disabled", "reuse_detected"])
@module_loop
async def test_ops_revoked_reasons_are_not_reuse(
    api_client: AsyncClient, reason: str
) -> None:
    """其余「因正常操作整体撤销」的原因同样只回 401，不写盗用审计。

    这三条链路（改口令 / 管理员停用 / 此前已判过的重用）各自的撤销动作由用例 6、7 覆盖，
    这里只把行写成对应原因后重放旧票，专测 `_is_rotated_reuse` 的分流表；缺一条就会让
    对应用户每次重登前都先吃一条伪盗用告警。
    """
    name = _tag()
    user_id = await _seed_user(api_client, name)
    _access, refresh = await _login(api_client, name)
    rotated = await api_client.post("/api/v1/auth/refresh")
    assert rotated.status_code == 200, rotated.text
    async with session_scope() as session:
        changed = await session.execute(
            text(
                "UPDATE user_session SET revoke_reason = :r"
                " WHERE user_id = :uid AND revoke_reason = 'rotated'"
            ),
            {"r": reason, "uid": str(user_id)},
        )
    assert changed.rowcount == 1  # 前置条件：确实有一行被写成该原因
    before = await _reuse_audit_count(user_id)

    replay = await api_client.post(
        "/api/v1/auth/refresh", headers={"Cookie": f"{REFRESH_COOKIE}={refresh}"}
    )
    assert replay.status_code == 401, replay.text
    assert await _reuse_audit_count(user_id) == before


# --------------------------------------------- 5b refresh 失败响应必须清 Cookie（N3）


@module_loop
async def test_refresh_failure_clears_refresh_cookie(api_client: AsyncClient) -> None:
    """摘除点：把失败路径改回「先 `response.delete_cookie()` 再 raise」→ 本用例红：
    401 响应里没有那条清除头（FastAPI 只在**正常返回**时合并注入 `Response` 的头）。

    留着废票的后果与 N2 连着：客户端下一轮原样重放同一张已撤票，把一次正常撤销放大成
    反复失败（若分流也做错，就是反复伪盗用告警）。
    """
    name = _tag()
    await _seed_user(api_client, name)
    _access, refresh = await _login(api_client, name)
    rotated = await api_client.post("/api/v1/auth/refresh")
    assert rotated.status_code == 200, rotated.text

    cases = {
        # 必须显式给 `Cookie:` 头：`api_client` 有共享 cookie jar，不给时它会把上一次成功
        # 刷新签发的活票自动带上行，那就是一次正常轮换而不是失败路径。
        "Cookie 里没有 refresh": {"Cookie": "unrelated=1"},
        "未知票": {"Cookie": f"{REFRESH_COOKIE}=never-issued-token"},
        "已换发的旧票（重用）": {"Cookie": f"{REFRESH_COOKIE}={refresh}"},
    }
    for label, headers in cases.items():
        resp = await api_client.post("/api/v1/auth/refresh", headers=headers)
        assert resp.status_code == 401, (label, resp.text)
        cleared = [
            v
            for v in resp.headers.get_list("set-cookie")
            if v.split("=", 1)[0].strip('"') == REFRESH_COOKIE
        ]
        assert cleared, f"{label}：401 必须带清 Cookie 头"
        head = cleared[0]
        assert head.split(";", 1)[0].replace('"', "") == f"{REFRESH_COOKIE}=", head
        assert "Path=/api/v1/auth" in head, head
        assert "HttpOnly" in head, head
        assert "SameSite=lax" in head, head
        assert "Max-Age=0" in head, head


# ------------------------------------------------- 5c refresh 失败按 IP 节流（P3-4/N2）


@module_loop
async def test_refresh_failures_are_throttled_per_ip(
    api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """摘除点：去掉 `record_failure` / 锁定预检 → 本用例红（无限次 401，永不 429）。

    节流复用既有 `auth_throttle` 设施与登录的单 IP 预算（`_user_refresh_policy()`），
    只换 key 命名空间，不新增表、不新增配置项。
    """
    from app.core.config import settings as app_settings

    name = _tag()
    await _seed_user(api_client, name)
    # `_user_refresh_policy()` 每次请求现读，所以这里只改这 3 项、不改代码默认值。
    monkeypatch.setattr(app_settings, "user_login_ip_max_attempts", 3, raising=False)
    async with session_scope() as session:  # 干净起点：本 IP 的刷新计数归零
        await session.execute(text("DELETE FROM auth_throttle WHERE key LIKE 'user-refresh:ip:%'"))

    statuses = []
    for _ in range(4):
        resp = await api_client.post(
            "/api/v1/auth/refresh",
            headers={"Cookie": f"{REFRESH_COOKIE}=guess-what-this-is"},
        )
        statuses.append((resp.status_code, resp.json()["data"]["code"]))
    assert statuses[:3] == [(401, "auth.token_invalid")] * 3, statuses
    assert statuses[3][0] == 429, f"第 4 次应被节流挡住：{statuses}"
    assert statuses[3][1] == "auth.rate_limited", statuses

    async with session_scope() as session:  # 不留残余计数给后面的用例
        await session.execute(text("DELETE FROM auth_throttle WHERE key LIKE 'user-refresh:ip:%'"))


# ------------------------------------------------------------------ 2a 会话行缺失的守卫


@module_loop
async def test_login_missing_session_row_raises_diagnosable_error(
    api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """登录拿不到会话行时抛 `RuntimeError`，不用 `assert`（`python -O` 会整条剥掉）。

    `assert` 的两个坑：生产按 `-O` 跑时守卫消失，下一行变成
    `AttributeError: 'NoneType' object has no attribute 'refresh_token'` 的无上下文 500；
    而且失败形态是 AssertionError，日志里看不出是「路由没传 sessions」。

    摘除点：把 `user_routes.login` 里的显式分支改回 `assert session_outcome is not None`
    → 本用例红（抛的是 AssertionError，不是 RuntimeError）。
    """
    from fastapi import Response as FastAPIResponse

    from app.identity.api import user_routes
    from app.identity.application.users import LoginOutcome, LoginUser

    real = LoginUser

    class _NoSessionLoginUser:
        """照真用例走完登录，只把会话行抹掉（模拟装配漏传 `sessions`）。"""

        def __init__(self, *args, **kwargs):
            self._inner = real(*args, **kwargs)

        async def execute(self, **kwargs):
            outcome = await self._inner.execute(**kwargs)
            return LoginOutcome(
                token=outcome.token,
                expires_at=outcome.expires_at,
                user=outcome.user,
                session=None,
            )

    name = _tag()
    await _seed_user(api_client, name)
    monkeypatch.setattr(user_routes, "LoginUser", _NoSessionLoginUser)
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/auth/login",
            "headers": [(b"user-agent", b"pytest")],
            "client": ("127.0.0.1", 5555),
        }
    )
    body = user_routes.LoginBody(username=name, password=PASSWORD)
    with pytest.raises(RuntimeError, match="sessions"):
        await user_routes.login(request, FastAPIResponse(), body)


# ------------------------------------------------------------------ 2b 并发双花


@module_loop
async def test_concurrent_refresh_double_spend(
    api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一张旧 refresh 被两个请求**同时**出示 → 只能有一条链签出来，族整体撤销 + 审计。

    交错构造：把 `SqlUserSession.get_by_refresh_hash` 包一层「两次读都完成才放行」的闸门，
    两个请求因此都拿到「尚未撤销」的同一行快照——这是 Postgres READ COMMITTED 下真实存在
    的交错（双方的 SELECT 都早于对方的 UPDATE 提交）。之后两笔条件 UPDATE 在行锁上串行，
    必须有一笔改到 0 行。

    摘除点：把 `RefreshUserSession.execute` 里 `revoke_by_id(...)` 的返回值丢掉（改回
    `await self.sessions.revoke_by_id(...)` 不判）→ 两个请求都签出新票（两个 200）、
    族里留下两条活链、没有 `reuse_detected` 审计，本用例红。
    """
    name = _tag()
    user_id = await _seed_user(api_client, name)
    _, old_refresh = await _login(api_client, name)

    gate = asyncio.Barrier(2)
    original = SqlUserSession.get_by_refresh_hash
    reads = 0

    async def racing_get(self, refresh_hash: str):  # type: ignore[no-untyped-def]
        nonlocal reads
        reads += 1
        row = await original(self, refresh_hash)
        if reads <= 2:
            # 放行条件：两个请求都已读到旧行。第 3 次读是落败方重读现行撤销原因
            # （N2 分流要看它），不能再卡在栅栏上，否则谁都不放行。
            # 超时不是断言手段，只防代码改道后用例挂死。
            await asyncio.wait_for(gate.wait(), timeout=30)
        return row

    monkeypatch.setattr(SqlUserSession, "get_by_refresh_hash", racing_get)
    headers = {"Cookie": f"{REFRESH_COOKIE}={old_refresh}"}
    first, second = await asyncio.gather(
        api_client.post("/api/v1/auth/refresh", headers=headers),
        api_client.post("/api/v1/auth/refresh", headers=headers),
    )
    monkeypatch.undo()

    statuses = sorted([first.status_code, second.status_code])
    assert statuses == [200, 401], f"同一张票不能两个 200：{statuses}"
    loser = first if first.status_code == 401 else second
    assert loser.json()["data"]["code"] == "auth.token_invalid"

    # 胜者链的归宿：并发重放按盗用处理 → 整族撤销，刚签出的 access 也一并失效。
    winner = first if first.status_code == 200 else second
    winner_access = winner.json()["data"]["access_token"]
    winner_refresh = _refresh_from_headers(winner.headers)
    assert (await _me(api_client, winner_access)).status_code == 401
    assert (
        await api_client.post(
            "/api/v1/auth/refresh",
            headers={"Cookie": f"{REFRESH_COOKIE}={winner_refresh}"},
        )
    ).status_code == 401

    rows = await _session_rows(user_id)
    live = [row for row in rows if row.revoked_at is None]
    assert not live, f"双花后族内不得有活行，实际 {len(live)} 条：{live}"
    assert {row.revoke_reason for row in rows} >= {"rotated", "reuse_detected"}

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
    assert audit, "并发双花必须落重用审计（否则盗用信号静默）"
    assert audit[0].result == "rejected"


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


# ------------------------------------------------- 7a 管理端审计写失败 → 整事务回滚（N1）


def _admin_headers() -> dict[str, str]:
    from app.core.config import settings

    return {"cookie": f"{settings.admin_cookie_name}=tok", "x-admin-request": "1"}


def _install_fake_admin(monkeypatch) -> None:
    """跳过管理员登录：替换 `admin_deps` 的认证用例与仓储（同 `test_user_token_version`）。"""
    from app.identity.api import admin_deps
    from app.identity.domain.admin import (
        AdminPrincipal,
        AdminRole,
        AdminStatus,
        AdminUser,
    )

    class _FakeAdminAuth:
        def __init__(self, principal) -> None:
            self.principal = principal

        def __call__(self, repo):
            return self

        async def execute(self, token, *, policy=None, slide=None):
            return self.principal

    user = AdminUser(
        id="u-ses-revoke",
        username="session-revoke-admin",
        display_name=None,
        role="super_admin",
        status=AdminStatus.ACTIVE,
        failed_attempts=0,
        locked_until=None,
        must_change_password=False,
        last_login_at=None,
        password_hash="x",
    )
    principal = AdminPrincipal(
        user=user,
        role=AdminRole("super_admin", None, ("*",)),
        session_id="s-ses-revoke",
        permissions=("*",),
    )
    monkeypatch.setattr(admin_deps, "SqlAdminRepository", lambda session: object())
    monkeypatch.setattr(
        admin_deps, "AuthenticateAdminSession", _FakeAdminAuth(principal)
    )


async def _install_broken_audit(monkeypatch) -> None:
    from app.identity.api import admin_user_routes

    async def _boom(*args, **kwargs):
        raise RuntimeError("audit down (injected)")

    monkeypatch.setattr(admin_user_routes, "audit_record", _boom)


@module_loop
async def test_admin_reset_route_rolls_back_everything_when_audit_fails(
    api_client: AsyncClient, monkeypatch
) -> None:
    """摘除点：把 `ResetUserPassword.execute` 末尾的 `repo.commit()` 留着（本片之前的形态）
    → 本用例红：口令已改、`token_version` 已 +1、会话行已撤销，但 `audit_log` 里没有那条账。

    `docs/security.md` §一把「管理员重置的撤销写库与对应 `audit_log` 行在同一事务提交」
    写成承诺，只有让审计先炸、再回头看**三样都没动**才算证伪过。
    """
    from app.identity.domain.password import verify_password

    name = _tag()
    user_id = await _seed_user(api_client, name)
    access, _refresh = await _login(api_client, name)
    _install_fake_admin(monkeypatch)
    await _install_broken_audit(monkeypatch)

    with pytest.raises(RuntimeError, match="audit down"):
        await api_client.post(
            f"/api/v1/admin/users/{user_id}/password",
            json={"password": NEW_PASSWORD},
            headers=_admin_headers(),
        )

    async with session_scope() as session:
        row = (
            await session.execute(
                text(
                    "SELECT password_hash, token_version, credential_version"
                    " FROM user_account WHERE id = :uid"
                ),
                {"uid": str(user_id)},
            )
        ).one()
        audits = (
            await session.execute(
                text(
                    "SELECT count(*) FROM audit_log"
                    " WHERE action='admin.user.reset_password' AND subject_id = :uid"
                ),
                {"uid": str(user_id)},
            )
        ).scalar_one()
    assert verify_password(PASSWORD, row.password_hash), "口令必须回到改之前的样子"
    assert not verify_password(NEW_PASSWORD, row.password_hash)
    assert row.token_version == 0, f"水位不能被回滚不掉的一半推走：{row.token_version}"
    assert row.credential_version == 0
    assert audits == 0
    # 会话表也没被撤销：旧 access 与旧 refresh 都还有效（回滚是真回滚，不是只回滚了审计）。
    assert (await _me(api_client, access)).status_code == 200


@module_loop
async def test_admin_disable_route_rolls_back_everything_when_audit_fails(
    api_client: AsyncClient, monkeypatch
) -> None:
    """同 7a，走 `PATCH /admin/users/{id}`（`SetUserStatus`）：状态、撤销行、审计一起回滚。"""
    name = _tag()
    user_id = await _seed_user(api_client, name)
    access, _ = await _login(api_client, name)
    _install_fake_admin(monkeypatch)
    await _install_broken_audit(monkeypatch)

    with pytest.raises(RuntimeError, match="audit down"):
        await api_client.patch(
            f"/api/v1/admin/users/{user_id}",
            json={"status": "disabled"},
            headers=_admin_headers(),
        )

    async with session_scope() as session:
        status = (
            await session.execute(
                text("SELECT status FROM user_account WHERE id = :uid"),
                {"uid": str(user_id)},
            )
        ).scalar_one()
        audits = (
            await session.execute(
                text(
                    "SELECT count(*) FROM audit_log"
                    " WHERE action='admin.user.update' AND subject_id = :uid"
                ),
                {"uid": str(user_id)},
            )
        ).scalar_one()
    assert status == "active", f"停用没回滚：{status}"
    assert audits == 0
    rows = await _session_rows(user_id)
    assert rows and all(r.revoked_at is None for r in rows)
    assert (await _me(api_client, access)).status_code == 200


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


# ------------------------------------------------------------------ 5b 非法 jti 的登出


@module_loop
async def test_logout_with_malformed_jti_falls_back_to_cookie(
    api_client: AsyncClient,
) -> None:
    """access 的 `jti` 不是合法 UUID：登出只能 401 或幂等成功，绝不能 500。

    这类票只能来自「签名有效但 `jti` 写坏」（升级期自己签错形态，或签名密钥泄露后伪造）。
    路由里那句 `UUID(jti)` 抛的是 `ValueError`，而它外层的 `try` 只捕 `Unauthorized`——
    一旦执行到，登出直接 500，客户端拿不到可诊断的错误码。

    摘除点：把 `user_routes._session_id_of` 换回裸 `UUID(raw_jti)`，并注掉
    `deps._ensure_access_session_live` 里的 `UUID(jti)` 判定（当前唯一挡在这行前面的闸）
    → 第一段断言红（500）。修复后的写法不依赖「谁先报错」这个先后顺序。
    """
    from app.core.config import settings

    name = _tag()
    user_id = await _seed_user(api_client, name)
    _, refresh = await _login(api_client, name)
    async with session_scope() as session:
        user = await SqlIdentityRepository(session).get_user_by_id(user_id)
    bad_jti_token, _ = encode_token(
        subject=user.principal_id,
        claims={"uid": str(user.id), "name": user.username, "ver": user.token_version},
        secret=settings.user_jwt_secret,
        ttl_hours=1,
        jti="not-a-uuid",
        token_type="access",
    )

    # 带 Cookie：access 不可用不是错误，幂等退到 refresh Cookie 支路把族撤掉。
    with_cookie = await api_client.post(
        "/api/v1/auth/logout",
        json={},
        headers={**_bearer(bad_jti_token), "Cookie": f"{REFRESH_COOKIE}={refresh}"},
    )
    assert with_cookie.status_code == 200, with_cookie.text
    assert with_cookie.json()["data"]["revoked"] == 1
    rows = await _session_rows(user_id)
    assert rows and all(row.revoked_at is not None for row in rows)
    assert all(row.revoke_reason == "logout" for row in rows)

    # 只带坏票、没有 Cookie：没有任何可撤的对象 → 401（同样不能是 500）。
    without_cookie = await api_client.post(
        "/api/v1/auth/logout", json={}, headers=_bearer(bad_jti_token)
    )
    assert without_cookie.status_code == 401, without_cookie.text
    assert without_cookie.json()["data"]["code"] == "auth.missing_token"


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
