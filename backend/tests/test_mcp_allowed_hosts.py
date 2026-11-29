"""远程 MCP 的 Host 白名单：部署地址默认放行，未列入的 Host 仍被 421 拒绝。

根因（2026-11-29）：`mcp_http.py` 调 `streamable_http_app()` 时没传
`transport_security`，MCP SDK 在 host 默认 `127.0.0.1` 时自动开启 DNS-rebinding
防护，白名单只剩 `127.0.0.1:* / localhost:* / [::1]:*`——这些模式都**必须带端口**，
而 nginx `proxy_set_header Host $host` 会把端口剥掉，于是远端 Host 一律 421。
"""
from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.testclient import TestClient

from app.agent.api import mcp_http
from app.core.config import Settings

INIT_REQUEST = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-03-26", "capabilities": {}},
}
HEADERS = {
    "content-type": "application/json",
    "accept": "application/json, text/event-stream",
}


def _mounted_mcp_app(transport_security: TransportSecuritySettings) -> FastAPI:
    """按 `app.main` 的挂法复现 `/mcp`：认证层不参与，只看传输层 Host 防护。"""
    sub = mcp_http.build_streamable_app(
        MCPServer("host-whitelist-test"), transport_security=transport_security
    )
    app = FastAPI(lifespan=lambda _: sub.router.lifespan_context(_))
    app.add_middleware(mcp_http.McpPathMiddleware)
    app.mount("/mcp", sub)
    return app


def _post(transport_security: TransportSecuritySettings, host: str):
    with TestClient(_mounted_mcp_app(transport_security)) as client:
        return client.post(
            "/mcp",
            content=json.dumps(INIT_REQUEST),
            headers={**HEADERS, "host": host},
        )


def _security_for_deployment() -> TransportSecuritySettings:
    """模拟服务器部署：不设 ARENA_MCP_ALLOWED_HOSTS，`INTERNAL_BASE_URL` 指向部署地址。"""
    return mcp_http.build_transport_security(
        allowed_hosts="", internal_base_url="http://172.16.84.137"
    )


@pytest.mark.parametrize("host", ["172.16.84.137", "172.16.84.137:80", "172.16.84.137:8000"])
def test_deployment_host_is_allowed_with_and_without_port(host: str) -> None:
    """nginx `Host $host` 会剥端口：裸名与带端口两种形式都必须放行。"""
    response = _post(_security_for_deployment(), host)

    assert response.status_code != 421, response.text


def test_unknown_host_is_still_rejected() -> None:
    response = _post(_security_for_deployment(), "evil.example.com")

    assert response.status_code == 421


def test_loopback_bare_and_ports_are_allowed() -> None:
    security = _security_for_deployment()

    for host in ("localhost", "localhost:8000", "127.0.0.1", "127.0.0.1:80", "[::1]:8000"):
        response = _post(security, host)
        assert response.status_code != 421, f"{host}: {response.text}"


def test_env_hosts_expand_ports_and_merge_defaults() -> None:
    hosts = mcp_http.allowed_host_entries(
        " 203.0.113.9:8443 , a.example.com ,, ",
        "https://ashare-arena.cn",
    )

    # 带端口的环境变量按原样精确放行，不再补通配
    assert "203.0.113.9:8443" in hosts
    assert "203.0.113.9:8443:*" not in hosts
    # 裸域名同时覆盖无端口与任意端口
    assert "a.example.com" in hosts
    assert "a.example.com:*" in hosts
    # INTERNAL_BASE_URL 自动推导
    assert "ashare-arena.cn" in hosts
    assert "ashare-arena.cn:*" in hosts
    # 默认回环没有被环境变量替换掉
    assert "localhost" in hosts
    assert "127.0.0.1:*" in hosts
    # 空白项被丢掉
    assert "" not in hosts
    # 去重
    assert len(hosts) == len(set(hosts))


def test_settings_read_env_var_arena_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARENA_MCP_ALLOWED_HOSTS", " 172.16.84.137 , arena.example.com:8443 ")

    configured = Settings(_env_file=None)

    assert configured.mcp_allowed_hosts == " 172.16.84.137 , arena.example.com:8443 "


def test_transport_security_stays_enabled_and_origins_follow_hosts() -> None:
    security = mcp_http.build_transport_security(
        allowed_hosts="a.example.com:8443",
        internal_base_url="https://ashare-arena.cn",
    )

    assert security.enable_dns_rebinding_protection is True
    assert "a.example.com:8443" in security.allowed_hosts
    assert "https://a.example.com:8443" in security.allowed_origins
    assert "https://ashare-arena.cn" in security.allowed_origins


def test_both_mounts_share_one_transport_security() -> None:
    """`/mcp` 与 `/mcp/account` 必须用同一个 TransportSecuritySettings 实例。"""

    def _security_of(mounted: object) -> TransportSecuritySettings:
        return mounted.routes[0].endpoint.session_manager.security_settings

    assert _security_of(mcp_http.mcp_asgi) is mcp_http.TRANSPORT_SECURITY
    assert _security_of(mcp_http.account_asgi) is mcp_http.TRANSPORT_SECURITY
    assert mcp_http.TRANSPORT_SECURITY.enable_dns_rebinding_protection is True
