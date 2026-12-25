"""停用账号在登录面与未知用户/错口令不可区分（B 路线 BF2，真库 + 真路由）。

`docs/security.md` 对 `POST /auth/login` 的承诺：失败统一 `403 auth.bad_credentials`，
**不暴露账号是否存在**（VULN-05 收敛）。此前「账号存在 + 口令正确 + 已停用」返回
`auth.user_disabled`「账号已停用」，把这条枚举通道重新打开了一道缝。现在三类请求
必须同状态码、同错误码、同文案，且都换不出 token；管理员停用账号只是**不发消息**，
不是能登录。

红点注入：把 `LoginUser.execute` 的停用分支退回 `Forbidden("账号已停用", code=
"auth.user_disabled")` → 第三条请求（停用 + 正确口令）的错误码/文案对不齐，用例变红。

DB 不可用时整个文件 skip（`api_client` fixture 自带跳过）。
"""
from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from app.core.config import settings
from app.identity.application.users import RegisterUser
from app.identity.domain.throttle import (
    opaque_ip,
    user_login_ip_key,
    user_login_username_key,
)
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"
PASSWORD = "bf2-pass-1234"
#: `api_client` 的 `httpx.ASGITransport`（0.29.0 实测）默认 `client=("127.0.0.1", 123)`，
#: 路由 `rate_limit_client_ip` 在无 XFF、不信任代理头时取该 TCP 对端——IP 维度 throttle
#: key 由此可精确推导（复评 P3-2：只清本用例确定产生的行，不全表删）。
TRANSPORT_CLIENT_IP = "127.0.0.1"


def _login_throttle_keys(*usernames: str) -> list[str]:
    """本用例失败登录确定写下的 `auth_throttle` key：账号维度逐个 + 共享 IP 维度。"""
    keys = [user_login_username_key(username.strip().lower()) for username in usernames]
    keys.append(
        user_login_ip_key(
            opaque_ip(TRANSPORT_CLIENT_IP, secret=settings.auth_throttle_ip_secret)
        )
    )
    return keys


async def _register(username: str) -> tuple[uuid.UUID, uuid.UUID]:
    """注册并**当场取回 principal_id**：`user_account.principal_id` 是无外键的普通列
    （`identity/infrastructure/models.py`），删完 user_account 再回查就是 NULL，
    会在 `principal` 表留下孤儿行（复评 R2）。"""
    async with session_scope() as session:
        user = await RegisterUser(SqlIdentityRepository(session)).execute(
            username=username, password=PASSWORD
        )
    return user.id, user.principal_id


async def _set_disabled(user_id: uuid.UUID) -> None:
    async with session_scope() as session:
        await session.execute(
            text("UPDATE user_account SET status = 'disabled' WHERE id = :uid"),
            {"uid": user_id},
        )


async def _cleanup(
    user_id: uuid.UUID, principal_id: uuid.UUID, *, throttle_keys: Sequence[str] = ()
) -> None:
    """收尾顺序对齐仓内现成用例（先取 id 再删，如 `test_agent_disabled_auth_db.py`）：
    清 principal 名下行 → 删 user_account → 删 principal → 按精确 key 清
    `auth_throttle`（复评 P3-2；按 key 清不全表删，避免影响别人的用例）。"""
    async with session_scope() as session:
        await session.execute(
            text("DELETE FROM principal_session WHERE principal_id = :pid"),
            {"pid": principal_id},
        )
        await session.execute(
            text("DELETE FROM user_account WHERE id = :uid"), {"uid": user_id}
        )
        await session.execute(
            text("DELETE FROM principal WHERE id = :pid"), {"pid": principal_id}
        )
        for key in throttle_keys:
            await session.execute(
                text("DELETE FROM auth_throttle WHERE key = :k"), {"k": key}
            )


async def _assert_rows_gone(
    user_id: uuid.UUID, principal_id: uuid.UUID, *, throttle_keys: Sequence[str] = ()
) -> None:
    """泄漏守卫：本用例创建的 principal / user_account、写下的 throttle 行收尾后必须为 0。"""
    async with session_scope() as session:
        users_left = (
            await session.execute(
                text("SELECT count(*) FROM user_account WHERE id = :uid"),
                {"uid": user_id},
            )
        ).scalar_one()
        principals_left = (
            await session.execute(
                text("SELECT count(*) FROM principal WHERE id = :pid"),
                {"pid": principal_id},
            )
        ).scalar_one()
        throttle_leaks = [
            key
            for key in throttle_keys
            if (
                await session.execute(
                    text("SELECT count(*) FROM auth_throttle WHERE key = :k"),
                    {"k": key},
                )
            ).scalar_one()
        ]
    assert (users_left, principals_left, throttle_leaks) == (0, 0, []), (
        f"收尾泄漏：user_account={users_left}, principal={principals_left}, "
        f"auth_throttle={throttle_leaks}"
    )


async def _login(client: AsyncClient, username: str, password: str) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/auth/login", json={"username": username, "password": password}
    )
    return {"status": response.status_code, "body": response.json()}


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_disabled_account_login_indistinguishable_from_bad_credentials(
    api_client: AsyncClient,
) -> None:
    tag = "bf2" + uuid.uuid4().hex[:10]
    user_id, principal_id = await _register(tag)
    # 失败登录（未知用户 / 错口令）写账号维度 + 共享 IP 维度计数；停用+对口令不计数
    throttle_keys = _login_throttle_keys(tag, f"ghost-{tag}")
    try:
        await _set_disabled(user_id)
        unknown = await _login(api_client, f"ghost-{tag}", "whatever-1")
        disabled_wrong = await _login(api_client, tag, "wrong-password")
        disabled_right = await _login(api_client, tag, PASSWORD)

        assert unknown["status"] == disabled_wrong["status"] == disabled_right["status"] == 403
        codes = [
            r["body"]["data"]["code"] for r in (unknown, disabled_wrong, disabled_right)
        ]
        assert codes == ["auth.bad_credentials"] * 3
        # REST envelope：`{code, message, data}`（`shared/kernel/envelope.py`）
        messages = {r["body"]["message"] for r in (unknown, disabled_wrong, disabled_right)}
        assert messages == {"用户名或口令不对"}
        # 停用 + 正确口令也绝不发 token
        assert "access_token" not in str(disabled_right["body"])
    finally:
        await _cleanup(user_id, principal_id, throttle_keys=throttle_keys)
    await _assert_rows_gone(
        user_id, principal_id, throttle_keys=throttle_keys
    )


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_active_account_login_still_issues_token(api_client: AsyncClient) -> None:
    """对照：登录链路本身没坏——active 账号正确口令照常 200 发 token。"""
    tag = "bf2ok" + uuid.uuid4().hex[:10]
    user_id, principal_id = await _register(tag)
    # 成功登录会 `throttle.clear` 账号维度 key；本用例不产生失败计数
    throttle_keys = _login_throttle_keys(tag)
    try:
        result = await _login(api_client, tag, PASSWORD)
        assert result["status"] == 200, result["body"]
        assert result["body"]["data"]["access_token"]
    finally:
        await _cleanup(user_id, principal_id, throttle_keys=throttle_keys)
    await _assert_rows_gone(
        user_id, principal_id, throttle_keys=throttle_keys
    )
