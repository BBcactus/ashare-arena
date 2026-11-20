"""JWT（HS256）：用户登录凭证，浏览器和脚本都能用（`Authorization: Bearer <token>`）。

只放最小声明：`sub`（user principal id）、`uid`（user_account id）、`name`、`iat`、`exp`、`typ`。
**不放权限**——权限每次从库里读，否则改权限要等 token 过期才生效。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import jwt

from app.shared.kernel.errors import Forbidden

ALGORITHM = "HS256"
TOKEN_TYPE = "user"


class TokenError(Forbidden):
    code = "auth.token_invalid"


def encode_token(
    *, subject: int, claims: dict[str, Any] | None = None, secret: str, ttl_hours: int
) -> tuple[str, datetime]:
    now = datetime.now(UTC)
    expires_at = now + timedelta(hours=ttl_hours)
    payload: dict[str, Any] = {
        "sub": str(subject),
        "typ": TOKEN_TYPE,
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
        **(claims or {}),
    }
    return jwt.encode(payload, secret, algorithm=ALGORITHM), expires_at


def decode_token(token: str, *, secret: str) -> dict[str, Any]:
    try:
        payload = jwt.decode(token, secret, algorithms=[ALGORITHM])
    except jwt.ExpiredSignatureError as exc:
        raise TokenError("登录已过期，请重新登录") from exc
    except jwt.InvalidTokenError as exc:
        raise TokenError("登录凭证无效") from exc
    if payload.get("typ") != TOKEN_TYPE:
        raise TokenError("登录凭证类型不对")
    try:
        payload["subject"] = int(payload["sub"])
    except (KeyError, TypeError, ValueError) as exc:
        raise TokenError("登录凭证缺少主体") from exc
    return payload
