"""认证防爆破 / 枚举收敛的 HTTP 集成用例（安全扫描 VULN-05 / P-D）。

真库 + 真 app（`api_client` 夹具）：只有走完「路由 → 用例 → DB 行锁 → JSONResponse」
才能验证 429 头、Retry-After、统一文案与并发不超发。每个用例用唯一的用户名/IP，
互不依赖；临时库跑完即 drop。
"""
from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import timedelta

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import text

from app.core.config import settings
from app.identity.application.admin_auth import AdminAuthPolicy, CreateAdmin
from app.identity.application.users import RegisterUser
from app.identity.domain.throttle import (
    AttemptPolicy,
    admin_login_username_key,
    opaque_ip,
    user_login_username_key,
)
from app.identity.infrastructure.admin_repository import SqlAdminRepository
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.identity.infrastructure.throttle import SqlAuthThrottle
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_utc

LOOP_SCOPE = "session"
module_loop = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

USER_PASSWORD = "correct-pass-1"
ADMIN_PASSWORD = "admin-pass-1234"


@pytest.fixture(autouse=True)
def _clear_api_client_cookies(request: pytest.FixtureRequest) -> Iterator[None]:
    """共享 `api_client` 的 CookieJar 不跨用例：管理员登录会留下 `admin_session`。

    item 618 把 Cookie Path 放宽到 `/api/v1` 后，残留的管理员 Cookie 会被带到
    `/api/v1/strategy/*` 等请求上，污染后续「匿名必须 401」的用例。
    """
    yield
    client = getattr(request.node, "funcargs", {}).get("api_client")
    if isinstance(client, AsyncClient):
        client.cookies.clear()


def _tag() -> str:
    return "r131" + uuid.uuid4().hex[:10]


def _ip() -> str:
    raw = uuid.uuid4().int
    return f"10.{(raw >> 16) & 255}.{(raw >> 8) & 255}.{raw & 255}"


async def _seed_user(username: str, password: str = USER_PASSWORD) -> None:
    async with session_scope() as session:
        await RegisterUser(SqlIdentityRepository(session)).execute(
            username=username, password=password
        )


async def _seed_admin(username: str, password: str = ADMIN_PASSWORD) -> None:
    async with session_scope() as session:
        await CreateAdmin(SqlAdminRepository(session)).execute(
            username=username,
            password=password,
            role="super_admin",
            policy=AdminAuthPolicy(min_password_length=12),
        )


async def _login(
    client: AsyncClient, username: str, password: str, ip: str
):
    return await client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
        headers={"X-Forwarded-For": ip},
    )


async def _register(
    client: AsyncClient, body: dict, ip: str, headers: dict[str, str] | None = None
):
    return await client.post(
        "/api/v1/auth/register",
        json=body,
        headers={"X-Forwarded-For": ip, **(headers or {})},
    )


async def _admin_login(client: AsyncClient, username: str, password: str, ip: str):
    return await client.post(
        "/api/v1/admin/auth/login",
        json={"username": username, "password": password},
        headers={"X-Admin-Request": "1", "X-Forwarded-For": ip},
    )


def _retry_after(response) -> int:
    raw = response.headers.get("retry-after")
    assert raw is not None and raw.isdigit() and int(raw) > 0
    return int(raw)


@pytest_asyncio.fixture(autouse=True)
async def _trust_forwarded_for(monkeypatch) -> None:
    # 每个用例用 X-Forwarded-For 独立 IP；必须显式打开可信代理头
    monkeypatch.setattr(settings, "trust_proxy_headers", True)


# --------------------------------------------------------------- 用户登录


@module_loop
async def test_user_login_locks_and_correct_password_is_rejected(
    api_client: AsyncClient, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "user_login_max_attempts", 2)
    monkeypatch.setattr(settings, "user_login_ip_max_attempts", 100)
    monkeypatch.setattr(settings, "user_login_lock_minutes", 15)
    username = _tag()
    await _seed_user(username)
    ip = _ip()

    for _ in range(2):
        resp = await _login(api_client, username, "wrong-password", ip)
        assert resp.status_code == 403
        assert resp.json()["data"]["code"] == "auth.bad_credentials"

    # 锁定期内即便口令正确也拒；429 + Retry-After（与 detail 同值）
    resp = await _login(api_client, username, USER_PASSWORD, ip)
    assert resp.status_code == 429
    retry_after = _retry_after(resp)
    data = resp.json()["data"]
    assert data["code"] == "auth.rate_limited"
    assert data["detail"]["retry_after_seconds"] == retry_after

    # 到期自动恢复：把锁定时刻拨到过去（不 sleep）
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE auth_throttle SET locked_until = now() - interval '1 minute' "
                "WHERE key = :k"
            ),
            {"k": f"user-login:username:{username}"},
        )
    resp = await _login(api_client, username, USER_PASSWORD, ip)
    assert resp.status_code == 200
    assert resp.json()["data"]["access_token"]


@module_loop
async def test_user_login_success_clears_account_counter(
    api_client: AsyncClient, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "user_login_max_attempts", 2)
    monkeypatch.setattr(settings, "user_login_ip_max_attempts", 100)
    username = _tag()
    await _seed_user(username)
    ip = _ip()

    assert (await _login(api_client, username, "wrong-password", ip)).status_code == 403
    assert (await _login(api_client, username, USER_PASSWORD, ip)).status_code == 200
    # 成功登录清零：再错一次仍是普通 403，再错一次才触发锁
    assert (await _login(api_client, username, "wrong-password", ip)).status_code == 403
    assert (await _login(api_client, username, "wrong-password", ip)).status_code == 403
    resp = await _login(api_client, username, USER_PASSWORD, ip)
    assert resp.status_code == 429


@module_loop
async def test_auth_throttle_keys_do_not_store_raw_ip(
    api_client: AsyncClient, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "user_register_ip_max_requests", 10)
    ip = _ip()
    assert (
        await _register(api_client, {"username": _tag(), "password": USER_PASSWORD}, ip)
    ).status_code == 200
    expected = f"register:ip:{opaque_ip(ip, secret=settings.auth_throttle_ip_secret)}"
    async with session_scope() as session:
        keys = (
            await session.execute(
                text("SELECT key FROM auth_throttle WHERE key LIKE 'register:ip:%'")
            )
        ).scalars().all()
    assert expected in keys
    assert all(ip not in key for key in keys)


