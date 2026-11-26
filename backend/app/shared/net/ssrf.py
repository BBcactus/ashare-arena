"""WebFetch 出口的 SSRF 防护（S3）。

WebFetch 能打 `127.0.0.1:8700`、`169.254.169.254`（云元数据）、局域网地址。v1 的
口径是**拒绝本机 / 私有网段 / link-local**：先做纯字面检查（主机名、字面 IP、scheme），
再解析 DNS 复核（防 `evil.example` → `127.0.0.1`）。

两段拆开是为了可单测：`url_block_reason()` 不碰网络；`resolve_block_reason()` 是它
的异步包装，ACP gate 在发 `allow_once` 之前 await 一次。
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

#: 明确指向本机 / 云元数据服务的主机名（大小写不敏感）。
_BLOCKED_HOSTS: frozenset[str] = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata",
        "metadata.google.internal",
    }
)

#: 内网/保留后缀：公网上不存在，只可能是内网或特殊用途。
_BLOCKED_SUFFIXES: tuple[str, ...] = (
    ".localhost",
    ".local",
    ".internal",
    ".lan",
    ".intranet",
    ".home.arpa",
)

_ALLOWED_SCHEMES: frozenset[str] = frozenset({"http", "https"})

#: Clash / TUN 类代理的 fake-IP 段：本机 DNS 把**公网域名**解析成这里的地址，
#: 真实连接由代理转发。把它按私有网段拒掉会把所有出网打死，而它本身不可路由，
#: 不构成 SSRF 目标。
_PROXY_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")


def _blocked_ip_reason(value: str) -> str | None:
    """字面 IP 是否属于禁止网段；不是 IP 或公网返回 None。"""
    try:
        address = ipaddress.ip_address(value.strip().strip("[]"))
    except ValueError:
        return None
    if address.version == 4 and address in _PROXY_FAKE_IP_NET:
        return None
    if (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    ):
        return f"目标 IP 属于内网/保留网段（{address}）"
    return None


def url_block_reason(url: str) -> str | None:
    """同步检查 URL 字面量：拒绝本机名、单标签主机、内网后缀、私有字面 IP。

    放行返回 `None`。不解析 DNS——那是 `resolve_block_reason()` 的事。
    """
    raw = (url or "").strip()
    if not raw:
        return "URL 为空"
    parts = urlsplit(raw)
    if parts.scheme.lower() not in _ALLOWED_SCHEMES:
        return f"只允许 http/https（收到 {parts.scheme or '空'}）"
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        return "URL 缺少主机名"
    if host in _BLOCKED_HOSTS:
        return f"拒绝访问本机/元数据主机（{host}）"
    if host.endswith(_BLOCKED_SUFFIXES):
        return f"拒绝访问内网域名（{host}）"
    literal = _blocked_ip_reason(host)
    if literal is not None:
        return literal
    if "." not in host and ":" not in host:
        # 单标签主机名没有公网 DNS 语义，只可能在局域网里被解析
        return f"拒绝访问单标签内网主机（{host}）"
    return None


async def resolve_block_reason(url: str, *, timeout: float = 2.0) -> str | None:
    """字面检查 + DNS 复核；放行返回 `None`。

    DNS 解析失败按「无法确认目标」拒绝：WebFetch 自己也会解析失败，提前给一句明确的
    拒绝文案比让工具卡住更好。超时用 2 秒，避免权限回调把整轮拖慢。
    """
    reason = url_block_reason(url)
    if reason is not None:
        return reason
    host = (urlsplit(url).hostname or "").strip()
    try:
        infos = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(
                host, None, type=socket.SOCK_STREAM
            ),
            timeout,
        )
    except (TimeoutError, OSError):
        return f"无法解析主机（{host}），已拒绝"
    for info in infos:
        literal = _blocked_ip_reason(str(info[4][0]))
        if literal is not None:
            return f"{host} 解析到{literal}"
    return None


__all__ = ["resolve_block_reason", "url_block_reason"]
