"""可信反向代理判定（`shared/kernel/proxy_trust.py`）与运行期效果。

评审关注点：`TRUST_PROXY_HEADERS=true` 但没有可信代理 CIDR 时，直连客户端自带的
`X-Forwarded-Proto/Host/For` 能否影响 HSTS / 对外地址 / 审计 IP。这里锁定：
只有 TCP 对端命中 `TRUSTED_PROXY_CIDRS` 的请求才采信转发头。
"""
from __future__ import annotations

import httpx
import pytest
from starlette.requests import Request

from app.core.config import settings
from app.shared.kernel.base_url import public_base
from app.shared.kernel.errors import BadRequest
from app.shared.kernel.proxy_trust import (
    forwarded_chain_client,
    forwarded_client_ip,
    forwarded_headers_trusted,
    forwarded_proto_for_client,
    parse_trusted_cidrs,
    peer_is_trusted,
    scope_trusts_forwarded_headers,
    trusts_forwarded_headers,
)

LOOPBACK_CIDRS = "127.0.0.1/32,::1/128"


def _request(peer: str | None, headers: list[tuple[str, str]] | None = None) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "scheme": "http",
            "query_string": b"",
            "root_path": "",
            "headers": [
                (name.lower().encode("latin-1"), value.encode("latin-1"))
                for name, value in (headers or [])
            ],
            "client": (peer, 1234) if peer else None,
            "server": ("testserver", 80),
        }
    )


def test_parse_trusted_cidrs_accepts_masked_entries() -> None:
    networks, invalid = parse_trusted_cidrs("127.0.0.1/32, ::1/128, 10.0.0.0/24; 192.168.1.5/32")
    assert invalid == ()
    assert len(networks) == 4


def test_parse_trusted_cidrs_rejects_host_bits() -> None:
    """`strict=True`：`10.1.1.1/8` 这类主机位非 0 的写法不再被静默放宽成 10.0.0.0/8。"""
    networks, invalid = parse_trusted_cidrs("127.0.0.1,10.1.1.1/8")
    assert invalid == ("10.1.1.1/8",)
    assert len(networks) == 1


def test_parse_trusted_cidrs_reports_invalid_entries() -> None:
    networks, invalid = parse_trusted_cidrs("127.0.0.1/32,not-a-cidr,999.1.1.1/8")
    assert invalid == ("not-a-cidr", "999.1.1.1/8")
    assert len(networks) == 1


def test_parse_trusted_cidrs_empty() -> None:
    assert parse_trusted_cidrs("") == ((), ())
    assert parse_trusted_cidrs(" ; , ") == ((), ())


def test_peer_is_trusted_only_within_configured_cidrs() -> None:
    networks, _ = parse_trusted_cidrs("127.0.0.1/32,10.0.0.0/24,::1/128")
    assert peer_is_trusted("127.0.0.1", networks) is True
    assert peer_is_trusted("10.0.0.7", networks) is True
    assert peer_is_trusted("::1", networks) is True
    assert peer_is_trusted("203.0.113.9", networks) is False
    assert peer_is_trusted("10.0.1.7", networks) is False
    assert peer_is_trusted(None, networks) is False
    assert peer_is_trusted("not-an-ip", networks) is False


def test_forwarded_headers_require_switch_and_trusted_peer() -> None:
    assert (
        forwarded_headers_trusted(
            enabled=False, peer="127.0.0.1", trusted_cidrs=LOOPBACK_CIDRS
        )
        is False
    )
    assert (
        forwarded_headers_trusted(
            enabled=True, peer="127.0.0.1", trusted_cidrs=LOOPBACK_CIDRS
        )
        is True
    )
    assert (
        forwarded_headers_trusted(
            enabled=True, peer="203.0.113.9", trusted_cidrs=LOOPBACK_CIDRS
        )
        is False
    )


def test_request_helper_uses_tcp_peer() -> None:
    trusted = _request("127.0.0.1")
    untrusted = _request("203.0.113.9")
    assert (
        trusts_forwarded_headers(
            trusted, enabled=True, trusted_cidrs=LOOPBACK_CIDRS
        )
        is True
    )
    assert (
        trusts_forwarded_headers(
            untrusted, enabled=True, trusted_cidrs=LOOPBACK_CIDRS
        )
        is False
    )
    assert (
        trusts_forwarded_headers(
            _request(None), enabled=True, trusted_cidrs=LOOPBACK_CIDRS
        )
        is False
    )


def test_scope_helper_uses_scope_client() -> None:
    trusted_scope = {"type": "http", "client": ("127.0.0.1", 1)}
    untrusted_scope = {"type": "http", "client": ("203.0.113.9", 1)}
    missing_scope: dict = {"type": "http"}
    assert (
        scope_trusts_forwarded_headers(
            trusted_scope, enabled=True, trusted_cidrs=LOOPBACK_CIDRS
        )
        is True
    )
    assert (
        scope_trusts_forwarded_headers(
            untrusted_scope, enabled=True, trusted_cidrs=LOOPBACK_CIDRS
        )
        is False
    )
    assert (
        scope_trusts_forwarded_headers(
            missing_scope, enabled=True, trusted_cidrs=LOOPBACK_CIDRS
        )
        is False
    )


