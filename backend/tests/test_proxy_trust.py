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
    forwarded_headers_trusted,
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


def test_parse_trusted_cidrs_accepts_bare_ip_and_subnet() -> None:
    networks, invalid = parse_trusted_cidrs("127.0.0.1, ::1/128, 10.0.0.0/24; 192.168.1.5/32")
    assert invalid == ()
    assert len(networks) == 4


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