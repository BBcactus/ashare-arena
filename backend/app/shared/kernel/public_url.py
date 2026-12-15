"""对外地址配置的纯解析/校验（启动期与请求期共用同一套规则）。

`core/auth_config.py` 在非 dev 启动时校验 `PUBLIC_BASE_URL` / `PUBLIC_ALLOWED_HOSTS`，
`shared/kernel/base_url.py` 在请求期用白名单和配置拼对外地址。两边如果各写一份解析，
启动检查可能放过一个「白名单全是非法项」的配置，服务能起来但所有分发端点都 400。
这里把规则收在一处，两处只调用，不复制。

只放纯函数：不读 settings，不依赖 FastAPI，domain/API 层都能安全引用。
"""
from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

_HOST_LABEL_RE = re.compile(r"^[a-z0-9-]{1,63}$")
_FORBIDDEN_AUTHORITY_CHARS = set("/\\@?#,'\"`;%$&|<>()")
_SUPPORTED_SCHEMES = {"http", "https"}
#: 各 scheme 的默认端口：只在该 scheme 下剥离，不能把 `http://h:443` 误砍成 `:80`。
_SCHEME_DEFAULT_PORTS = {"http": 80, "https": 443}
_MAX_AUTHORITY_LENGTH = 300
_MAX_VERSION_LENGTH = 24
_MAX_BASE_URL_LENGTH = 2048
_SAFE_PATH_RE = re.compile(r"^/[A-Za-z0-9._~/-]*$")

__all__ = [
    "canonical_base_url",
    "canonical_public_base_url",
    "format_authority",
    "normalize_authority",
    "public_base_url_problem",
    "split_allowed_hosts",
]


def normalize_authority(value: str) -> tuple[str, int | None] | None:
    """把 `host` / `host:port` / `[v6]:port` 归一化成 `(小写 host, port)`。

    默认端口 80 / 443 归一化为 None（去默认端口）；任何带空白/控制字符、
    userinfo（`@`）、路径/查询/引号等 host 注入载荷的输入一律返回 None。
    """
    text = (value or "").strip().lower()
    if not text or len(text) > _MAX_AUTHORITY_LENGTH:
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


def format_authority(host: str, port: int | None) -> str:
    shown = f"[{host}]" if ":" in host else host
    return f"{shown}:{port}" if port is not None else shown


def split_allowed_hosts(value: str) -> tuple[set[tuple[str, int | None]], list[str]]:
    """解析 `PUBLIC_ALLOWED_HOSTS`，返回（合法项集合, 非法原文列表）。

    逗号或分号分隔；空白项忽略。调用方决定非法项怎么处理：请求期忽略非法项，
    非 dev 启动期据此拒绝启动（避免「全写错但服务照起」）。
    """
    valid: set[tuple[str, int | None]] = set()
    invalid: list[str] = []
    for part in (value or "").replace(";", ",").split(","):
        raw = part.strip()
        if not raw:
            continue
        normalized = normalize_authority(raw)
        if normalized is None:
            invalid.append(raw)
            continue
        valid.add(normalized)
    return valid, invalid


