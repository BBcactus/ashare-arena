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
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from app.identity.application.users import RegisterUser
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"
PASSWORD = "bf2-pass-1234"


async def _register(username: str) -> uuid.UUID:
    async with session_scope() as session:
        user = await RegisterUser(SqlIdentityRepository(session)).execute(
            username=username, password=PASSWORD
        )
    return user.id


async def _set_disabled(user_id: uuid.UUID) -> None:
    async with session_scope() as session:
        await session.execute(
            text("UPDATE user_account SET status = 'disabled' WHERE id = :uid"),
            {"uid": user_id},
        )


async def _cleanup(user_id: uuid.UUID) -> None:
    async with session_scope() as session:
        await session.execute(
            text("DELETE FROM user_account WHERE id = :uid"), {"uid": user_id}
        )
        await session.execute(
            text("DELETE FROM principal WHERE id = :pid"),
            {"pid": (
                await session.execute(
                    text("SELECT principal_id FROM user_account WHERE id = :uid"),
                    {"uid": user_id},
                )
            ).scalar()},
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
    user_id = await _register(tag)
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
        await _cleanup(user_id)


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_active_account_login_still_issues_token(api_client: AsyncClient) -> None:
    """对照：登录链路本身没坏——active 账号正确口令照常 200 发 token。"""
    tag = "bf2ok" + uuid.uuid4().hex[:10]
    user_id = await _register(tag)
    try:
        result = await _login(api_client, tag, PASSWORD)
        assert result["status"] == 200, result["body"]
        assert result["body"]["data"]["access_token"]
    finally:
        await _cleanup(user_id)
