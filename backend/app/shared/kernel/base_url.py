"""对外可达的 base URL：所有要给外部看的 URL 都从这里取。

为什么需要一层：反代后 `request.base_url` 的 scheme 往往是 http、host 是内网地址，
拼出来的 `install.md` / MCP 模板 / 技能包里的地址在别的机器上连不上；同时请求 `Host`
是客户端可控的（Host 头注入），**绝不能无脑反射进对外分发内容**。

优先级：
1. `PUBLIC_BASE_URL`（生产必配，最可靠；配了就无条件用它，忽略 Host / 代理头）；
2. `TRUST_PROXY_HEADERS=true` 时读 `X-Forwarded-Proto` / `X-Forwarded-Host` 的
   **最右可信值**（与 `core/middleware.py::forwarded_proto`、安全头的 HSTS 判断
   同一口径：重复同名头取最后一个，逗号链取最后一段；最左段可被客户端自带伪造），
   但 Host 必须命中 `PUBLIC_ALLOWED_HOSTS` 白名单，否则不采信；
3. 请求 `Host` 也必须命中 `PUBLIC_ALLOWED_HOSTS` 白名单才会被采用；
4. dev/test 环境且未配置 `PUBLIC_BASE_URL` / 白名单时，只允许本机 loopback /
   局域网私网地址 / `testserver` 回落 `request.base_url` 以便本地开发；
   链路本地地址（`169.254.*`）不回落；
5. 其余情况 fail closed（抛 400，不反射任何请求方提供的 Host）。

非 dev 环境若既没有 `PUBLIC_BASE_URL` 也没有合法的 `PUBLIC_ALLOWED_HOSTS` 项，启动期
`core/auth_config.py` 会直接拒绝启动；这里的 400 是运行期兜底。`PUBLIC_BASE_URL` 与
白名单的解析/校验在 `shared/kernel/public_url.py`，启动期与请求期共用同一套规则。
"""
from __future__ import annotations

import ipaddress
import logging
from functools import lru_cache
from urllib.parse import urlsplit

from fastapi import Request

from app.core.auth_config import insecure_dev_defaults_allowed
from app.core.config import settings
from app.shared.kernel.errors import BadRequest
from app.shared.kernel.proxy_trust import (
    forwarded_proto_for_client,
    trusts_forwarded_headers,
)
from app.shared.kernel.public_url import (
    canonical_public_base_url,
    format_authority,
    normalize_authority,
    public_base_url_problem,
    split_allowed_hosts,
)

logger = logging.getLogger(__name__)

__all__ = ["host_dependent_headers", "is_internal_base", "public_base"]

_LOCAL_DEV_HOSTS = {"testserver", "test", "localhost"}


@lru_cache(maxsize=1)
def _warn_plain_http_once() -> None:
    """只告警一次：白名单模式推导出 `http://` 时，生产部署大概率漏了 TLS。"""
    logger.warning(
        "PUBLIC_ALLOWED_HOSTS 只推导出 http:// 对外地址：生产应配置 "
        "PUBLIC_BASE_URL=https://... 或在反代终止 TLS 并透传 X-Forwarded-Proto=https"
    )


def host_dependent_headers() -> dict[str, str]:
    """分发响应头：内容随 Host 变化，禁止代理跨 Host 复用或缓存旧版。"""
    return {
        "cache-control": "no-store",
        "vary": "Host, X-Forwarded-Host, X-Forwarded-Proto",
    }


def _allowed_host_entries() -> set[tuple[str, int | None]]:
    """解析 `PUBLIC_ALLOWED_HOSTS`；非法项请求期忽略（非 dev 启动期已拒）。"""
    entries, _ = split_allowed_hosts(settings.public_allowed_hosts or "")
    return entries


def _last_forwarded(request: Request, name: str) -> str:
    """取代理头的**最右可信值**（与 `core/middleware.py::forwarded_proto` 同口径）。

    重复同名头取最后一个、逗号多值链再取最后一段：最右是最近一层可信代理追加
    或覆写的值，最左是客户端可以自带的。两边取值方向必须一致——若这里取最左，
    客户端伪造 `X-Forwarded-Proto: https` 会让 `public_base` 拼出 https 链接，
    而 HSTS / 安全头按最右判断仍是 http，分发地址与传输层语义自相矛盾。

    `X-Forwarded-For` 的客户端解析是另一套口径（右→左跳过可信代理），不要套用到
    对外地址；`X-Forwarded-Proto` 由 `forwarded_proto_for_client` 按 XFF 下标对齐。
    """
    values = request.headers.getlist(name)
    if not values:
        return ""
    parts = [part.strip() for part in values[-1].split(",") if part.strip()]
    return parts[-1] if parts else ""


def _is_local_dev_host(host: str) -> bool:
    """dev 回落允许本机/局域网地址，但不允许链路本地（云元数据 169.254.169.254）。

    局域网 IP 是本地开发最常见的入口（手机/另一台机器访问 `http://192.168.x.x:8700`），
    全拒会让心跳和安装页在 dev 下 400；链路本地地址则是 SSRF 常见目标，必须排除。
    """
    if host in _LOCAL_DEV_HOSTS or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if address.is_link_local:
        return False
    return address.is_loopback or address.is_private