def test_public_base_ignores_forwarded_host_from_untrusted_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "app_env", "prod")
    monkeypatch.setattr(settings, "public_base_url", "")
    monkeypatch.setattr(settings, "public_allowed_hosts", "good.example.com")
    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    monkeypatch.setattr(settings, "trusted_proxy_cidrs", LOOPBACK_CIDRS)
    spoofed = [
        ("host", "bad.example.com"),
        ("x-forwarded-host", "good.example.com"),
        ("x-forwarded-proto", "https"),
    ]
    with pytest.raises(BadRequest):
        public_base(_request("203.0.113.9", spoofed))

    monkeypatch.setattr(settings, "public_allowed_hosts", "good.example.com,bad.example.com")
    assert public_base(_request("127.0.0.1", spoofed)) == "https://good.example.com"


async def test_hsts_ignores_forwarded_proto_from_untrusted_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.main import app

    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    monkeypatch.setattr(settings, "trusted_proxy_cidrs", LOOPBACK_CIDRS)

    untrusted = httpx.ASGITransport(app=app, client=("203.0.113.9", 5000))
    async with httpx.AsyncClient(
        transport=untrusted, base_url="http://testserver"
    ) as client:
        response = await client.get(
            "/health", headers={"X-Forwarded-Proto": "https"}
        )
    assert response.status_code == 200
    assert "strict-transport-security" not in response.headers

    trusted = httpx.ASGITransport(app=app, client=("127.0.0.1", 5000))
    async with httpx.AsyncClient(
        transport=trusted, base_url="http://testserver"
    ) as client:
        response = await client.get(
            "/health", headers={"X-Forwarded-Proto": "https"}
        )
    assert response.status_code == 200
    assert (
        response.headers.get("strict-transport-security")
        == "max-age=31536000; includeSubDomains"
    )

# ------------------------------------------------ XFF 链解析（右→左跳过可信代理）


def test_forwarded_client_skips_trusted_proxy_hops() -> None:
    """`6.6.6.6,10.0.0.5` + 10.0.0.5 在可信网段 → 客户端是 6.6.6.6，不是前层代理。"""
    ip, index = forwarded_chain_client(
        "6.6.6.6, 10.0.0.5",
        peer="10.0.0.9",
        trusted_cidrs="10.0.0.0/24",
    )
    assert (ip, index) == ("6.6.6.6", 0)


def test_forwarded_client_two_level_proxy_chain() -> None:
    """client → 10.0.0.5 → 10.0.0.6(对端)；两级代理都在可信网段。"""
    ip, index = forwarded_chain_client(
        "6.6.6.6, 10.0.0.5, 10.0.0.6",
        peer="10.0.0.7",
        trusted_cidrs="10.0.0.0/24",
    )
    assert (ip, index) == ("6.6.6.6", 0)


def test_forwarded_client_all_trusted_falls_back_to_peer() -> None:
    """整条链都可信时没有「客户端」可言，回退 TCP 对端（不把链首当客户端）。"""
    assert forwarded_client_ip(
        "10.0.0.5, 10.0.0.6", peer="10.0.0.7", trusted_cidrs="10.0.0.0/24"
    ) == "10.0.0.7"
    assert forwarded_client_ip(
        None, peer="10.0.0.7", trusted_cidrs="10.0.0.0/24"
    ) == "10.0.0.7"


def test_forwarded_client_without_trusted_match_uses_rightmost() -> None:
    """链路里没有可信地址时，最右是最近一跳看到的客户端。"""
    assert forwarded_client_ip(
        "6.6.6.6, 7.7.7.7", peer="8.8.8.8", trusted_cidrs="10.0.0.0/24"
    ) == "7.7.7.7"


def test_audit_and_rate_limit_share_the_same_client_ip() -> None:
    """审计与限流不再分「最左/最右」，同一个函数同一结果。"""
    from app.shared.audit.context import client_ip, rate_limit_client_ip

    request = _request(
        "10.0.0.9", [("x-forwarded-for", "6.6.6.6, 10.0.0.5")]
    )
    audit = client_ip(
        request, trust_proxy_headers=True, trusted_cidrs="10.0.0.0/24"
    )
    throttle = rate_limit_client_ip(
        request, trust_proxy_headers=True, trusted_cidrs="10.0.0.0/24"
    )
    assert audit == throttle == "6.6.6.6"


def test_untrusted_peer_ignores_forwarded_for() -> None:
    from app.shared.audit.context import client_ip

    request = _request("203.0.113.9", [("x-forwarded-for", "6.6.6.6")])
    assert (
        client_ip(
            request, trust_proxy_headers=False, trusted_cidrs="10.0.0.0/24"
        )
        == "203.0.113.9"
    )


# ------------------------------------------------ XFP 与 XFF 对齐


