"""JWT（HS256）：用户登录凭证，浏览器和脚本都能用（`Authorization: Bearer <token>`）。

只放最小声明：`sub`（user principal id）、`uid`（user_account id）、`name`、`iat`、`exp`、`typ`，
access 另带 `jti`（= `user_session.id`，服务端撤销锚点）。
**不放权限**——权限每次从库里读，否则改权限要等 token 过期才生效。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import jwt

from app.shared.kernel.errors import Unauthorized
from app.shared.kernel.uuid_values import uuid_strings

ALGORITHM = "HS256"
TOKEN_TYPE = "user"
#: 会话撤销片（item 224）：登录新签的是短效 access（`typ="access"` + `jti`，撤销查
#: `user_session`）；`typ="user"` 是升级前签发、无 `jti` 的旧形态——兼容窗口内
#: （各自 `exp` 前）继续按 `token_version` 水位校验，见 `docs/security.md` §一。
ACCESS_TOKEN_TYPE = "access"

#: 允许的 `typ` 集合：只认这两类；管理员通道不是 JWT，agent 走 apikey。
_ACCEPTED_TYPES = {TOKEN_TYPE, ACCESS_TOKEN_TYPE}


class TokenError(Unauthorized):
    code = "auth.token_invalid"


def encode_token(
    *,
    subject: UUID,
    claims: dict[str, Any] | None = None,
    secret: str,
    ttl_hours: int,
    ttl_minutes: float | None = None,
    jti: str | None = None,
    token_type: str = TOKEN_TYPE,
) -> tuple[str, datetime]:
    """签发用户 JWT。`ttl_minutes` 给了就按分钟计（access 用），否则按 `ttl_hours`。"""
    now = datetime.now(UTC)
    if ttl_minutes is not None:
        expires_at = now + timedelta(minutes=ttl_minutes)
    else:
        expires_at = now + timedelta(hours=ttl_hours)
    payload: dict[str, Any] = {
        "sub": str(subject),
        "typ": token_type,
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
        **(claims or {}),
    }
    if jti is not None:
        payload["jti"] = jti
    return jwt.encode(uuid_strings(payload), secret, algorithm=ALGORITHM), expires_at


def decode_token(token: str, *, secret: str) -> dict[str, Any]:
    try:
        payload = jwt.decode(token, secret, algorithms=[ALGORITHM])
    except jwt.ExpiredSignatureError as exc:
        raise TokenError("登录已过期，请重新登录") from exc
    except jwt.InvalidTokenError as exc:
        raise TokenError("登录凭证无效") from exc
    if payload.get("typ") not in _ACCEPTED_TYPES:
        raise TokenError("登录凭证类型不对")
    try:
        payload["subject"] = UUID(payload["sub"])
        payload["uid"] = UUID(payload["uid"])
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise TokenError("登录凭证缺少主体") from exc
    return payload
