"""认证限流的用例辅助（VULN-05）：统一 429 错误体与 `Retry-After` 口径。

用户登录 / 管理员登录 / 注册 / 配对码兑换共用同一套对外语义：
- HTTP 429，`data.code = "auth.rate_limited"`；
- `data.detail.retry_after_seconds` 与响应头 `Retry-After` 同值；
- 文案不区分「账号锁」还是「IP 锁」、不暴露账号是否存在。
"""
from __future__ import annotations

from app.shared.kernel.errors import RateLimited


def rate_limited_error(message: str, retry_after_seconds: int) -> RateLimited:
    seconds = max(1, int(retry_after_seconds))
    return RateLimited(
        message,
        code="auth.rate_limited",
        detail={"retry_after_seconds": seconds},
        retry_after=seconds,
    )
