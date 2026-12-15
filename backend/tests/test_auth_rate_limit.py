"""认证防爆破 / 枚举收敛的 HTTP 集成用例（安全扫描 VULN-05 / P-D）。

真库 + 真 app（`api_client` 夹具）：只有走完「路由 → 用例 → DB 行锁 → JSONResponse」
才能验证 429 头、Retry-After、统一文案与并发不超发。每个用例用唯一的用户名/IP，
互不依赖；临时库跑完即 drop。
"""
from __future__ import annotations

import asyncio
import uuid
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
    assert resp.status_code == 403
    assert resp.json()["data"]["code"] == "forbidden"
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
