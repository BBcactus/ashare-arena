"""用户会话撤销真库回归（item 224，`docs/security.md` §一「会话撤销与刷新族」）。

二十八条用例（第 17 条按三种撤销原因参数化，收集到 30 个用例）逐条对应「先红后绿」判据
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
    `auth_throttle`、独立预算 `USER_REFRESH_IP_*`，不新增表）；
20. 管理员重置路由：审计写失败 → 口令、`token_version`、`credential_version`、会话撤销
    **全部回滚**（N1：提交点上移到路由，撤销与审计同事务）；
21. 管理员停用路由同口径：状态、会话撤销、审计一起回滚（N1）；
22. 同一张 `rotated` 票被三路并发重放 → 盗用审计**恰好一条**且 `detail.revoked_rows >= 1`，
    重复重放按普通 401 收，族仍整体死透（第 3 轮评审 P3-1）；
23. 节流锁定期内**有效票照常轮换 200**，锁定之后再拿坏票来仍回 429（第 3 轮评审 P3-2：
    429 预检排在票据判定之后，NAT 出口不再连坐静默续期）；
24. 重用路径上节流清扫不得提前提交：注入计数写入失败 → 撤销与审计一起回滚，refresh
    路径不触发清扫（第 3 轮评审 P3-3：`defer_cleanup=True`）；
25. 锁定期内的 **429 也带清 Cookie 头**（坏票分支与重用分支都验）：429 属性
    （`Retry-After` / `auth.rate_limited`）不变，重用的撤销与审计照常落库、族内不留
    活链（第 5 轮评审 P2-2：文档承诺在 429 出口漏了）；
26. 并发事务刚插入的活链不得被「单次撤族 0 行」判成已收口：确认轮按新快照补撤并按
    首次重用告警，顺序重复重放仍只落一条审计（第 5 轮评审 P1，交错由 pg_locks 观测定序）；
27. 重放检测分支（`user_sessions.py:235`）的判据**后半句**单独用例：可控替身造
    「撤族 0 行 + 确认轮见 1 条活链」，必须仍抛 `RefreshReuseDetected` 且 `live_rows`
    透传非 0（第 9 轮评审 G9-2，真库窄窗口走不到）；
28. 并发落败分支（`:279`）同口径的第二条：`revoke_by_id` 判负、重读 `rotated`、
    确认轮见活链 → 事件照抛（G9-2 的另一半句）。

迁移 `upgrade/downgrade` 往返与「存量不回填」按 `tests/test_migrations.py` 的既有口径
在真库手工实测（命令与结果见 PR 描述），本文件用已升好头的库跑。
"""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import replace
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from starlette.requests import Request

from app.agent.api import routes as agent_routes
from app.core.config import settings as app_settings
from app.identity.api.deps import user_identity
from app.identity.api.user_routes import REFRESH_COOKIE_PATH
from app.identity.application.admin_users import ResetUserPassword, SetUserStatus
from app.identity.application.user_sessions import (
    PurgeExpiredUserSessions,
    RefreshReuseDetected,
    RefreshUserSession,
)
from app.identity.application.users import RegisterUser
from app.identity.domain.models import UserAccount
from app.identity.domain.session import (
    SessionRevokeReason,
    UserSession,
    refresh_token_digest,
)
from app.identity.infrastructure.session_repository import SqlUserSession
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.infra.db import get_session_factory, session_scope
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


def _cookie_attrs(headers, name: str = REFRESH_COOKIE) -> dict[str, str]:
    """把响应里那条 `Set-Cookie: name=…` 拆成属性表（键小写、值去引号）。

    浏览器删 Cookie 按「名字 + Domain + Path」**完全相等**匹配——清 Cookie 的属性断言
    必须解析后比相等：`assert "Path=/api/v1/auth" in head` 这种子串匹配，对
    `Path=/api/v1/auth/refresh` 也放行，签发与清除一旦分叉浏览器就删不掉废票
    （第 6 轮评审 C6-2）。
    """
    for raw in headers.get_list("set-cookie"):
        if raw.split("=", 1)[0].strip('"') == name:
            attrs: dict[str, str] = {}
            for piece in raw.split(";")[1:]:
                p = piece.strip().replace('"', "")
                if "=" in p:
                    k, _, v = p.partition("=")
                    attrs[k.strip().lower()] = v.strip()
                elif p:
                    attrs[p.lower()] = ""
            return attrs
    raise AssertionError(f"响应没有 {name} 的 Set-Cookie")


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


async def _live_session_count(user_id: uuid.UUID) -> int:
    """该用户名下「还能换新票」的行数：未撤销且 refresh 未过期（族没死透的证据）。"""
    async with session_scope() as session:
        return int(
            (
                await session.execute(
                    text(
                        "SELECT count(*) FROM user_session"
                        " WHERE user_id = :uid AND revoked_at IS NULL"
                        "   AND expires_at > now()"
                    ),
                    {"uid": str(user_id)},
                )
            ).scalar_one()
        )


async def _clear_refresh_throttle_rows() -> None:
    """清掉本 IP 的刷新失败计数：既给用例干净起点，也不把残余计数留给后面的用例。"""
    async with session_scope() as session:
        await session.execute(
            text("DELETE FROM auth_throttle WHERE key LIKE 'user-refresh:ip:%'")
        )