@module_loop
async def test_auth_throttle_cleanup_is_bounded_and_never_deletes_active_keys() -> None:
    """保留期清扫：旧行删除，锁定期内的活跃行（即使 updated_at 很旧）必须保留。"""
    now = now_utc()
    stale_key = f"test:stale:{_tag()}"
    active_key = user_login_username_key(_tag())
    insert = text(
        "INSERT INTO auth_throttle "
        "(key, failures, window_started_at, locked_until, updated_at) "
        "VALUES (:k, 0, :now, :locked, :updated)"
    )
    async with session_scope() as session:
        await session.execute(
            insert,
            {
                "k": stale_key,
                "now": now - timedelta(hours=2),
                "locked": None,
                "updated": now - timedelta(hours=2),
            },
        )
        await session.execute(
            insert,
            {
                "k": active_key,
                "now": now - timedelta(hours=2),
                "locked": now + timedelta(minutes=15),
                "updated": now - timedelta(hours=2),
            },
        )

    async def _cleanup_once() -> None:
        async with session_scope() as session:
            await SqlAuthThrottle(
                session, retention_hours=1, cleanup_interval_seconds=0
            ).cleanup_expired(now=now)

    await asyncio.gather(_cleanup_once(), _cleanup_once())

    async with session_scope() as session:
        stale = (
            await session.execute(
                text("SELECT count(*) FROM auth_throttle WHERE key = :k"),
                {"k": stale_key},
            )
        ).scalar_one()
        active = (
            await session.execute(
                text("SELECT count(*) FROM auth_throttle WHERE key = :k"),
                {"k": active_key},
            )
        ).scalar_one()
        assert (stale, active) == (0, 1)

        # 清扫后计数仍正常推进（同一张表、同一套行锁）
        outcome = await SqlAuthThrottle(
            session, retention_hours=1, cleanup_interval_seconds=0
        ).record_failure(
            f"test:new:{_tag()}",
            policy=AttemptPolicy(max_attempts=2, window_minutes=15, lock_minutes=15),
            now=now,
        )
    assert outcome.failures == 1
    assert outcome.counted is True


@module_loop
async def test_login_ip_lock_is_checked_before_running_constant_cost_hash(
    api_client: AsyncClient, monkeypatch
) -> None:
    """IP 维度锁定后，后续请求不再消耗 PBKDF2（每 IP 每窗口 CPU 有上限）。"""
    from app.identity.application import users as users_module

    calls: list[str | None] = []
    real = users_module.verify_password_constant_work

    def spy(password: str, stored: str | None) -> bool:
        calls.append(stored)
        return real(password, stored)

    monkeypatch.setattr(users_module, "verify_password_constant_work", spy)
    monkeypatch.setattr(settings, "user_login_max_attempts", 100)
    monkeypatch.setattr(settings, "user_login_ip_max_attempts", 1)
    ip = _ip()

    assert (await _login(api_client, _tag(), "wrong-password", ip)).status_code == 403
    assert len(calls) == 1
    # 同 IP 第二个请求在 hash 之前就 429，不再把 CPU 花在随机用户名上
    assert (await _login(api_client, _tag(), "wrong-password", ip)).status_code == 429
    assert len(calls) == 1


@module_loop
async def test_trust_proxy_rotating_xff_left_value_cannot_bypass_ip_limit(
    api_client: AsyncClient, monkeypatch
) -> None:
    """TRUST_PROXY_HEADERS=true 时限流取 XFF 最右值：旋转左侧伪造值不能绕过。"""
    monkeypatch.setattr(settings, "user_login_max_attempts", 100)
    monkeypatch.setattr(settings, "user_login_ip_max_attempts", 2)
    proxied_client = _ip()

    for _ in range(2):
        resp = await api_client.post(
            "/api/v1/auth/login",
            json={"username": _tag(), "password": "wrong-password"},
            headers={
                "X-Forwarded-For": f"{_ip()}, {proxied_client}",
            },
        )
        assert resp.status_code == 403
    # 最右值（代理追加的真实对端）相同，第三次必须命中同一 IP 限额
    resp = await api_client.post(
        "/api/v1/auth/login",
        json={"username": _tag(), "password": "wrong-password"},
        headers={"X-Forwarded-For": f"{_ip()}, {proxied_client}"},
    )
    assert resp.status_code == 429
    assert resp.json()["data"]["code"] == "auth.rate_limited"


@module_loop
async def test_duplicate_xff_header_rows_rotating_first_row_cannot_bypass_ip_limit(
    api_client: AsyncClient, monkeypatch
) -> None:
    """重复同名 XFF 头也要合并取最右：伪造第一行、代理追加第二行时仍按真实对端计数。

    旧实现 `headers.get` 只读第一条，攻击者每次换第一行就换了一个「来源 IP」。
    """
    monkeypatch.setattr(settings, "user_login_max_attempts", 100)
    monkeypatch.setattr(settings, "user_login_ip_max_attempts", 2)
    proxied_client = _ip()

    for _ in range(2):
        resp = await api_client.post(
            "/api/v1/auth/login",
            json={"username": _tag(), "password": "wrong-password"},
            headers=[
                ("X-Forwarded-For", _ip()),
                ("X-Forwarded-For", proxied_client),
            ],
        )
        assert resp.status_code == 403, resp.text
    resp = await api_client.post(
        "/api/v1/auth/login",
        json={"username": _tag(), "password": "wrong-password"},
        headers=[("X-Forwarded-For", _ip()), ("X-Forwarded-For", proxied_client)],
    )
    assert resp.status_code == 429
    assert resp.json()["data"]["code"] == "auth.rate_limited"