def public_base_url_problem(value: str) -> str | None:
    """`PUBLIC_BASE_URL` 形态校验；返回问题描述，None 表示合法。

    比 `urlsplit` 更严：拒绝配置文件里混进来的空白/控制字符、引号/反斜杠/`$` 等
    shell 元字符（这个值会被原样渲染进 install.sh / install.ps1），以及 userinfo、
    查询串、片段和路径穿越。脚本侧用的是同一套边界。
    """
    raw = value
    if not raw or not raw.strip():
        return "PUBLIC_BASE_URL 不能为空"
    if raw != raw.strip():
        return "PUBLIC_BASE_URL 不能以空白开头或结尾"
    if len(raw) > _MAX_BASE_URL_LENGTH:
        return f"PUBLIC_BASE_URL 过长（> {_MAX_BASE_URL_LENGTH} 字符）"
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return "PUBLIC_BASE_URL 不能包含空白或控制字符"
    if any(ch in raw for ch in "\"'`\\"):
        return "PUBLIC_BASE_URL 不能包含引号或反斜杠"
    if ".." in raw:
        return "PUBLIC_BASE_URL 不能包含路径穿越 .."
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return "PUBLIC_BASE_URL 无法解析"
    if parsed.scheme.lower() not in _SUPPORTED_SCHEMES:
        return "PUBLIC_BASE_URL 必须以 http:// 或 https:// 开头"
    if not parsed.hostname:
        return "PUBLIC_BASE_URL 缺少主机名"
    if parsed.username is not None or parsed.password is not None:
        return "PUBLIC_BASE_URL 不能包含 userinfo"
    if parsed.query or parsed.fragment:
        return "PUBLIC_BASE_URL 不能包含查询串或片段"
    if normalize_authority(parsed.netloc) is None:
        return "PUBLIC_BASE_URL 主机名或端口非法"
    if parsed.path and parsed.path != "/":
        if any(seg == ".." for seg in parsed.path.split("/")):
            return "PUBLIC_BASE_URL 不能包含路径穿越 .."
        if not _SAFE_PATH_RE.fullmatch(parsed.path):
            return "PUBLIC_BASE_URL 路径包含非法字符"
    return None


def canonical_public_base_url(value: str) -> str:
    """把已通过校验的配置归一成稳定形式：scheme 小写、去尾部 `/`。

    `HTTP://Host` 与 `http://Host/` 必须落到同一个字符串——否则 `--require-https`
    之类的字符串判断会被大小写绕过，下游拼出来的地址也会一会有斜杠一会没有。
    """
    raw = value.strip().rstrip("/")
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return raw
    scheme = parsed.scheme.lower()
    if not scheme or not raw.lower().startswith(scheme + "://"):
        return raw
    return scheme + raw[len(scheme) :]


def canonical_base_url(value: str) -> str:
    """缓存/比较用的稳定 base：scheme 与 host 小写、去**该 scheme 的**默认端口、去 query 与尾斜杠。

    `PUBLIC_BASE_URL` 已由 `canonical_public_base_url` 归一过大小写 scheme，但
    dev 回落走的是 `request.base_url`；同一台服务可能收到 `HTTP://Host:80/` 与
    `http://host` 两种写法。下载包按 base_url 缓存时，这些写法必须落到同一个 key，
    否则请求方换一下 Host 大小写就能多占一个缓存槽（无界 Host 变体撑爆缓存的入口）。

    默认端口只在**与该 scheme 匹配**时才剥离：http 只砍 80、https 只砍 443。
    `http://h:443` / `https://h:80` 是合法的非默认监听，包内地址必须保留端口，
    缓存键也不能把语义不同的两个 base 合成一个。

    非法/无法解析的输入原样返回（只做尾斜杠裁剪）——它不会进入分发链路
    （`public_base` 已经 fail closed），这里不抛异常，避免缓存层替校验层做判断。
    """
    raw = (value or "").strip().rstrip("/")
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return raw
    scheme = parsed.scheme.lower()
    authority = normalize_authority(parsed.netloc)
    if scheme not in _SUPPORTED_SCHEMES or authority is None:
        return raw
    try:
        port = parsed.port
    except ValueError:
        return raw
    if port == _SCHEME_DEFAULT_PORTS[scheme]:
        port = None
    path = parsed.path.rstrip("/")
    return f"{scheme}://{format_authority(authority[0], port)}{path}"


def is_valid_version(value: str) -> bool:
    """运行包版本号：只允许 `1.2.3` 这种三段数字，长度有上限。"""
    text = (value or "").strip()
    if not text or len(text) > _MAX_VERSION_LENGTH:
        return False
    parts = text.split(".")
    return len(parts) == 3 and all(part.isdigit() and 1 <= len(part) <= 4 for part in parts)