async def _wait_blocked_behind(blocker_pid: int, *, budget_seconds: float = 30.0) -> bool:
    """等到「有别的 backend 正阻塞在 `blocker_pid` 的事务锁上」，返回是否等到。

    并发用例的时序**不靠 sleep 撞运气**：只有服务端确实出现这条等待记录，被阻塞那条
    UPDATE 的**语句快照**才算定格——此后阻塞方提交的任何新行都不在它的快照里。所以在
    这里返回 True 之后再放行持有者，交错就是被观测出来的，不是猜出来的。
    """
    probe = text(
        "SELECT count(*)"
        "  FROM pg_stat_activity w"
        "  JOIN pg_locks wl"
        "    ON wl.pid = w.pid AND wl.locktype = 'transactionid' AND NOT wl.granted"
        "  JOIN pg_locks hl"
        "    ON hl.locktype = 'transactionid' AND hl.transactionid = wl.transactionid"
        "   AND hl.pid = :blocker AND hl.granted"
        " WHERE w.datname = current_database() AND w.query ILIKE '%user_session%'"
    )
    deadline = time.monotonic() + budget_seconds
    while time.monotonic() < deadline:
        async with session_scope() as session:
            waiting = int((await session.execute(probe, {"blocker": blocker_pid})).scalar_one())
        if waiting:
            return True
        await asyncio.sleep(0.02)
    return False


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

    # Cookie 属性（G9-1，第 9 轮评审；G11-4，第 11 轮归因订正）：解析后对**全等**
    # 判，不用子串匹配。子串断言的漏洞与第 6 轮 C6-2 同源——
    # `"Path=/api/v1/auth" in cookie` 对 `Path=/api/v1/auth/refresh` 这类**分叉值**
    # 放行，这才是收紧针对的形态；`SameSite=laxx` 之类畸形值在常规运行形态下先被 Starlette
    # `set_cookie` 自身的断言拦下（starlette 1.10.0 实测抛 `AssertionError:
    # samesite must be either 'strict', 'lax' or 'none'`），到不了断言这一步——但
    # 那道校验是裸 `assert`，`python -O` 下会被剥掉、畸形值原样进头（同探针实测
    # `SameSite=laxx`），全等判仍是必要的兜底。Path 锚定 `REFRESH_COOKIE_PATH`
    # 常量（签发侧的权威口径，不在测试里重打字面量）；httponly 是布尔属性，
    # `_cookie_attrs` 对裸属性存空串（见其实现）。Secure 由 dev 推导为 False。
    issued_attrs = _cookie_attrs(resp.headers)
    assert "httponly" in issued_attrs and issued_attrs["httponly"] == "", (
        f"签发头必须显式带布尔属性 HttpOnly：{resp.headers.get_list('set-cookie')}"
    )
    assert issued_attrs.get("samesite") == "lax", issued_attrs
    assert issued_attrs.get("path") == REFRESH_COOKIE_PATH, issued_attrs
    # G11-3（第 11 轮评审）：常量本身再钉一次字面量。上一条只锁「下发值 == 常量」，
    # 常量被改时签发与断言一起漂、测试仍全绿，与 `docs/security.md` §一 和
    # `docs/deployment.md` §五 写死的 `Path=/api/v1/auth` 脱钩；这条守的是
    # 「下发值 == 文档口径」（同 `test_admin_cookie_path.py` 钉
    # `COOKIE_PATH == "/api/v1"` 的写法）。
    assert REFRESH_COOKIE_PATH == "/api/v1/auth"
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
    """摘除点①：把失败路径改回「先 `response.delete_cookie()` 再 raise」→ 本用例红：
    401 响应里没有那条清除头（FastAPI 只在**正常返回**时合并注入 `Response` 的头）。
    摘除点②（P3-4）：给缺 Cookie 的分支换成别的错误码 → 本用例红：错误码不再是
    `auth.token_invalid`。这条断言同时钉住 `docs/security.md` §一 的现行口径——
    refresh 缺 / 无效 / 过期 Cookie 一律 401 `auth.token_invalid`；`auth.missing_token`
    只出现在 `/auth/logout`（两条凭证都缺）。

    留着废票的后果与 N2 连着：客户端下一轮原样重放同一张已撤票，把一次正常撤销放大成
    反复失败（若分流也做错，就是反复伪盗用告警）。
    """
    name = _tag()
    await _seed_user(api_client, name)
    _access, refresh = await _login(api_client, name)
    rotated = await api_client.post("/api/v1/auth/refresh")
    assert rotated.status_code == 200, rotated.text
    # C6-2：清除头的 Path 必须与**签发时实际下发**的 Path 全等（从线上头取，不抄常量）。
    issued_path = _cookie_attrs(rotated.headers)["path"]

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
        assert resp.json()["data"]["code"] == "auth.token_invalid", (
            f"{label}：refresh 失败一律回 auth.token_invalid（P3-4 文档口径的落点）"
        )
        cleared = [
            v
            for v in resp.headers.get_list("set-cookie")
            if v.split("=", 1)[0].strip('"') == REFRESH_COOKIE
        ]
        assert cleared, f"{label}：401 必须带清 Cookie 头"
        head = cleared[0]
        assert head.split(";", 1)[0].replace('"', "") == f"{REFRESH_COOKIE}=", head
        cleared_attrs = _cookie_attrs(resp.headers)
        assert cleared_attrs.get("path") == issued_path, (
            f"{label}：清除头 Path 必须与签发完全相等——浏览器按名字+Domain+Path 全等"
            f"匹配删 Cookie，子串匹配会放行 `Path={issued_path}/refresh` 这类分叉：{head}"
        )
        # G9-1：清除头的其余属性同样解析后全等判（HttpOnly 布尔属性存空串、Max-Age 是 "0"）。
        assert "httponly" in cleared_attrs and cleared_attrs["httponly"] == "", head
        assert cleared_attrs.get("samesite") == "lax", head
        assert cleared_attrs.get("max-age") == "0", head