@module_loop
async def test_register_window_expiry_and_retry_after_are_consistent(
    api_client: AsyncClient, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "user_register_ip_max_requests", 1)
    monkeypatch.setattr(settings, "user_register_window_minutes", 15)
    ip = _ip()
    assert (
        await _register(api_client, {"username": _tag(), "password": USER_PASSWORD}, ip)
    ).status_code == 200
    blocked = await _register(
        api_client, {"username": _tag(), "password": USER_PASSWORD}, ip
    )
    assert blocked.status_code == 429
    retry_after = _retry_after(blocked)
    assert blocked.json()["data"]["detail"]["retry_after_seconds"] == retry_after

    # 窗口过期（直接改时间戳，不 sleep）后重新放行
    token = opaque_ip(ip, secret=settings.auth_throttle_ip_secret)
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE auth_throttle SET window_started_at = "
                "now() - interval '16 minutes' WHERE key = :k"
            ),
            {"k": f"register:ip:{token}"},
        )
    assert (
        await _register(api_client, {"username": _tag(), "password": USER_PASSWORD}, ip)
    ).status_code == 200


@module_loop
async def test_unknown_username_is_rate_limited_by_ip(
    api_client: AsyncClient, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "user_login_max_attempts", 100)
    monkeypatch.setattr(settings, "user_login_ip_max_attempts", 2)
    ip = _ip()

    for index in range(2):
        resp = await _login(api_client, f"{_tag()}-{index}", "wrong-password", ip)
        assert resp.status_code == 403

    resp = await _login(api_client, _tag(), "wrong-password", ip)
    assert resp.status_code == 429
    assert resp.json()["data"]["code"] == "auth.rate_limited"
    _retry_after(resp)


@module_loop
async def test_concurrent_failures_do_not_exceed_attempt_limit(
    api_client: AsyncClient, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "user_login_max_attempts", 3)
    monkeypatch.setattr(settings, "user_login_ip_max_attempts", 100)
    username = _tag()
    await _seed_user(username)
    ip = _ip()

    responses = await asyncio.gather(
        *[
            _login(api_client, username, "wrong-password", ip)
            for _ in range(6)
        ]
    )
    statuses = sorted(resp.status_code for resp in responses)
    assert statuses == [403, 403, 403, 429, 429, 429]

    async with session_scope() as session:
        failures = (
            await session.execute(
                text("SELECT failures FROM auth_throttle WHERE key = :k"),
                {"k": f"user-login:username:{username}"},
            )
        ).scalar_one()
    assert failures == 3  # 计数被行锁封顶，不会被并发写超


# --------------------------------------------------------------- 注册


@module_loop
async def test_register_is_rate_limited_by_ip(
    api_client: AsyncClient, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "user_register_ip_max_requests", 2)
    ip = _ip()

    for _ in range(2):
        username = _tag()
        resp = await _register(
            api_client,
            {"username": username, "password": USER_PASSWORD},
            ip,
        )
        assert resp.status_code == 200

    resp = await _register(
        api_client, {"username": _tag(), "password": USER_PASSWORD}, ip
    )
    assert resp.status_code == 429
    assert resp.json()["data"]["code"] == "auth.rate_limited"
    _retry_after(resp)


@module_loop
async def test_duplicate_and_bad_invite_are_the_same_generic_response(
    api_client: AsyncClient, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "user_register_ip_max_requests", 100)
    monkeypatch.setattr(settings, "user_registration_invite_code", "invite-secret-123")
    existing = _tag()
    await _seed_user(existing)

    duplicate = await _register(
        api_client,
        {
            "username": existing,
            "password": USER_PASSWORD,
            "invite_code": "invite-secret-123",
        },
        _ip(),
    )
    bad_invite = await _register(
        api_client,
        {"username": _tag(), "password": USER_PASSWORD, "invite_code": "wrong-code"},
        _ip(),
    )
    assert duplicate.status_code == bad_invite.status_code == 409
    assert duplicate.json()["data"] == bad_invite.json()["data"]
    assert duplicate.json()["data"]["code"] == "user.registration_failed"
    assert duplicate.json()["data"]["message"] == "注册失败，请检查填写信息"
    # 不回显用户名（枚举通道关闭）
    assert existing not in duplicate.text
    assert "已被占用" not in duplicate.text

    ok = await _register(
        api_client,
        {
            "username": _tag(),
            "password": USER_PASSWORD,
            "invite_code": "invite-secret-123",
        },
        _ip(),
    )
    assert ok.status_code == 200


@module_loop
async def test_owner_registration_channel_bypasses_anonymous_ip_quota(
    api_client: AsyncClient, monkeypatch
) -> None:
    """owner 开户是运营通道，不该被匿名注册 IP 配额卡住；匿名开放注册仍受限。"""
    monkeypatch.setattr(settings, "user_register_ip_max_requests", 2)
    monkeypatch.setattr(settings, "user_registration_open", False)
    monkeypatch.setattr(settings, "zt_owner_key", "owner-key-1234567890")
    ip = _ip()
    for _ in range(6):
        resp = await _register(
            api_client,
            {"username": _tag(), "password": USER_PASSWORD},
            ip,
            headers={"X-ZT-Key": "owner-key-1234567890"},
        )
        assert resp.status_code == 200

    # 切回匿名开放注册：同一 IP 仍然只允许 2 次
    monkeypatch.setattr(settings, "user_registration_open", True)
    for _ in range(2):
        resp = await _register(
            api_client, {"username": _tag(), "password": USER_PASSWORD}, ip
        )
        assert resp.status_code == 200
    resp = await _register(
        api_client, {"username": _tag(), "password": USER_PASSWORD}, ip
    )
    assert resp.status_code == 429
    assert resp.json()["data"]["code"] == "auth.rate_limited"
    _retry_after(resp)


