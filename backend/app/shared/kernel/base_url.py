"""对外可达的 base URL：所有要给外部看的 URL 都从这里取。

为什么需要一层：反代后 `request.base_url` 的 scheme 往往是 http、host 是内网地址，
拼出来的 `install.md` / MCP 模板 / 技能包里的地址在别的机器上连不上；同时请求 `Host`
是客户端可控的（Host 头注入），**绝不能无脑反射进对外分发内容**。

优先级：
1. `PUBLIC_BASE_URL`（生产必配，最可靠；配了就无条件用它，忽略 Host / 代理头）；
2. `TRUST_PROXY_HEADERS=true` 时读 `X-Forwarded-Proto` / `X-Forwarded-Host`，
   但 Host 必须命中 `PUBLIC_ALLOWED_HOSTS` 白名单，否则不采信；
3. 请求 `Host` 也必须命中 `PUBLIC_ALLOWED_HOSTS` 白名单才会被采用；
4. dev/test 环境且未配置 `PUBLIC_BASE_URL` / 白名单时，只允许本机 loopback /
   `testserver` 回落 `request.base_url` 以便本地开发；
5. 其余情况 fail closed（抛 400，不反射任何请求方提供的 Host）。

非 dev 环境若既没有 `PUBLIC_BASE_URL` 也没有 `PUBLIC_ALLOWED_HOSTS`，启动期
`core/auth_config.py` 会直接拒绝启动；这里的 400 是运行期兜底。
"""
from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

from fastapi import Request

from app.core.auth_config import is_dev_env
from app.core.config import settings
from app.shared.kernel.errors import BadRequest

__all__ = ["is_internal_base", "public_base"]

_HOST_LABEL_RE = re.compile(r"^[a-z0-9-]{1,63}$")
_FORBIDDEN_AUTHORITY_CHARS = set("/\\@?#,'\"`;%")
_LOCAL_DEV_HOSTS = {"testserver", "test", "localhost"}


def _normalize_authority(value: str) -> tuple[str, int | None] | None:
    """把 `host` / `host:port` / `[v6]:port` 归一化成 `(小写 host, port)`。

    默认端口 80 / 443 归一化为 None（去默认端口）；任何带空白/控制字符、
    userinfo（`@`）、路径/查询/引号等 host 注入载荷的输入一律返回 None。
    """
    text = (value or "").strip().lower()
    if not text or len(text) > 300:
        return None
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return None
    if any(ch in _FORBIDDEN_AUTHORITY_CHARS for ch in text):
        return None
    try:
        parsed = urlsplit(f"//{text}")
    except ValueError:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if parsed.path or parsed.query or parsed.fragment:
        return None
    hostname = (parsed.hostname or "").rstrip(".")
    if not hostname:
        return None
    if ":" in hostname:
        try:
            ipaddress.IPv6Address(hostname)
        except ValueError:
            return None
    else:
        if len(hostname) > 253:
            return None
        labels = hostname.split(".")
        if any(
            not _HOST_LABEL_RE.match(label)
            or label.startswith("-")
            or label.endswith("-")
            for label in labels
        ):
            return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    if port in (80, 443):
        port = None
    return hostname, port


def _format_authority(host: str, port: int | None) -> str:
    shown = f"[{host}]" if ":" in host else host
    return f"{shown}:{port}" if port is not None else shown


def _allowed_host_entries() -> set[tuple[str, int | None]]:
    """解析 `PUBLIC_ALLOWED_HOSTS`（逗号或分号分隔）；非法项直接忽略。"""
    entries: set[tuple[str, int | None]] = set()
    for part in (settings.public_allowed_hosts or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        normalized = _normalize_authority(part)
        if normalized is not None:
            entries.add(normalized)
    return entries


def _first_forwarded(request: Request, name: str) -> str:
    """代理可能追加多段（`a, b`），最左一段是客户端看到的原始值。"""
    return request.headers.get(name, "").split(",")[0].strip()


def _is_local_dev_host(host: str) -> bool:
    if host in _LOCAL_DEV_HOSTS or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def public_base(request: Request) -> str:
    configured = settings.public_base_url.strip()
    if configured:
        return configured.rstrip("/")

    entries = _allowed_host_entries()
    request_scheme = "https" if request.url.scheme == "https" else "http"
    forwarded_proto = ""
    if settings.trust_proxy_headers:
        raw_proto = _first_forwarded(request, "x-forwarded-proto").lower()
        if raw_proto in {"http", "https"}:
            forwarded_proto = raw_proto
        raw_forwarded_host = _first_forwarded(request, "x-forwarded-host")
        if raw_forwarded_host:
            forwarded = _normalize_authority(raw_forwarded_host)
            if forwarded is not None and forwarded in entries:
                return (
                    f"{forwarded_proto or request_scheme}://"
                    f"{_format_authority(*forwarded)}"
                )

    host_header = request.headers.get("host") or request.url.netloc
    parsed_host = _normalize_authority(host_header)
    if parsed_host is not None and parsed_host in entries:
        scheme = forwarded_proto or request_scheme
        return f"{scheme}://{_format_authority(*parsed_host)}"

    # 本地开发回落：只有完全没配置对外地址、且是显式 dev 环境、且 Host 是本机地址
    # （loopback / testserver）才允许；攻击者域名在 dev 也不反射。
    if (
        not entries
        and not configured
        and is_dev_env(settings.app_env)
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

    `PUBLIC_BASE_URL` 没配时 `public_base()` 会回落到 `request.base_url`，反代前
    常见结果就是 `http://127.0.0.1:8700` 或 `http://barb:8700`。这类地址填进飞书
    后台，回调永远不来，所以配置面必须能把它标出来（设计 §10 风险 3）。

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