def _configured_base() -> str | None:
    """校验并归一 `PUBLIC_BASE_URL`；非法配置在请求期也 fail closed。

    非 dev 环境启动期已经拒绝非法值（`core/auth_config.py`）；这里兜住 dev 和
    运行期改配置的情况，绝不把非法字符串反射进分发内容。
    """
    raw = settings.public_base_url or ""
    if not raw.strip():
        return None
    if public_base_url_problem(raw) is not None:
        raise BadRequest(
            "PUBLIC_BASE_URL 配置非法，拒绝生成对外地址",
            code="public_base.invalid_config",
        )
    return canonical_public_base_url(raw)


def public_base(request: Request) -> str:
    """对外可达 base；非 dev 若最终 scheme 仍是 http 则本请求直接 400。

    启动期已经拒绝「allowlist-only + 声明直连」和「allowlist-only + 只信回环代理」
    这两类必然推导出 http 的组合；这里兜住运行期才知道的情况（可信代理回源走
    HTTP / 反代忘透传 `X-Forwarded-Proto: https`）。宁可让安装页与回跳报错，
    也不把 http 安装链接、包内地址、token 链路发出去。
    """
    base = _resolve_public_base(request)
    if (
        not insecure_dev_defaults_allowed(settings)
        and urlsplit(base).scheme.lower() != "https"
    ):
        raise BadRequest(
            "非 dev 环境对外地址解析为 http://：拒绝下发明文安装链接/回跳地址；"
            "请配置 PUBLIC_BASE_URL=https://… 并让可信反代透传 "
            "X-Forwarded-Proto: https（或 CDN 回源改 HTTPS）",
            code="public_base_insecure",
        )
    return base


def _resolve_public_base(request: Request) -> str:
    configured = _configured_base()
    if configured:
        return configured

    entries = _allowed_host_entries()
    request_scheme = "https" if request.url.scheme == "https" else "http"
    forwarded_proto = ""
    if trusts_forwarded_headers(request):
        client = request.client
        resolved_proto = forwarded_proto_for_client(
            request.headers.getlist("x-forwarded-for"),
            request.headers.getlist("x-forwarded-proto"),
            peer=client.host if client is not None else None,
            trusted_cidrs=settings.trusted_proxy_cidrs,
        )
        if resolved_proto in {"http", "https"}:
            forwarded_proto = resolved_proto
        raw_forwarded_host = _last_forwarded(request, "x-forwarded-host")
        if raw_forwarded_host:
            forwarded = normalize_authority(raw_forwarded_host)
            if forwarded is not None and forwarded in entries:
                scheme = forwarded_proto or request_scheme
                if scheme == "http" and not insecure_dev_defaults_allowed(settings):
                    _warn_plain_http_once()
                return f"{scheme}://{format_authority(*forwarded)}"

    host_header = request.headers.get("host") or request.url.netloc
    parsed_host = normalize_authority(host_header)
    if parsed_host is not None and parsed_host in entries:
        scheme = forwarded_proto or request_scheme
        if scheme == "http" and not insecure_dev_defaults_allowed(settings):
            _warn_plain_http_once()
        return f"{scheme}://{format_authority(*parsed_host)}"

    # 本地开发回落：只有完全没配置对外地址、且是显式 dev 环境、且 Host 是本机/局域网
    # 地址才允许；攻击者域名与云元数据地址在 dev 也不反射。
    if (
        not entries
        and not configured
        and insecure_dev_defaults_allowed(settings)
        and parsed_host is not None
        and _is_local_dev_host(parsed_host[0])
    ):
        return str(request.base_url).rstrip("/")

    if not configured and not entries:
        raise BadRequest(
            "对外地址未配置：请设置 PUBLIC_BASE_URL 或 PUBLIC_ALLOWED_HOSTS 白名单",
            code="public_base.unconfigured",
        )
    raise BadRequest(
        "请求 Host 不在 PUBLIC_ALLOWED_HOSTS 白名单内，拒绝生成对外地址",
        code="public_base.host_not_allowed",
    )


def is_internal_base(url: str) -> bool:
    """base URL 是不是内网/本机地址（回调 URL 发给外部 IM 平台时到不了）。

    `PUBLIC_BASE_URL` 没配时，`public_base()` 在 dev 会回落到 `request.base_url`（反代前
    常见 `http://127.0.0.1:8700` / `http://barb:8700`），白名单模式则返回命中的
    `http://<host>`。这类地址填进飞书后台，回调永远不来，所以配置面必须能把它标出来
    （设计 §10 风险 3）。

    判定不追求全覆盖：回环 / 私网 / 链路本地 IP，`localhost`，以及不含点的单段
    主机名（`barb`、`testserver`）都算内网；真正的公网域名一律不算。
    """
    hostname = (urlsplit(url).hostname or "").strip()
    if not hostname:
        return True
    if hostname.lower() in {"localhost", "::1"}:
        return True
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        return "." not in hostname
    return address.is_private or address.is_loopback or address.is_link_local