# ------------------------------------------------- 5c refresh 失败按 IP 节流（P3-4/N2）


@module_loop
async def test_refresh_failures_are_throttled_per_ip(
    api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """摘除点：去掉 `record_failure` / 锁定检查 → 本用例红（无限次 401，永不 429）。

    节流复用既有 `auth_throttle` 设施，独立单 IP 预算（`_user_refresh_policy()` 读
    `USER_REFRESH_IP_*`，P3-2 起不再蹭登录数值）；只换 key 命名空间，不新增表。
    锁定预检在票据判定之后：第 3 次失败把 `locked_until` 落上，第 4 次坏票回 429。
    """
    from app.core.config import settings as app_settings

    name = _tag()
    await _seed_user(api_client, name)
    # `_user_refresh_policy()` 每次请求现读，所以这里只改这 1 项、不改代码默认值。
    monkeypatch.setattr(app_settings, "user_refresh_ip_max_attempts", 3, raising=False)
    await _clear_refresh_throttle_rows()  # 干净起点：本 IP 的刷新计数归零

    try:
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
    finally:  # P3-2：回收挂 finally——断言失败也要执行，不把残余计数漏给后面的用例
        await _clear_refresh_throttle_rows()


# ------------------------- 5c2 锁定期的 429 同样必须清 refresh Cookie（P2-2，第 5 轮）


@module_loop
async def test_locked_429_responses_also_clear_refresh_cookie(
    api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """文档承诺「每个失败响应都清 Cookie」，第 3 轮起 429 分支恰好漏了（评审 P2-2）。

    两个锁定分支（坏票 + 已锁定；重用 + 已锁定）此前返回裸 `RateLimited`，其
    `response_headers()` 只有 `Retry-After`：废票留在浏览器 jar 里，锁定期一过
    自动刷新继续重放同一张废票——正是重用检测误报的放大器。修复后 429 由
    `RefreshRateLimited` 带清除头，429 状态码、`auth.rate_limited`、`Retry-After`
    与前端契约（429 不触发登出跳转）都不变。

    摘除点：把两个锁定分支换回 `rate_limited_error`（或删
    `RefreshRateLimited.response_headers` 里的 `Set-Cookie`）→ 本用例红：429 无清除头。
    """
    name = _tag()
    user_id = await _seed_user(api_client, name)
    _access, r1 = await _login(api_client, name)
    rotated = await api_client.post(
        "/api/v1/auth/refresh", headers={"Cookie": f"{REFRESH_COOKIE}={r1}"}
    )
    assert rotated.status_code == 200, rotated.text
    r2 = _refresh_from_headers(rotated.headers)  # r1 置 rotated，r2 是活链
    issued_path = _cookie_attrs(rotated.headers)["path"]  # C6-2：清除头 Path 与签发全等的基准
    monkeypatch.setattr(app_settings, "user_refresh_ip_max_attempts", 2, raising=False)
    await _clear_refresh_throttle_rows()

    def _cleared_header(resp) -> str:
        cleared = [
            v
            for v in resp.headers.get_list("set-cookie")
            if v.split("=", 1)[0].strip('"') == REFRESH_COOKIE
        ]
        assert cleared, f"{resp.status_code} 响应必须带清 Cookie 头：{resp.headers}"
        head = cleared[0]
        assert head.split(";", 1)[0].replace('"', "") == f"{REFRESH_COOKIE}=", head
        cleared_attrs = _cookie_attrs(resp.headers)
        assert cleared_attrs.get("path") == issued_path, (
            f"清除头 Path 必须与签发**完全相等**（浏览器按全等匹配删 Cookie；"
            f"旧子串断言对 `Path={issued_path}/refresh` 也放行，第 6 轮评审 C6-2）：{head}"
        )
        # G9-1：HttpOnly/SameSite/Max-Age 一并改成解析后全等，与 5b 同一口径。
        assert "httponly" in cleared_attrs and cleared_attrs["httponly"] == "", head
        assert cleared_attrs.get("samesite") == "lax", head
        assert cleared_attrs.get("max-age") == "0", head
        return head

    try:
        for _ in range(2):  # 两张坏票打满预算 → 进入锁定
            bad = await api_client.post(
                "/api/v1/auth/refresh",
                headers={"Cookie": f"{REFRESH_COOKIE}=not-a-real-token"},
            )
            assert bad.status_code == 401, bad.text

        # 分支 1：坏票 + 已锁定 → 429（`RefreshRejected`/`RateLimited` 之外的第三个出口）。
        locked_bad = await api_client.post(
            "/api/v1/auth/refresh",
            headers={"Cookie": f"{REFRESH_COOKIE}=not-a-real-token"},
        )
        assert locked_bad.status_code == 429, locked_bad.text
        assert locked_bad.json()["data"]["code"] == "auth.rate_limited"
        assert locked_bad.headers.get("retry-after"), "429 必须仍带 Retry-After"
        _cleared_header(locked_bad)

        # 分支 2：重用 + 已锁定 → 撤销与审计照常落库（锁不住风控），响应仍是带清除头的 429。
        before = await _reuse_audit_count(user_id)
        replay = await api_client.post(
            "/api/v1/auth/refresh", headers={"Cookie": f"{REFRESH_COOKIE}={r1}"}
        )
        assert replay.status_code == 429, replay.text
        assert replay.json()["data"]["code"] == "auth.rate_limited"
        _cleared_header(replay)
        assert await _reuse_audit_count(user_id) == before + 1, (
            "锁定期不改变「首次重用必告警」：撤族与审计照常落库"
        )
        assert await _live_session_count(user_id) == 0, (
            "锁定期内 attacker 的族照撤：不能因回 429 就留下活链"
        )
        later = await api_client.post(
            "/api/v1/auth/refresh", headers={"Cookie": f"{REFRESH_COOKIE}={r2}"}
        )
        assert later.status_code in (401, 429), later.text
        assert later.status_code != 200, "整族撤销后活链 r2 绝不能还能换新票"
    finally:
        await _clear_refresh_throttle_rows()


# --------------------------------------------- 5d 重放告警只落一条（P3-1，第 3 轮复评）


@module_loop
async def test_repeated_replay_of_rotated_ticket_alerts_only_once(
    api_client: AsyncClient,
) -> None:
    """同一张已换发（`rotated`）的票被重复出示，只该落**一条**盗用审计（P3-1）。

    场景：正常轮换（R1→R2，R1 行 `revoke_reason=rotated`、R2 是活链）之后，同一张 R1
    被三路并发重放。先撤到族的那一笔负责告警（`detail.revoked_rows >= 1`）；族已被撤干净
    之后的重放（并发落败方、以及纯粹的顺序重试）要同时满足「`revoke_family`（含确认轮）
    撤到 0 行」**且**「新快照下重扫族内确无活跃后代」——即 `user_sessions.py:235` 与
    `:279` 的 `outcome.revoked == 0 and outcome.live_rows == 0`——才按普通 401 收，不再各记
    一条 `auth.session.reuse_detected`。判据为什么带后半句：单次撤到 0 行不足以判「族死透」，
    UPDATE 语句快照看不见并发事务其后插入提交的活后代（第 5 轮 P1），确认轮按新快照补撤并
    按首次重用告警；本场景族是真被撤干净的，确认轮恒见 0 条活链，「一次盗用只告警一条」
    不变。否则一次盗用在按条数的告警阈值里被计成 N 条（其中 N-1 条什么都没撤），
    `docs/deployment.md` §五「应接近 0、突增是盗用信号」的取证口径就被自己的重复告警污染。

    「重复」不只发生在并发下：撤完族之后旧行仍是 `rotated`，顺序重试同样每次都会命中
    重用分支——所以本用例断言的是「恰好一条」，三路 gather 只是把两种形态都覆盖到。

    摘除点：`RefreshUserSession.execute` 的两个重用分支去掉
    `revoked == 0 and live_rows == 0` 判（改回无条件抛事件、每次重放都写审计）→
    本用例红：审计 3 条、其中两条 `revoked_rows=0`。
    """
    name = _tag()
    user_id = await _seed_user(api_client, name)
    _access, old_refresh = await _login(api_client, name)
    rotated = await api_client.post("/api/v1/auth/refresh")
    assert rotated.status_code == 200, rotated.text
    new_refresh = _refresh_from_headers(rotated.headers)

    before = await _reuse_audit_count(user_id)
    headers = {"Cookie": f"{REFRESH_COOKIE}={old_refresh}"}
    responses = await asyncio.gather(
        *(api_client.post("/api/v1/auth/refresh", headers=headers) for _ in range(3))
    )
    assert [r.status_code for r in responses] == [401, 401, 401], [
        r.status_code for r in responses
    ]
    assert await _reuse_audit_count(user_id) == before + 1, (
        "同一张 rotated 票被重复重放，只该落一条盗用审计（N-1 条不撤行的不算）"
    )
    async with session_scope() as session:
        detail = (
            await session.execute(
                text(
                    "SELECT detail->>'revoked_rows' FROM audit_log"
                    " WHERE action='auth.session.reuse_detected'"
                    " AND subject_id IN (SELECT DISTINCT family_id::text FROM user_session"
                    " WHERE user_id = :uid)"
                    " ORDER BY id DESC LIMIT 1"
                ),
                {"uid": str(user_id)},
            )
        ).scalar_one()
    assert int(detail) >= 1, f"留下的那条告警必须是真撤到族的那笔：revoked_rows={detail}"
    # 族仍整体死透（告警属于先撤那笔，不因为后两笔改走普通 401 而漏撤）。
    dead = await api_client.post(
        "/api/v1/auth/refresh", headers={"Cookie": f"{REFRESH_COOKIE}={new_refresh}"}
    )
    assert dead.status_code == 401, dead.text
    rows = await _session_rows(user_id)
    assert rows and all(row.revoked_at is not None for row in rows)


# -------------------- 5d2 确认轮触顶带活链仍须告警：判据后半句的用例（G9-2，第 9 轮评审）


class _StubSessions:
    """`UserSessionPort` 的可控替身（G9-2）：只造用例要的那组返回值，其余成员按契约补齐。

    为什么要替身而不是真库：要覆盖的判据分支是 `outcome.revoked == 0 and
    outcome.live_rows == 0` 的**后半句**——「撤族 0 行但确认轮按新快照看见族里仍有活链」。
    真库造这个状态要并发事务在确认轮的每个快照间隙里精确插入并提交新行，是
    `test_reuse_revoke_must_not_miss_concurrently_inserted_row` 用 `pg_locks` 观测定序
    才勉强复现一次的窄窗口，且那局里 `revoke_family` 第 2 轮就能撤到行（`revoked != 0`），
    走的仍是前半句就为假的路径；5d 场景则确认轮恒见 0。所以这里直接钉住端口的两个
    返回值，把分支单独照出来（与 5d docstring 的判据口径一致，缺的就是这条）。
    """

    def __init__(
        self,
        rows: dict[str, UserSession],
        *,
        revoked_per_call: int = 0,
        live_per_call: int = 1,
    ) -> None:
        self._rows = rows
        self._revoked_per_call = revoked_per_call
        self._live_per_call = live_per_call
        self.revoke_family_calls = 0
        self.mark_used_calls: list[uuid.UUID] = []

    async def create(
        self,
        *,
        session_id: uuid.UUID,
        user_id: uuid.UUID,
        family_id: uuid.UUID,
        refresh_hash: str,
        expires_at,
        device_label: str,
        ip_token: str | None,
        now,
    ) -> None:
        raise AssertionError("重用分支不应签发新会话")

    async def get_by_jti(self, session_id):  # pragma: no cover - 本用例不读 jti
        return self._rows.get(str(session_id))

    async def get_by_refresh_hash(self, refresh_hash: str):
        return self._rows.get(refresh_hash)

    async def mark_used(self, session_id, *, now) -> None:
        self.mark_used_calls.append(session_id)

    async def revoke_by_id(self, session_id, *, reason, now) -> bool:
        raise AssertionError("重用检测分支的入口在 revoke_by_id 之前，不应走到")

    async def revoke_family(self, family_id, *, reason, now) -> int:
        self.revoke_family_calls += 1
        return self._revoked_per_call

    async def count_active_in_family(self, family_id, *, now) -> int:
        return self._live_per_call

    async def revoke_all_for_user(self, user_id, *, reason, now):  # pragma: no cover
        raise AssertionError("本用例不涉及全端登出")

    async def purge_expired(self, *, cutoff, batch_size):  # pragma: no cover
        raise AssertionError("本用例不涉及回收")

    async def commit(self) -> None:  # pragma: no cover - 用例只 flush，提交由调用方决定
        return None


class _StubRepo:
    """`IdentityRepositoryPort` 的最小替身：只答 `get_user_by_id`（:279 分支要过用户闸）。"""

    def __init__(self, user: UserAccount) -> None:
        self._user = user

    async def get_user_by_id(self, user_account_id):
        return self._user if user_account_id == self._user.id else None


def _stub_user_session(
    *, user_id: uuid.UUID, family_id: uuid.UUID, now, revoked: bool
) -> UserSession:
    row = UserSession(
        id=uuid.uuid4(),
        user_id=user_id,
        family_id=family_id,
        created_at=now,
        expires_at=now + timedelta(days=30),
        device_label="stub",
    )
    if revoked:
        return replace(
            row,
            revoked_at=now,
            revoke_reason=SessionRevokeReason.ROTATED.value,
        )
    return row


def _stub_usecase(sessions: _StubSessions, repo: _StubRepo) -> RefreshUserSession:
    return RefreshUserSession(
        sessions=sessions,
        repo=repo,
        jwt_secret="stub-secret",
        access_ttl_minutes=15.0,
        refresh_ttl_days=30.0,
    )


@module_loop
async def test_revoked_replay_with_live_survivor_still_raises_reuse() -> None:
    """守 `user_sessions.py:235` 判据的**后半句**（G9-2，第 9 轮评审）。

    入口：旧票已 `rotated`、再次出示（重放检测分支）。确认轮看见族里**仍有 1 条活链**
    （替身把「撤到 0 行 + 数到 1 条活」钉死，即第 5 轮 P1 的触顶形态）——这时绝不能按
    「盗用已记过账」收普通 401：族里真留着能用换新票的活行，本笔撤族虽为 0 行，事件仍要
    抛出去让路由写审计，并把 `live_rows` 透传进异常供值守判读。
    摘除点：把 `:235` 的判据写成 `if outcome.revoked == 0:`（删掉 `and
    outcome.live_rows == 0`）→ 本用例红（拿到 `TokenError` 而不是
    `RefreshReuseDetected`）；现有真库用例（5d 与并发用例）摘掉后半句全绿——正是零覆盖。
    """
    now = now_utc()
    user_id, family_id = uuid.uuid4(), uuid.uuid4()
    token = "replayed-old-ticket"
    digest = refresh_token_digest(token, secret="stub-secret")
    row = _stub_user_session(
        user_id=user_id, family_id=family_id, now=now, revoked=True
    )
    sessions = _StubSessions({digest: row}, revoked_per_call=0, live_per_call=1)
    usecase = _stub_usecase(sessions, _StubRepo(_stub_account(user_id)))

    with pytest.raises(RefreshReuseDetected) as caught:
        await usecase.execute(refresh_token=token, now=now)

    assert caught.value.live_rows == 1, (
        "确认轮按新快照看见活链时必须透传非 0 残量，让值守知道族没死透"
    )
    assert caught.value.family_id == family_id
    assert sessions.mark_used_calls == [row.id]


def _stub_account(user_id: uuid.UUID) -> UserAccount:
    return UserAccount(
        id=user_id,
        principal_id=uuid.uuid4(),
        username="stub-user",
        display_name="stub-user",
    )


@module_loop
async def test_concurrent_loser_with_live_survivor_still_raises_reuse() -> None:
    """守 `user_sessions.py:279` 判据的**后半句**（G9-2，第 9 轮评审）。

    入口：本次读到**未撤销**的活票 → `revoke_by_id()` 返回 False（被并发胜者抢先把票
    作废）→ 重读仍是 `rotated`，落进并发落败分支。确认轮同样看见族里留着 1 条活链：
    与 `:235` 同口径，判据的后半句不成立就不能收普通 401，要抛
    `RefreshReuseDetected` 并带上 `live_rows`。真库同样走不到这个状态，原因见
    `_StubSessions` 的 docstring（P1 用例的窗口里本笔能撤到行、5d 的确认轮恒见 0）。
    摘除点：把 `:279` 的判据写成 `if outcome.revoked == 0:` → 本用例红；`:235` 那条
    不受影响仍绿（两条各自守一处，注入要分两次做）。
    """
    now = now_utc()
    user_id, family_id = uuid.uuid4(), uuid.uuid4()
    token = "double-spend-loser-ticket"
    # 首读未撤销（过得了 `row.revoked` 与过期/停用三道闸），`revoke_by_id` 判负；
    # 重读拿到胜者写下的 `rotated` 现行态（同一行、同一 id，只是撤销态更新）——
    # 替身按「读次数」给两次不同快照。
    first_read = _stub_user_session(
        user_id=user_id, family_id=family_id, now=now, revoked=False
    )
    second_read = replace(
        first_read,
        revoked_at=now,
        revoke_reason=SessionRevokeReason.ROTATED.value,
    )

    class _RacySessions(_StubSessions):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self._refresh_reads = 0

        async def get_by_refresh_hash(self, refresh_hash: str):
            self._refresh_reads += 1
            return first_read if self._refresh_reads == 1 else second_read

        async def revoke_by_id(self, session_id, *, reason, now) -> bool:
            return False  # 并发胜者已把同一张票作废

    sessions = _RacySessions({}, revoked_per_call=0, live_per_call=1)
    usecase = _stub_usecase(sessions, _StubRepo(_stub_account(user_id)))

    with pytest.raises(RefreshReuseDetected) as caught:
        await usecase.execute(refresh_token=token, now=now)

    assert caught.value.live_rows == 1, (
        "落败分支同样要按新快照的活链判：透传非 0 残量，不静默当已撤干净"
    )
    assert caught.value.family_id == family_id
    assert sessions.mark_used_calls == [second_read.id]


# --------------------------------------------- 5e 锁定只拦失败尝试，不连坐有效票（P3-2）


@module_loop
async def test_valid_refresh_rotates_while_ip_locked(
    api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """节流锁定期只拦**无效 / 重放**尝试，手里的有效票照常轮换（P3-2）。

    同一出口 IP（办公网 NAT / CGNAT）上别人乱试把计数攒满后，锁定期内持有合法 refresh
    的用户原来也一律 429（`locked_until` 预检排在票据判定之前）。前端 `refreshOnce()`
    把非 2xx 当失败（`if (!resp.ok) return null`），原请求那条 401 随即走
    `clearLocal()`——于是这个 IP 上**所有**用户 15 分钟内掉登录态。
    现在 429 只在「这次尝试本身就失败」时给：先判票，票有效就正常轮换与签发。

    摘除点：把 `locked_until` 预检挪回 `uc.execute()` 之前 → 本用例红：有效票拿 429。
    """
    from app.core.config import settings as app_settings

    name = _tag()
    await _seed_user(api_client, name)
    _access, refresh = await _login(api_client, name)
    # 两个预算名都压到 2：P3-2 之前 `_user_refresh_policy()` 读的是 user_login_ip_*，
    # 之后读独立的 user_refresh_ip_*——这样无论跑在修复前还是修复后，锁定都造得出来。
    monkeypatch.setattr(app_settings, "user_refresh_ip_max_attempts", 2, raising=False)
    monkeypatch.setattr(app_settings, "user_login_ip_max_attempts", 2, raising=False)
    await _clear_refresh_throttle_rows()  # 干净起点

    try:
        for _ in range(2):  # 两张坏票把该 IP 的刷新计数打满 → 进入锁定
            bad = await api_client.post(
                "/api/v1/auth/refresh",
                headers={"Cookie": f"{REFRESH_COOKIE}=not-a-real-token"},
            )
            assert bad.status_code == 401, bad.text

        ok = await api_client.post(
            "/api/v1/auth/refresh", headers={"Cookie": f"{REFRESH_COOKIE}={refresh}"}
        )
        assert ok.status_code == 200, (
            f"锁定期内有效票必须照常轮换，实得 {ok.status_code}：{ok.text}"
        )
        new_refresh = _refresh_from_headers(ok.headers)
        assert new_refresh and new_refresh != refresh, (
            "200 轮换必须签发新 refresh（旧票同轮作废），不能只回个空壳"
        )

        # 锁定仍在：锁定之后再拿坏票来 → 429（不是 401）。
        still_bad = await api_client.post(
            "/api/v1/auth/refresh",
            headers={"Cookie": f"{REFRESH_COOKIE}=not-a-real-token"},
        )
        assert still_bad.status_code == 429, still_bad.text
        assert still_bad.json()["data"]["code"] == "auth.rate_limited"
    finally:  # P3-2：回收挂 finally，断言失败也不把锁定计数漏给后面的用例
        await _clear_refresh_throttle_rows()


# ------------------------------- 5f 节流清扫不得撕裂重用事务（P3-3，第 3 轮复评）


@module_loop
async def test_reuse_transaction_not_split_by_throttle_cleanup(
    api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`record_failure` 不得在业务写入之后触发清扫提交（P3-3）。

    构造：重用路径上（`revoke_family` → `audit_record` 之后）计数时，正好赶上节流清扫
    到期（`auth_throttle_cleanup_interval_seconds=0`，且预置一条过期行让清扫真的有行可删
    ——有行才会走到 `commit()`）。若 `record_failure` 此时触发清扫，会把「撤销 + 审计」
    这半截业务事务一起提交掉、计数落进另一笔：计数写入一旦失败（本用例注入），就留下
    「告警在、计数丢、预算被重置」的分裂态——`docs/security.md` §一「撤销与审计同一事务」
    被一处隐式调用顺序破坏，后人对调两行还会再造出 P1-1 那个形态。

    现在 refresh 失败路径用 `SqlAuthThrottle(..., defer_cleanup=True)`：机会式清扫让给
    login / register 那些「尚未有业务写入」的调用点，本路径整笔只在 `session_scope()`
    退出时提交一次——计数写入失败则撤销与审计**一起回滚**（一笔都不落）。

    摘除点：去掉 `defer_cleanup`（让 record_failure 照旧清扫）→ 本用例红：撤销与审计
    已被清扫的 `commit()` 提前落库，注入的计数失败之后它们仍在。
    """
    from app.core.config import settings as app_settings
    from app.identity.infrastructure import throttle as throttle_infra

    name = _tag()
    user_id = await _seed_user(api_client, name)
    _access, refresh = await _login(api_client, name)
    rotated = await api_client.post("/api/v1/auth/refresh")
    assert rotated.status_code == 200, rotated.text

    monkeypatch.setattr(
        app_settings, "auth_throttle_cleanup_interval_seconds", 0.0, raising=False
    )
    async with session_scope() as session:
        await session.execute(
            text("DELETE FROM auth_throttle WHERE key LIKE 'user-refresh:ip:%'")
        )
        await session.execute(
            text(
                "INSERT INTO auth_throttle"
                " (key, failures, window_started_at, locked_until, updated_at)"
                " VALUES ('user-refresh:ip:expired-for-p33', 1,"
                " now() - interval '3 days', NULL, now() - interval '3 days')"
            )
        )

    async def _boom(self, key: str, *, now):
        raise RuntimeError("throttle failure write failed (injected)")

    monkeypatch.setattr(throttle_infra.SqlAuthThrottle, "_locked_row", _boom)
    before = await _reuse_audit_count(user_id)
    # 注入的 RuntimeError 可能被应用的兜底 500 处理器吞成响应，也可能被
    # ASGITransport(raise_app_exceptions=True) 原样抛回——两种形态都按「路由 500」认定，
    # 但只接这一种异常，换成别的抛出说明用例前提变了，必须让它继续冒出来。
    try:
        try:
            resp = await api_client.post(
                "/api/v1/auth/refresh",
                headers={"Cookie": f"{REFRESH_COOKIE}={refresh}"},
            )
            status = resp.status_code
        except RuntimeError:
            status = 500
        assert status == 500, f"注入的计数写入失败应冒成 500，实得 {status}"

        assert await _reuse_audit_count(user_id) == before, (
            "计数写入失败必须把撤销与审计一起回滚——不能留「有账没数 / 撤了没账」的半截"
        )
        rows = await _session_rows(user_id)
        assert all(r.revoke_reason != "reuse_detected" for r in rows), (
            "撤销必须随审计一起回滚："
            f"{[(r.revoke_reason, str(r.revoked_at)) for r in rows]}"
        )
        async with session_scope() as session:
            left = (
                await session.execute(
                    text(
                        "SELECT key FROM auth_throttle"
                        " WHERE key = 'user-refresh:ip:expired-for-p33'"
                    )
                )
            ).fetchall()
        assert left, "defer_cleanup=True 时 refresh 路径不该触发清扫（登录/注册路径仍会清）"
    finally:  # P3-2：预置行与回收挂在 finally，中途断言失败也不把 `user-refresh:ip:*` 漏给后续用例
        monkeypatch.undo()
        await _clear_refresh_throttle_rows()


# ----------------------- 5g 并发插入的活链不得被「撤到 0 行」判成已收口（P1，第 5 轮）


@module_loop
async def test_reuse_revoke_must_not_miss_concurrently_inserted_row(
    api_client: AsyncClient,
) -> None:
    """A 事务刚插入的活链（未提交），B 的整族撤销看不见——不能据此判「族已死透」。

    构造（用服务端可观测状态定序，不靠 sleep 撞运气）：
    1. 登录 → R1；再刷一次 → R2（R1 落 `rotated`，R1/R2 均已提交）；
    2. 事务 A：另开一个真会话跑 `RefreshUserSession.execute(R2)`——`revoke_by_id(R2)` 持住
       R2 的行锁、`issue_session` 插入 R3，**只 flush 不提交**（用例契约：写只 flush）；
    3. 任务 B：走真实 `POST /auth/refresh` 重放 R1 → 重用分支的 `revoke_family` UPDATE 撞上
       A 的 R2 行锁而阻塞。轮询 `pg_locks` 确认「有 backend 正阻塞在 A 的事务锁上」——
       这一刻 B 的 UPDATE 语句快照已定格：R2 随后被 A 改掉、R3 根本不在快照里；
    4. 确认阻塞后才 `commit` A：R2 变 `rotated`、R3 成为已提交活行。

    旧代码在这里把 `revoke_family` 返回 0 行直接推断成「族已被撤干净、盗用信号已记过」，
    回普通 401：**首次重用审计漏掉**，R3 这条活链留在族里（它签出的 access 仍能过鉴权、
    它的 refresh 还能再换新票）。修后 0 行会按新快照确认族内确实没有活行，仍有就补撤并
    按首次重用抛事件。

    摘除点：去掉 `RefreshUserSession._revoke_family_confirmed` 的确认轮（改回单次
    `revoke_family` 判 0 行）→ 本用例红：审计 0 条、族内仍有 1 条活行、R3 的 access 200。
    """
    name = _tag()
    user_id = await _seed_user(api_client, name)
    _access, r1 = await _login(api_client, name)
    rotated = await api_client.post(
        "/api/v1/auth/refresh", headers={"Cookie": f"{REFRESH_COOKIE}={r1}"}
    )
    assert rotated.status_code == 200, rotated.text
    r2 = _refresh_from_headers(rotated.headers)

    before = await _reuse_audit_count(user_id)
    try:
        async with get_session_factory()() as sess_a:
            a_pid = int(
                (await sess_a.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            )
            uc_a = RefreshUserSession(
                SqlUserSession(sess_a),
                SqlIdentityRepository(sess_a),
                jwt_secret=app_settings.user_jwt_secret,
                access_ttl_minutes=app_settings.user_access_ttl_minutes,
                refresh_ttl_days=app_settings.user_refresh_ttl_days,
            )
            issued_a = await uc_a.execute(refresh_token=r2)  # 只 flush，A 仍未提交
            b_task = asyncio.create_task(
                api_client.post(
                    "/api/v1/auth/refresh",
                    headers={"Cookie": f"{REFRESH_COOKIE}={r1}"},
                )
            )
            blocked = await _wait_blocked_behind(a_pid)
            await sess_a.commit()
            resp_b = await b_task

        assert blocked, (
            "没能在服务端观测到「B 阻塞在 A 的行锁上」——交错前提不成立，用例不能据此判绿"
        )
        assert resp_b.status_code == 401, resp_b.text
        assert await _reuse_audit_count(user_id) == before + 1, (
            "并发插入的活链被撤掉了，这就是首次重用——必须落一条盗用审计（不能判成重复重放）"
        )
        assert await _live_session_count(user_id) == 0, (
            "整族撤销必须连并发插入的那条活链一起撤掉，不能把它留在族里"
        )
        assert (await _me(api_client, issued_a.access_token)).status_code == 401, (
            "R3 的 access 必须随整族撤销一起失效"
        )
        # 补撤之后这条族再被重放：原因是 reuse_detected（不是 rotated）→ 普通 401，
        # 不重复告警（一次盗用仍只一条审计）。
        again = await api_client.post(
            "/api/v1/auth/refresh",
            headers={"Cookie": f"{REFRESH_COOKIE}={issued_a.refresh_token}"},
        )
        assert again.status_code == 401, again.text
        assert await _reuse_audit_count(user_id) == before + 1, (
            "同一次盗用不能因为补撤多记一条审计"
        )
    finally:
        await _clear_refresh_throttle_rows()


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
