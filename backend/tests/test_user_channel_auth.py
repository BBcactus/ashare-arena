"""用户通道的凭证分流（item 236 D1）：apikey ≠ 坏掉的 JWT。

`require_user` 只服务 `/my/*`（owner 的活：开户、挪本金、存入模拟资金）。agent 的
`zt_` apikey 是**有效凭证**，只是没有用户通道权限；以前一律走 `decode_token` 失败 →
`auth.token_invalid`（「登录凭证无效」），agent/owner 会去重签 key 或重新登录，查错方向。

这里不连库：apikey 分支在 `decode_token` / `session_scope` 之前就抛，正是要钉住的顺序。
"""
from __future__ import annotations

import pytest
from starlette.requests import Request

from app.identity.api.deps import require_user
from app.shared.kernel.errors import DomainError


def _request(authorization: str | None = None, x_api_key: str | None = None) -> Request:
    headers = []
    if authorization is not None:
        headers.append((b"authorization", authorization.encode()))
    if x_api_key is not None:
        headers.append((b"x-api-key", x_api_key.encode()))
    return Request({"type": "http", "headers": headers})


@pytest.mark.parametrize(
    "headers",
    [
        {"authorization": "Bearer zt_agent-apikey-not-a-jwt"},
        {"x_api_key": "zt_agent-apikey-not-a-jwt"},
    ],
    ids=["authorization-bearer", "x-api-key"],
)
async def test_apikey_on_user_channel_is_forbidden_not_token_invalid(headers: dict) -> None:
    """有效形状的 apikey 打到 `/my/*` → 403 `auth.forbidden`，不是 `auth.token_invalid`。"""
    with pytest.raises(DomainError) as exc_info:
        await require_user(_request(**headers))

    exc = exc_info.value
    assert exc.http_status == 403
    assert exc.code == "auth.forbidden"
    assert "没有用户通道权限" in exc.message


async def test_missing_credential_keeps_missing_token_code() -> None:
    """没带凭证仍是 `auth.missing_token`（「没带」与「没权限」是两回事）。"""
    with pytest.raises(DomainError) as exc_info:
        await require_user(_request())

    exc = exc_info.value
    assert exc.http_status == 401
    assert exc.code == "auth.missing_token"


async def test_malformed_jwt_keeps_token_invalid_code() -> None:
    """JWT 形状（两段点）但坏掉 → 仍是 `auth.token_invalid`，别把「坏的」说成「没权限」。"""
    with pytest.raises(DomainError) as exc_info:
        await require_user(_request(authorization="Bearer aaa.bbb.ccc"))

    exc = exc_info.value
    assert exc.http_status in {401, 403}
    assert exc.code == "auth.token_invalid"
