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
    "forwarded_chain_client",
    "forwarded_client_ip",
    "forwarded_headers_trusted",
    "forwarded_proto_for_client",
    "parse_trusted_cidrs",
    "peer_is_trusted",
    "scope_trusts_forwarded_headers",
    "trusts_forwarded_headers",
]

#: `Settings.trusted_proxy_cidrs` 的默认值（只信本机回环，nginx 与后端同机）。
#: 启动期不按「是否等于默认值」做拒绝判断：同机 nginx 用回环是合法部署，
#: 真正决定对外地址 scheme 的是运行期解析（非 dev 为 http 时 400）。
DEFAULT_LOOPBACK_CIDRS = "127.0.0.1/32,::1/128"


@lru_cache(maxsize=8)
def parse_trusted_cidrs(raw: str) -> tuple[tuple[Network, ...], tuple[str, ...]]:
    """严格解析 `TRUSTED_PROXY_CIDRS`（逗号/分号分隔），返回（网络, 非法原文）。

    `strict=True`：带掩码但主机位非 0 的写法（`10.1.1.1/8`）不再静默放宽成
    `10.0.0.0/8`；不带掩码的裸 IP 按 /32（`127.0.0.1` 等价 `127.0.0.1/32`）。
    非法项在非 dev 启动期直接拒绝（见 `auth_config_problems`）。
    """
    networks: list[Network] = []
    invalid: list[str] = []
    for part in (raw or "").replace(";", ",").split(","):
        text = part.strip()
        if not text:
            continue
        try:
            networks.append(ipaddress.ip_network(text, strict=True))
        except ValueError:
            invalid.append(text)
    return tuple(networks), tuple(invalid)


def _parse_address(text: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """解析 `IP` / `IP:port` / `[v6]:port`；解析不了返回 None。

    `X-Forwarded-For` 的段不保证是裸 IP：部分反代会追加 `IP:port`。端口随连接
    变化，原样当限流 key 会把同一个客户端打散到不同桶，所以这里剥掉端口；仍解析
    不了的段（`unknown`、域名、垃圾串）返回 None，调用方跳过而不是当成客户端。
    IPv4-mapped IPv6（`::ffff:10.0.0.5`）归一成 IPv4 地址，保证能命中 IPv4 CIDR。
    """
    candidate = (text or "").strip()
    if not candidate:
        return None
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        host = candidate
        if candidate.startswith("["):
            end = candidate.find("]")
            if end <= 0:
                return None
            host = candidate[1:end]
        elif candidate.count(":") == 1:
            host = candidate.split(":", 1)[0]
        else:
            return None
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def peer_is_trusted(peer: str | None, networks: Sequence[Network]) -> bool:
    """TCP 对端是否落在可信代理 CIDR 内；缺失/非法对端一律不可信。

    IPv4-mapped IPv6 先归一成 IPv4：双栈监听下对端可能显示为
    `::ffff:127.0.0.1`，不归一的话默认回环 CIDR 不命中、转发头被整段忽略。
    """
    address = _parse_address(peer)
    if address is None:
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


def _split_forwarded(value: str | Sequence[str] | None) -> list[str]:
    """展开 `X-Forwarded-*`：同名头可能有多行（HTTP 允许），必须全部合并。"""
    if not value:
        return []
    values = [value] if isinstance(value, str) else list(value)
    return [
        part.strip()
        for item in values
        for part in item.replace(";", ",").split(",")
        if part.strip()
    ]


def forwarded_chain_client(
    forwarded_for: str | Sequence[str] | None,
    *,
    peer: str | None,
    trusted_cidrs: str,
) -> tuple[str | None, int | None]:
    """从 `X-Forwarded-For` 链里解析真实客户端 IP。

    规则：**从右往左**跳过落在 `TRUSTED_PROXY_CIDRS` 里的代理地址，第一个非可信
    地址就是客户端；整条链都可信或没有 XFF 时回退 TCP 对端。

    为什么不能取最左/最右：最左是客户端自带的伪造值；最右是最近一层代理的地址
    （前层代理追加时它就是前层代理，所有用户共用一个限流桶）。只有「跳过可信 hops」
    才既不认伪造值、也不把桶塌缩到代理上。返回的第二个值是客户端在链里的下标，
    `X-Forwarded-Proto` 的取值要与它对齐（同一跳记录的协议）。

    解析不了的段（`unknown`、域名、垃圾串）**跳过继续往左找**，不当作客户端 IP：
    否则它会被写进审计/限流 key（可被任意字符串污染），端口写法也已被
    `_parse_address` 剥掉。整条链都不可用（全可信/全垃圾/无 XFF）时回退 TCP 对端。
    """
    networks, _ = parse_trusted_cidrs(trusted_cidrs)
    parts = _split_forwarded(forwarded_for)
    for index in range(len(parts) - 1, -1, -1):
        address = _parse_address(parts[index])
        if address is None:
            continue
        if any(
            address in network
            for network in networks
            if network.version == address.version
        ):
            continue
        return str(address), index
    return peer, None


def forwarded_client_ip(
    forwarded_for: str | Sequence[str] | None,
    *,
    peer: str | None,
    trusted_cidrs: str,
) -> str | None:
    """`forwarded_chain_client` 的 IP 部分（审计与限流共用同一口径）。"""
    ip, _ = forwarded_chain_client(
        forwarded_for, peer=peer, trusted_cidrs=trusted_cidrs
    )
    return ip


def forwarded_proto_for_client(
    forwarded_for: str | Sequence[str] | None,
    forwarded_proto: str | Sequence[str] | None,
    *,
    peer: str | None,
    trusted_cidrs: str,
) -> str | None:
    """按与 XFF 相同的「从右往左跳过可信代理」规则取 `X-Forwarded-Proto`。

    每层代理可能同时追加 XFF 与 XFP（nginx `$proxy_add_x_forwarded_for` /
    `$scheme`），两者按下标对齐：客户端在 XFF 的下标 i，对应的 XFP[i] 就是
    客户端→第一跳的协议。**只有两链段数一致时才按下标对齐**；客户端多带一段
    XFP 时下标会落在伪造值上，此时退回最右值（最近一层可信代理追加/覆写的协议）。
    链里找不到非可信下标（全可信/无 XFF）时同样退回最右值。
    """
    values = [part.lower() for part in _split_forwarded(forwarded_proto)]
    if not values:
        return None
    parts = _split_forwarded(forwarded_for)
    _, index = forwarded_chain_client(
        forwarded_for, peer=peer, trusted_cidrs=trusted_cidrs
    )
    if index is not None and len(values) == len(parts) and 0 <= index < len(values):
        return values[index]
    return values[-1]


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