@module_loop
async def test_concurrent_duplicate_registration_is_one_success_rest_generic_409(
    api_client: AsyncClient, monkeypatch
) -> None:
    """并发同名注册：唯一约束竞争不能 500 / 泄漏 IntegrityError / 留孤儿 principal。"""
    monkeypatch.setattr(settings, "user_register_ip_max_requests", 100)
    for _ in range(3):
        username = _tag()
        responses = await asyncio.gather(
            *[
                _register(
                    api_client,
                    {"username": username, "password": USER_PASSWORD},
                    _ip(),
                )
                for _ in range(4)
            ]
        )
        statuses = sorted(resp.status_code for resp in responses)
        assert statuses == [200, 409, 409, 409]
        for resp in responses:
            if resp.status_code != 409:
                continue
            assert resp.json()["data"] == {
                "code": "user.registration_failed",
                "message": "注册失败，请检查填写信息",
            }
            assert username not in resp.text
            assert "IntegrityError" not in resp.text

        async with session_scope() as session:
            accounts = (
                await session.execute(
                    text("SELECT count(*) FROM user_account WHERE username = :u"),
                    {"u": username},
                )
            ).scalar_one()
            principals = (
                await session.execute(
                    text("SELECT count(*) FROM principal WHERE display_name = :u"),
                    {"u": username},
                )
            ).scalar_one()
        assert accounts == 1
        assert principals == 1  # 竞争失败方的 principal 已随事务回滚，不留孤儿


@module_loop
async def test_register_ignores_privilege_fields(api_client: AsyncClient, monkeypatch) -> None:
    monkeypatch.setattr(settings, "user_register_ip_max_requests", 100)
    username = _tag()
    resp = await _register(
        api_client,
        {
            "username": username,
            "password": USER_PASSWORD,
            "is_admin": True,
            "role": "super_admin",
            "status": "active",
            "permissions": ["*"],
        },
        _ip(),
    )
    assert resp.status_code == 200
    user = resp.json()["data"]
    assert user["username"] == username
    assert "is_admin" not in user and "role" not in user and "permissions" not in user

    async with session_scope() as session:
        admins = (
            await session.execute(
                text("SELECT count(*) FROM admin_user WHERE username = :u"),
                {"u": username},
            )
        ).scalar_one()
        kind = (
            await session.execute(
                text(
                    "SELECT p.kind FROM principal p "
                    "JOIN user_account u ON u.principal_id = p.id WHERE u.username = :u"
                ),
                {"u": username},
            )
        ).scalar_one()
    assert admins == 0
    assert kind == "user"


# --------------------------------------------------------------- 配对码兑换


@module_loop
async def test_pairing_exchange_is_rate_limited_by_ip(
    api_client: AsyncClient, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "pairing_exchange_ip_max_requests", 2)
    ip = _ip()
    for _ in range(2):
        resp = await api_client.post(
            "/api/v1/pairing/exchange",
            json={"code": "pair_not_a_real_code"},
            headers={"X-Forwarded-For": ip},
        )
        assert resp.status_code == 404
    resp = await api_client.post(
        "/api/v1/pairing/exchange",
        json={"code": "pair_not_a_real_code"},
        headers={"X-Forwarded-For": ip},
    )
    assert resp.status_code == 429
    assert resp.json()["data"]["code"] == "auth.rate_limited"
    _retry_after(resp)


# --------------------------------------------------------------- 管理员登录


@module_loop
async def test_admin_login_locks_and_correct_password_is_rejected(
    api_client: AsyncClient, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "admin_login_max_attempts", 2)
    monkeypatch.setattr(settings, "admin_login_ip_max_attempts", 100)
    monkeypatch.setattr(settings, "admin_login_lock_minutes", 15)
    monkeypatch.setattr(settings, "admin_login_window_minutes", 15)
    username = _tag()
    await _seed_admin(username)
    ip = _ip()

    for _ in range(2):
        resp = await _admin_login(api_client, username, "wrong-password", ip)
        assert resp.status_code == 401
        # 不再回显 admin_user_id / remaining_attempts（存在性通道）
        assert "detail" not in resp.json()["data"]

    resp = await _admin_login(api_client, username, ADMIN_PASSWORD, ip)
    assert resp.status_code == 429
    assert resp.json()["data"]["code"] == "auth.rate_limited"
    _retry_after(resp)

    async with session_scope() as session:
        locked_until = (
            await session.execute(
                text("SELECT locked_until FROM admin_user WHERE username = :u"),
                {"u": username},
            )
        ).scalar_one()
    assert locked_until is not None

    # 拨回锁定时刻（两张表一起），确认恢复
    async with session_scope() as session:
        await session.execute(
            text(
                "UPDATE auth_throttle SET locked_until = now() - interval '1 minute' "
                "WHERE key = :k"
            ),
            {"k": f"admin-login:username:{username}"},
        )
        await session.execute(
            text(
                "UPDATE admin_user SET locked_until = now() - interval '1 minute', "
                "failed_attempts = 0 WHERE username = :u"
            ),
            {"u": username},
        )
    resp = await _admin_login(api_client, username, ADMIN_PASSWORD, ip)
    assert resp.status_code == 200


# ------------- 节流清扫的 commit 不得夹走登录侧业务写（第 5 轮评审 P3-3 加裁）


