"""可信反向代理判定：只有来自 `TRUSTED_PROXY_CIDRS` 的 TCP 对端，
才允许其 `X-Forwarded-Proto` / `X-Forwarded-Host` / `X-Forwarded-For` 被采信。

为什么需要这层：`TRUST_PROXY_HEADERS=true` 只说明「部署在反代后面」，不说明
「每个连进来的请求都经过反代」。后端若同时能被直连（监听面配错、防火墙漏开），
任何客户端都能自带 `X-Forwarded-For/Proto/Host`，伪造审计 IP、绕开 IP 维度限流、
让 HSTS/scheme 判断失真。这里用 TCP 对端 CIDR 把「谁有资格说话」钉死：
默认只信本机回环（nginx 与后端同机，见 `deploy/systemd` + `deploy/nginx.conf`）；
反代在另一台机器时把它的内网地址写进 `TRUSTED_PROXY_CIDRS`。

同时 `backend/run.py` 与 systemd 单元都**无条件**给 uvicorn 传 `--no-proxy-headers`：
uvicorn 的 `ProxyHeadersMiddleware` 会直接把 `scope["client"]` 改写成
`X-Forwarded-For` 的值，一旦它先改写，这里就再也拿不到真实对端、CIDR 校验会失效。
转发头的解析与信任只允许在应用层这一处（`request_is_https` / `client_ip` /
`rate_limit_client_ip` / `public_base` 都走 `trusts_forwarded_headers`）。

纯函数 + 两个请求/scope 便捷入口；不 import FastAPI 业务层。
"""
from __future__ import annotations

import ipaddress
from collections.abc import Sequence
from functools import lru_cache

from starlette.requests import Request
from starlette.types import Scope

from app.core.config import settings

Network = ipaddress.IPv4Network | ipaddress.IPv6Network

__all__ = [
    "forwarded_headers_trusted",
    "parse_trusted_cidrs",
    "peer_is_trusted",
    "scope_trusts_forwarded_headers",
    "trusts_forwarded_headers",
]


@lru_cache(maxsize=8)
def parse_trusted_cidrs(raw: str) -> tuple[tuple[Network, ...], tuple[str, ...]]:
    """解析 `TRUSTED_PROXY_CIDRS`（逗号/分号分隔），返回（网络, 非法原文）。

    `strict=False` 允许 `127.0.0.1` 这种不带掩码的写法（按 /32 处理）。
    """
    networks: list[Network] = []
    invalid: list[str] = []
    for part in (raw or "").replace(";", ",").split(","):
        text = part.strip()
        if not text:
            continue
        try:
            networks.append(ipaddress.ip_network(text, strict=False))
        except ValueError:
            invalid.append(text)
    return tuple(networks), tuple(invalid)


def peer_is_trusted(peer: str | None, networks: Sequence[Network]) -> bool:
    """TCP 对端是否落在可信代理 CIDR 内；缺失/非法对端一律不可信。"""
    if not peer:
        return False
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return any(
        address in network for network in networks if network.version == address.version
    )


def forwarded_headers_trusted(
    *, enabled: bool, peer: str | None, trusted_cidrs: str
) -> bool:
    """转发头是否可采信：开关打开 **且** 对端在可信 CIDR 内。"""
    if not enabled:
        return False
    networks, _ = parse_trusted_cidrs(trusted_cidrs)
    return peer_is_trusted(peer, networks)


def _peer_from_client(client: object) -> str | None:
    # ASGI `scope["client"]` 是 `(host, port)` 或 None；Starlette Request.client 是
    # `Address(host=..., port=...)`。两种都只取 host，缺了就不可信。
    if client is None:
        return None
    if isinstance(client, tuple):
        return client[0] if client else None
    return getattr(client, "host", None)


def trusts_forwarded_headers(
    request: Request,
    *,
    enabled: bool | None = None,
    trusted_cidrs: str | None = None,
) -> bool:
    """请求上下文里的转发头信任判定（默认读全局 settings，测试可显式注入）。"""
    if enabled is None:
        enabled = settings.trust_proxy_headers
    if trusted_cidrs is None:
        trusted_cidrs = settings.trusted_proxy_cidrs
    return forwarded_headers_trusted(
        enabled=enabled,
        peer=_peer_from_client(request.client),
        trusted_cidrs=trusted_cidrs,
    )


def scope_trusts_forwarded_headers(
    scope: Scope,
    *,
    enabled: bool | None = None,
    trusted_cidrs: str | None = None,
) -> bool:
    """ASGI scope 版本（纯 ASGI 中间件用，拿不到 `Request` 包装）。"""
    if enabled is None:
        enabled = settings.trust_proxy_headers
    if trusted_cidrs is None:
        trusted_cidrs = settings.trusted_proxy_cidrs
    return forwarded_headers_trusted(
        enabled=enabled,
        peer=_peer_from_client(scope.get("client")),
        trusted_cidrs=trusted_cidrs,
    )