def test_forwarded_proto_aligns_with_client_position() -> None:
    """XFF `6.6.6.6,10.0.0.5` + XFP `https,http` → 取客户端那一跳的 https。"""
    assert (
        forwarded_proto_for_client(
            "6.6.6.6, 10.0.0.5",
            "https, http",
            peer="10.0.0.9",
            trusted_cidrs="10.0.0.0/24",
        )
        == "https"
    )


def test_forwarded_proto_single_proxy_uses_rightmost() -> None:
    """单层反代没有可信 hop 可跳，退回最右值（行为与旧实现一致）。"""
    assert (
        forwarded_proto_for_client(
            "6.6.6.6",
            "https",
            peer="10.0.0.9",
            trusted_cidrs="10.0.0.0/24",
        )
        == "https"
    )
    assert (
        forwarded_proto_for_client(
            None,
            "http, https",
            peer="10.0.0.9",
            trusted_cidrs="10.0.0.0/24",
        )
        == "https"
    )




# ------------------------------------------------ 运行期 http 对外地址兜底（P2-1）


def test_public_base_rejects_http_in_non_dev(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """可信代理回源走 HTTP / 忘透传 XFP=https 时，非 dev 对外地址直接 400。"""
    monkeypatch.setattr(settings, "app_env", "prod")
    monkeypatch.setattr(settings, "allow_insecure_dev_defaults", False)
    monkeypatch.setattr(settings, "public_base_url", "")
    monkeypatch.setattr(settings, "public_allowed_hosts", "good.example.com")
    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    monkeypatch.setattr(settings, "trusted_proxy_cidrs", "10.0.0.0/24")

    plain = _request(
        "10.0.0.9",
        [
            ("host", "good.example.com"),
            ("x-forwarded-for", "6.6.6.6"),
            ("x-forwarded-proto", "http"),
        ],
    )
    with pytest.raises(BadRequest) as exc:
        public_base(plain)
    assert exc.value.code == "public_base_insecure"

    secure = _request(
        "10.0.0.9",
        [
            ("host", "good.example.com"),
            ("x-forwarded-for", "6.6.6.6"),
            ("x-forwarded-proto", "https"),
        ],
    )
    assert public_base(secure) == "https://good.example.com"


def test_public_base_dev_http_still_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """dev 本地 http 开发不受运行期兜底影响。"""
    monkeypatch.setattr(settings, "app_env", "dev")
    monkeypatch.setattr(settings, "public_base_url", "")
    monkeypatch.setattr(settings, "public_allowed_hosts", "")
    request = _request("127.0.0.1", [("host", "127.0.0.1:8700")])
    assert public_base(request) == "http://127.0.0.1:8700"


# ------------------------------------------------ IPv4-mapped IPv6 / 垃圾段 / 端口


def test_ipv4_mapped_ipv6_matches_ipv4_cidr() -> None:
    """双栈下对端可能是 `::ffff:127.0.0.1`，默认回环 CIDR 必须命中。"""
    assert forwarded_headers_trusted(
        enabled=True,
        peer="::ffff:127.0.0.1",
        trusted_cidrs="127.0.0.1/32,::1/128",
    )
    assert peer_is_trusted(
        "::ffff:10.0.0.5", parse_trusted_cidrs("10.0.0.0/24")[0]
    )


def test_garbage_forwarded_segments_are_skipped() -> None:
    """`unknown` 这类无法解析的段不当客户端：跳过继续往左，找不到就回退对端。"""
    assert forwarded_client_ip(
        "unknown, 6.6.6.6",
        peer="10.0.0.9",
        trusted_cidrs="10.0.0.0/24",
    ) == "6.6.6.6"
    # 可信地址在右、垃圾在左：跳过可信后继续往左，垃圾仍不可用 → 回退对端
    assert forwarded_client_ip(
        "unknown, 10.0.0.5",
        peer="10.0.0.9",
        trusted_cidrs="10.0.0.0/24",
    ) == "10.0.0.9"


def test_forwarded_segment_port_is_stripped() -> None:
    """`IP:port` 剥端口：否则同一客户端每个连接的限流 key 都不同。"""
    assert forwarded_client_ip(
        "6.6.6.6:5678, 10.0.0.5",
        peer="10.0.0.9",
        trusted_cidrs="10.0.0.0/24",
    ) == "6.6.6.6"
    assert forwarded_client_ip(
        "[2001:db8::1]:443, 10.0.0.5",
        peer="10.0.0.9",
        trusted_cidrs="10.0.0.0/24",
    ) == "2001:db8::1"


def test_forwarded_proto_mismatched_length_falls_back_to_rightmost() -> None:
    """客户端多带一段 XFP 时下标对齐会落在伪造值上，改为取最右（代理追加）。"""
    assert forwarded_proto_for_client(
        "6.6.6.6, 10.0.0.5",
        "forged, http, https",
        peer="10.0.0.9",
        trusted_cidrs="10.0.0.0/24",
    ) == "https"
    # 段数一致时仍按客户端下标对齐
    assert forwarded_proto_for_client(
        "6.6.6.6, 10.0.0.5",
        "https, http",
        peer="10.0.0.9",
        trusted_cidrs="10.0.0.0/24",
    ) == "https"