@module_loop
async def test_admin_throttle_cleanup_commit_untorn_from_mirror_write(
    api_client: AsyncClient, monkeypatch
) -> None:
    """`record_failure` 的机会式清扫会 `commit()`：`admin_user` 镜像写不许被它提前卷走。

    形状与 refresh 侧 P3-3 同源：`AdminAuth._record_failure` 里 `mark_login_failure`
    （`admin_user` 业务写）夹在**两次** `record_failure` 之间——第二次计数开头的清扫
    一到点就 `commit()`，把半截业务写一起提交；随后写入再失败（本用例注入）时镜像已
    落库，而 ip 计数与审计全丢，留下「镜像改了、权威计数丢、请求 500」的分裂态。
    修法是镜像写挪到两次 `record_failure` 之后、显式 `commit()` 之前——清扫的提交点
    只会带走节流行本身（计数落库本就是设计），不再决定业务写的命运。

    摘除点：把 `mark_login_failure` 挪回两次 `record_failure` 之间（修复前的形状）→
    本用例红：500 之后 `admin_user.failed_attempts` 已 +1，而注入失败意味着整笔该回滚。
    对照：用户侧 `users._record_failure` 没有夹在中间的业务写，是干净形态，不动。
    """
    from app.identity.infrastructure import throttle as throttle_infra

    monkeypatch.setattr(settings, "admin_login_max_attempts", 10)
    monkeypatch.setattr(settings, "admin_login_ip_max_attempts", 10)
    # 清扫每调用必触发（interval<=0 短路进程级闸门），且一批只删一行——预置两条过期行，
    # 让第 1 次 `record_failure` 的清扫删走一条并提交、第 2 次的清扫删另一条再提交。
    monkeypatch.setattr(settings, "auth_throttle_cleanup_interval_seconds", 0.0)
    monkeypatch.setattr(settings, "auth_throttle_cleanup_batch_size", 1)
    monkeypatch.setattr(settings, "auth_throttle_cleanup_max_batches", 1)

    username = _tag()
    await _seed_admin(username)
    ip = _ip()
    suffix = uuid.uuid4().hex[:8]
    stale_keys = (f"admin-login:ip:split-{suffix}-1", f"register:ip:split-{suffix}-2")
    async with session_scope() as session:
        # 清掉库里残留的其它过期行：`max_batches=1` 下每次清扫只删一行，别的过期行会
        # 把两轮清扫名额占掉，用例就证明不了「第 2 次清扫在业务写后 commit」。
        await session.execute(
            text("DELETE FROM auth_throttle WHERE updated_at < now() - interval '1 hour'")
        )
        await session.execute(
            text(
                "INSERT INTO auth_throttle"
                " (key, failures, window_started_at, locked_until, updated_at)"
                " VALUES (:k, 9, now() - interval '3 days', NULL,"
                " now() - interval '3 days')"
            ),
            {"k": stale_keys[0]},
        )
        await session.execute(
            text(
                "INSERT INTO auth_throttle"
                " (key, failures, window_started_at, locked_until, updated_at)"
                " VALUES (:k, 9, now() - interval '3 days', NULL,"
                " now() - interval '3 days')"
            ),
            {"k": stale_keys[1]},
        )
        mirror_before = (
            await session.execute(
                text("SELECT failed_attempts FROM admin_user WHERE username = :u"),
                {"u": username},
            )
        ).scalar_one()

    orig_locked_row = throttle_infra.SqlAuthThrottle._locked_row
    locked_calls: list[str] = []

    async def _flaky_locked_row(self, key, *, now):
        locked_calls.append(key)
        if len(locked_calls) == 2:  # 第 2 次 = ip 侧：清扫已提交，写入炸掉
            raise RuntimeError("ip counter write failed (injected)")
        return await orig_locked_row(self, key, now=now)

    monkeypatch.setattr(
        throttle_infra.SqlAuthThrottle, "_locked_row", _flaky_locked_row
    )
    try:
        try:
            resp = await _admin_login(api_client, username, "wrong-password", ip)
            status = resp.status_code
        except RuntimeError:
            status = 500
        assert status == 500, f"注入的 ip 计数失败应冒成 500，实得 {status}"
        assert len(locked_calls) == 2, f"应恰好走到「账户计数成功、ip 计数炸掉」：{locked_calls}"

        async with session_scope() as session:
            left = (
                await session.execute(
                    text("SELECT key FROM auth_throttle WHERE key = ANY(:ks)"),
                    {"ks": list(stale_keys)},
                )
            ).fetchall()
            account_failures = (
                await session.execute(
                    text("SELECT failures FROM auth_throttle WHERE key = :k"),
                    {"k": admin_login_username_key(username)},
                )
            ).scalar_one_or_none()
            mirror_after = (
                await session.execute(
                    text("SELECT failed_attempts FROM admin_user WHERE username = :u"),
                    {"u": username},
                )
            ).scalar_one()

        assert left == [], (
            "两次清扫各自删到过期行并已提交（用例前提：清扫确实跑过并 commit 了两次）；"
            f"未删：{left}"
        )
        assert account_failures == 1, (
            f"账户侧计数按设计落库（清扫提交带走节流行本身没问题）：{account_failures}"
        )
        assert mirror_after == mirror_before, (
            "整笔 500 之后 `admin_user` 镜像必须原样——它若被清扫的 commit 提前卷走，"
            f"就是「镜像改了、ip 计数丢了」的分裂态（before={mirror_before}, "
            f"after={mirror_after}）"
        )
    finally:
        monkeypatch.undo()
        async with session_scope() as session:
            # ip 行没建过（注入发生在插入之前）；清掉预置过期行与账户计数即可。
            await session.execute(
                text("DELETE FROM auth_throttle WHERE key LIKE :p OR key = :u"),
                {"p": f"%split-{suffix}%", "u": admin_login_username_key(username)},
            )


@module_loop
async def test_admin_unknown_username_has_same_error_and_locks(
    api_client: AsyncClient, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "admin_login_max_attempts", 2)
    monkeypatch.setattr(settings, "admin_login_ip_max_attempts", 100)
    known = _tag()
    await _seed_admin(known)

    known_resp = await _admin_login(api_client, known, "wrong-password", _ip())
    unknown_resp = await _admin_login(api_client, _tag(), "wrong-password", _ip())
    assert known_resp.status_code == unknown_resp.status_code == 401
    assert known_resp.json() == unknown_resp.json()

    # 未知用户名失败满额后同样进入锁定，与存在账号同口径（不泄露存在性）
    probe = _tag()
    for _ in range(2):
        resp = await _admin_login(api_client, probe, "wrong-password", _ip())
        assert resp.status_code == 401
    resp = await _admin_login(api_client, probe, ADMIN_PASSWORD, _ip())
    assert resp.status_code == 429
    _retry_after(resp)


@module_loop
async def test_admin_ip_limit_covers_rotating_usernames(
    api_client: AsyncClient, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "admin_login_max_attempts", 100)
    monkeypatch.setattr(settings, "admin_login_ip_max_attempts", 2)
    ip = _ip()
    for _ in range(2):
        resp = await _admin_login(api_client, _tag(), "wrong-password", ip)
        assert resp.status_code == 401
    resp = await _admin_login(api_client, _tag(), "wrong-password", ip)
    assert resp.status_code == 429
    _retry_after(resp)


