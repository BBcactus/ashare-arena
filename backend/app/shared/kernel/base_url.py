"""对外可达的 base URL：所有要给外部看的 URL 都从这里取。

为什么需要一层：反代后 `request.base_url` 的 scheme 往往是 http、host 是内网地址，
拼出来的 `install.md` / MCP 模板 / 技能包里的地址在别的机器上连不上。

优先级：
1. `PUBLIC_BASE_URL`（生产配域名，最可靠）；
2. `TRUST_PROXY_HEADERS=true` 时读 `X-Forwarded-Proto` / `X-Forwarded-Host`（由 nginx 覆写）；
3. `request.base_url`（本地开发）。

这里**不做 host 白名单**：配了 `PUBLIC_BASE_URL` 就是部署方的显式意图，无条件用它。
"""
from __future__ import annotations

from fastapi import Request

from app.core.config import settings

__all__ = ["public_base"]


def public_base(request: Request) -> str:
    configured = settings.public_base_url.strip()
    if configured:
        return configured.rstrip("/")

    if settings.trust_proxy_headers:
        # 代理可能追加多段（`a, b`），最左一段是客户端看到的原始值。
        proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
        host = request.headers.get("x-forwarded-host", "").split(",")[0].strip()
        if host:
            return f"{proto or request.url.scheme}://{host}".rstrip("/")

    return str(request.base_url).rstrip("/")