@module_loop
async def test_admin_disabled_response_does_not_leak_admin_user_id(
    api_client: AsyncClient,
) -> None:
    username = _tag()
    await _seed_admin(username)
    async with session_scope() as session:
        admin_id = (
            await session.execute(
                text("SELECT id FROM admin_user WHERE username = :u"), {"u": username}
            )
        ).scalar_one()
        await session.execute(
            text("UPDATE admin_user SET status = 'disabled' WHERE username = :u"),
            {"u": username},
        )

    resp = await _admin_login(api_client, username, ADMIN_PASSWORD, _ip())
    # 反枚举口径（BF2，与用户登录侧同口径）：已停用账号口令正确也按「用户名或密码错误」
    # 返回 401 + data.code="unauthorized"，对外与错口令/不存在账号不可区分——同 401
    # 同文案，防管理员账号枚举（见 app/identity/application/admin_auth.py:262-268 的
    # 停用分支：`if not user.active:` raise Unauthorized(ADMIN_BAD_CREDENTIALS_MESSAGE)）；
    # 停用原因只以 audit_reason 落 admin.login.failed 审计 detail，不进 HTTP body。
    assert resp.status_code == 401
    assert resp.json()["data"]["code"] == "unauthorized"
    assert resp.json()["data"]["message"] == "用户名或密码错误"
    assert "admin_user_id" not in resp.text
    assert "detail" not in resp.json()["data"]

    # 关联 ID 只进审计，不进 HTTP body
    async with session_scope() as session:
        actor_id = (
            await session.execute(
                text(
                    "SELECT actor_id FROM audit_log "
                    "WHERE action = 'admin.login.failed' "
                    "AND detail->>'username' = :u "
                    "ORDER BY created_at DESC LIMIT 1"
                ),
                {"u": username},
            )
        ).scalar_one()
    assert actor_id == str(admin_id)


@module_loop
async def test_admin_can_unlock_user_after_malicious_lockout(
    api_client: AsyncClient, monkeypatch
) -> None:
    """P2-5：攻击者连续错口令锁住他人账号时，管理员解锁让合法用户立即恢复。"""
    monkeypatch.setattr(settings, "user_login_max_attempts", 1)
    monkeypatch.setattr(settings, "user_login_ip_max_attempts", 100)
    username = _tag()
    await _seed_user(username)
    ip = _ip()
    assert (await _login(api_client, username, "wrong-password", ip)).status_code == 403
    assert (await _login(api_client, username, USER_PASSWORD, ip)).status_code == 429

    admin_name = _tag()
    await _seed_admin(admin_name)
    assert (
        await _admin_login(api_client, admin_name, ADMIN_PASSWORD, _ip())
    ).status_code == 200
    async with session_scope() as session:
        user_id = (
            await session.execute(
                text("SELECT id FROM user_account WHERE username = :u"),
                {"u": username},
            )
        ).scalar_one()

    resp = await api_client.post(
        f"/api/v1/admin/users/{user_id}/unlock",
        headers={"X-Admin-Request": "1"},
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["username"] == username
    assert (await _login(api_client, username, USER_PASSWORD, ip)).status_code == 200


@module_loop
async def test_admin_login_requires_csrf_header(api_client: AsyncClient) -> None:
    resp = await api_client.post(
        "/api/v1/admin/auth/login",
        json={"username": _tag(), "password": "whatever-pass"},
    )
    assert resp.status_code == 403
    assert resp.json()["data"]["code"] == "forbidden"


@module_loop
async def test_auth_throttle_cleanup_deletes_hundred_thousand_rows_in_batches() -> None:
    """10 万行分批删完：批次数 = ceil(N/batch)，每批单独提交，不在一条事务里删光。

    这是「无界 DELETE」的回归用例：旧实现一条 `DELETE` 删 10 万行，行锁持到事务
    提交、undo 体积不可回收。新实现每批最多 `cleanup_batch_size` 行并 commit。
    """
    now = now_utc()
    total = 100_000
    batch_size = 4_000
    # 保留期 5h：其它用例造的「2h 前」过期行不在 cutoff 之外，只有本用例的 10h 行会被删，
    # 计数才稳定（清扫是全局的，不能只看 key 前缀）。
    retention_hours = 5
    row_age = timedelta(hours=10)
    tag = _tag()
    # 用 generate_series 一次灌 10 万行（比逐行 INSERT 快两个数量级）。
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO auth_throttle "
                "(key, failures, window_started_at, locked_until, updated_at) "
                "SELECT :prefix || g, 0, :now, NULL, :updated "
                "FROM generate_series(1, :total) AS g"
            ),
            {
                "prefix": mix_key_prefix(tag),
                "now": now - row_age,
                "updated": now - row_age,
                "total": total,
            },
        )

    async with session_scope() as session:
        result = await SqlAuthThrottle(
            session,
            retention_hours=retention_hours,
            cleanup_interval_seconds=0,
            cleanup_batch_size=batch_size,
        ).cleanup_expired(now=now)

    assert result.deleted == total
    # 恰好 100000/4000 = 25 批：每批满额删完后，第 26 次探测到 0 行即停（空批不计入）。
    assert result.batches == total // batch_size

    async with session_scope() as session:
        left = (
            await session.execute(
                text("SELECT count(*) FROM auth_throttle WHERE key LIKE :p"),
                {"p": mix_key_prefix(tag) + "%"},
            )
        ).scalar_one()
    assert left == 0


@module_loop
async def test_auth_throttle_cleanup_stops_at_max_batches() -> None:
    """单次清扫批数封顶：7 行 / 每批 3 / 最多 2 批 → 删 6 行 2 批，剩 1 行留给下一轮。

    清扫在登录/注册请求路径上执行；没有批数上限时，大表会把某一个请求拖成几十秒。
    这里断言「删得少但停得早」，多出来的过期行下一轮再删（幂等）。
    """
    now = now_utc()
    tag = _tag()
    prefix = mix_key_prefix(tag)
    total = 7
    retention_hours = 5
    row_age = timedelta(hours=10)
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO auth_throttle "
                "(key, failures, window_started_at, locked_until, updated_at) "
                "SELECT :prefix || g, 0, :now, NULL, :updated "
                "FROM generate_series(1, :total) AS g"
            ),
            {
                "prefix": prefix,
                "now": now - row_age,
                "updated": now - row_age,
                "total": total,
            },
        )

    async with session_scope() as session:
        result = await SqlAuthThrottle(
            session,
            retention_hours=retention_hours,
            cleanup_interval_seconds=0,
            cleanup_batch_size=3,
            cleanup_max_batches=2,
        ).cleanup_expired(now=now)

    assert (result.deleted, result.batches) == (6, 2)

    async with session_scope() as session:
        left = (
            await session.execute(
                text("SELECT count(*) FROM auth_throttle WHERE key LIKE :p"),
                {"p": prefix + "%"},
            )
        ).scalar_one()
    assert left == 1, "封顶后剩余过期行应留到下一轮，而不是被删光"

    # 下一轮触发要把剩下的 1 行删掉（退出条件是「删到 0 行」，不是「本批没满」——
    # 并发写入可能让某批不足 size，按「没满」收尾会大量漏删）。
    async with session_scope() as session:
        second = await SqlAuthThrottle(
            session,
            retention_hours=retention_hours,
            cleanup_interval_seconds=0,
            cleanup_batch_size=3,
            cleanup_max_batches=2,
        ).cleanup_expired(now=now)
    assert (second.deleted, second.batches) == (1, 1)

    async with session_scope() as session:
        left = (
            await session.execute(
                text("SELECT count(*) FROM auth_throttle WHERE key LIKE :p"),
                {"p": prefix + "%"},
            )
        ).scalar_one()
    assert left == 0

    # 不留残行：本用例故意剩下 10h 前的过期行，别的用例（retention=5h）会把它算进
    # 自己的 deleted 计数，造成与执行顺序相关的假红。
    async with session_scope() as session:
        await session.execute(
            text("DELETE FROM auth_throttle WHERE key LIKE :p"), {"p": prefix + "%"}
        )


def mix_key_prefix(tag: str) -> str:
    """测试用 key 前缀；带唯一 tag，避免与其它用例/并发清扫互相踩。"""
    return f"test:bulk:{tag}:"


@module_loop
async def test_auth_throttle_cleanup_commits_once_per_batch() -> None:
    """每批单独提交：提交次数 == 批次数（无界 DELETE 只有 1 次提交 → 红）。

    这条比「看行锁」更稳：行锁是否短暂依赖时序，提交次数是确定性的。
    每批一次 `commit()` 就是「行锁只持到该批结束」的直接证据（PG 的行锁随事务提交释放）。
    """
    now = now_utc()
    tag = _tag()
    prefix = mix_key_prefix(tag)
    total = 3_000
    batch_size = 1_000
    retention_hours = 5
    row_age = timedelta(hours=10)
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO auth_throttle "
                "(key, failures, window_started_at, locked_until, updated_at) "
                "SELECT :prefix || g, 0, :now, NULL, :updated "
                "FROM generate_series(1, :total) AS g"
            ),
            {
                "prefix": prefix,
                "now": now - row_age,
                "updated": now - row_age,
                "total": total,
            },
        )

    commits = 0
    async with session_scope() as session:
        throttle = SqlAuthThrottle(
            session,
            retention_hours=retention_hours,
            cleanup_interval_seconds=0,
            cleanup_batch_size=batch_size,
        )
        original_commit = session.commit

        async def counting_commit() -> None:
            nonlocal commits
            commits += 1
            await original_commit()

        session.commit = counting_commit  # type: ignore[method-assign]
        result = await throttle.cleanup_expired(now=now)

    assert result.deleted == total
    assert result.batches == total // batch_size
    # 每次提交对应一批：`commits == batches + 1`，末尾那个 1 是 `session_scope` 退出时的提交。
    # 无界 DELETE 下 batches 会掉到 1（10 万行用例断言的是这一点），而这里一并对齐。
    assert commits == result.batches + 1, (
        f"提交次数 {commits} != 批次数 {result.batches} + 1："
        "每批必须单独提交，否则行锁持到整条事务结束"
    )


# ------------------------------------------------------- 节流表定期清扫作业（P2-1）


@module_loop
async def test_auth_throttle_purge_job_deletes_only_expired_unlocked() -> None:
    """调度作业 `auth-throttle-purge` 的作业体真跑一遍：只删「过期且不在锁定期」的行。

    此前 `cleanup_expired()` 只挂在登录/注册请求路径的机会式清扫上，全仓没有任何调度
    入口——某个命名空间不再被请求命中时（refresh 又因 `defer_cleanup=True` 不触发清扫），
    过期行无限堆积（第 5 轮评审 P2-1）。本用例走 main.py 里注册的那个作业体，同时钉住
    有界清扫的三条边界：过期未锁 → 删；未过期 → 留；过期但仍在锁定期 → 留（惩罚期不因
    清扫而提前解除）；别的命名空间同样只按过期条件处置，不越权。

    回查口径（第 9 轮评审 G9-3）：两处回查都按**本用例的精确 key 集合**
    （`key = ANY(:keys)`），不再用 `%purge-{suffix}%` 这类 LIKE 谓词——失败信号必须只
    由本用例自己插的行产生，别人的行既不能混进判定、也不能被收尾误伤。配套预插一条
    「外人行」：同带 `purge-` 前缀、后缀是**另一个**随机值、`updated_at` 用同一「远越过
    保留期」算法，但它不在 `keys`/`rows` 里，且带一条未来到期的 `locked_until`——作业
    语义删「过期**且不在锁定期**」的行、按时间不看 key，纯过期的外人行会被合法删掉，
    「仍存在」的断言就没有意义；借 `-locked` 行同款的锁定期保护后，它才是「本用例之外、
    作业必须不碰」的那一行。收尾同理只按精确 key 回收，外人行单独删。

    摘除点：把作业体改回无 `updated_at < cutoff` / 锁定期条件的整表删除 → 「留」的两条
    断言红；把 `_BATCH_DELETE` 的锁定条件去掉 → `locked_key` 被删，红；
    ①把 `purge_auth_throttle_expired()` 改成按 `purge-` 前缀扫删 → try 内「外人行仍存在」
    红；②把 finally 的精确 key 收尾换成 `DELETE … WHERE key LIKE '%purge-%'` → finally
    里第二次「外人行仍存在」回查红（第 9 轮评审 G9-3 注入两证）。
    """
    from app.main import purge_auth_throttle_expired

    now = now_utc()
    retention = settings.auth_throttle_retention_hours
    stale = now - timedelta(hours=retention * 2)   # 远越过保留期
    suffix = uuid.uuid4().hex[:8]
    rows = {
        # key: (updated_at, locked_until, 期望删除)
        f"admin-login:ip:purge-{suffix}-expired": (stale, None, True),
        f"admin-login:ip:purge-{suffix}-fresh": (now, None, False),
        f"admin-login:ip:purge-{suffix}-locked": (stale, now + timedelta(minutes=5), False),
        # 另一个命名空间：过期 → 同样按保留期口径删（作业不按命名空间偏袒，只按时间）
        f"user-refresh:ip:purge-{suffix}-expired": (stale, None, True),
        f"user-refresh:ip:purge-{suffix}-fresh": (now, None, False),
    }
    keys = list(rows)
    # 外人行（G9-3）：同前缀、另一个随机后缀、过期时间戳同款算法，但带锁定期保护；
    # 不属于本用例，作业与收尾都不许碰它。
    foreign_key = f"admin-login:ip:purge-{uuid.uuid4().hex[:8]}-foreign"
    try:
        async with session_scope() as session:
            for key, (updated, locked, _expect) in rows.items():
                await session.execute(
                    text(
                        "INSERT INTO auth_throttle"
                        " (key, failures, window_started_at, locked_until, updated_at)"
                        " VALUES (:k, 0, :ws, :lu, :u)"
                    ),
                    {"k": key, "ws": updated, "lu": locked, "u": updated},
                )
            await session.execute(
                text(
                    "INSERT INTO auth_throttle"
                    " (key, failures, window_started_at, locked_until, updated_at)"
                    " VALUES (:k, 0, :ws, :lu, :u)"
                ),
                {
                    "k": foreign_key,
                    "ws": stale,
                    "lu": now + timedelta(minutes=5),
                    "u": stale,
                },
            )

        result = await purge_auth_throttle_expired()

        assert isinstance(result, dict) and set(result) == {"deleted", "batches"}, result
        async with session_scope() as session:
            foreign_alive = (
                await session.execute(
                    text("SELECT count(*) FROM auth_throttle WHERE key = :k"),
                    {"k": foreign_key},
                )
            ).scalar_one()
        assert foreign_alive == 1, (
            "作业必须只按时间语义删（且尊重锁定期）：与本用例共享 `purge-` 前缀的"
            f"外人行被碰了（count={foreign_alive}）——改成按前缀扫删即此断言红"
        )
        async with session_scope() as session:
            left = {
                row[0]
                for row in (
                    await session.execute(
                        text("SELECT key FROM auth_throttle WHERE key = ANY(:keys)"),
                        {"keys": keys},
                    )
                ).all()
            }
        expected_left = {key for key, (_u, _l, expect) in rows.items() if not expect}
        assert left == expected_left, (
            f"作业只该删「过期且不在锁定期」的行：多删/漏删 {left ^ expected_left}"
        )
        assert result["deleted"] >= sum(1 for _e in rows.values() if _e[2]), result
    finally:
        # C6-3：本用例插的行必须**原样收回**。`-fresh` 行不过期、`-locked` 行在锁定期，
        # 定期作业永远不会碰它们——不收尾就是每跑一次在 auth_throttle 里积一组测试行；
        # 删除按**精确 key**（生成的 rows 全集），不放宽成按前缀扫表删别人的行。
        async with session_scope() as session:
            for key in keys:
                await session.execute(
                    text("DELETE FROM auth_throttle WHERE key = :k"), {"k": key}
                )
        async with session_scope() as session:
            leftover = (
                await session.execute(
                    text("SELECT count(*) FROM auth_throttle WHERE key = ANY(:keys)"),
                    {"keys": keys},
                )
            ).scalar_one()
        assert leftover == 0, (
            f"收尾后按本用例精确 key 集合回查必须 0 行，实剩 {leftover}——回收漏了"
        )
        # G9-3 第二证：精确收尾**之后**、外人行自删之前，外人行必须仍然在——收尾把
        # 精确 key 换成 `DELETE … WHERE key LIKE '%purge-%'` 时这条红（误伤别人的行）。
        async with session_scope() as session:
            foreign_after_cleanup = (
                await session.execute(
                    text("SELECT count(*) FROM auth_throttle WHERE key = :k"),
                    {"k": foreign_key},
                )
            ).scalar_one()
        assert foreign_after_cleanup == 1, "收尾只能删本用例自己的 key，不得按前缀误删外人行"
        async with session_scope() as session:
            await session.execute(
                text("DELETE FROM auth_throttle WHERE key = :k"), {"k": foreign_key}
            )


def test_auth_throttle_purge_job_is_registered_on_scheduler() -> None:
    """作业体可调用不算闭环——P2-1 的病根就是「全仓没人调用 `cleanup_expired`」。

    `api_client` 夹具不跑 lifespan，注册只能按源码钉：lifespan 里必须有
    `add_interval_job("auth-throttle-purge", settings.auth_throttle_cleanup_interval_seconds, ...)`，
    周期用既有的 `auth_throttle_cleanup_interval_seconds`（默认 600s，`gt=0`），不新造配置。

    摘除点：删掉 main.py 的这段注册 → 本用例红。
    """
    import inspect

    from app import main as app_main

    source = inspect.getsource(app_main.lifespan.__wrapped__)
    assert '"auth-throttle-purge"' in source, "auth_throttle 过期行必须挂定期清扫作业"
    assert "settings.auth_throttle_cleanup_interval_seconds" in source, (
        "作业周期复用既有配置，不许硬编码秒数或另起一套预算"
    )
    assert "purge_auth_throttle_expired" in source
