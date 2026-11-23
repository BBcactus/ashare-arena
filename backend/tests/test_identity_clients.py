"""接入客户端清单：每个客户端拿自己的 MCP 配置，key 直接填进 header。

这里只测纯函数，不打数据库；路由层的 `_owned_agent` 归属校验由现有
`tests/test_user_auth.py` 覆盖。
"""

from __future__ import annotations

import pytest

from app.identity.application.clients import (
    CLIENTS,
    client_mcp_config,
    client_meta,
    client_payload,
)
from app.shared.kernel.errors import InvalidArgument


def _server(config: dict[str, object]) -> dict[str, object]:
    servers = config.get("mcpServers") or config.get("mcp_servers") or config.get("mcp")
    assert isinstance(servers, dict)
    value = next(iter(servers.values()))
    assert isinstance(value, dict)
    return value


def test_required_clients_exist() -> None:
    slugs = {client.slug for client in CLIENTS}
    assert {"claude-code", "cursor", "cline", "mcp-json"} <= slugs


def test_apikey_is_rendered_into_each_client_config() -> None:
    for slug in ("claude-code", "cursor", "cline", "mcp-json"):
        config = client_mcp_config(
            client_meta(slug), "http://127.0.0.1:8700", apikey="zt_test_key"
        )
        server = _server(config)
        headers = server.get("headers") or server.get("http_headers")
        assert isinstance(headers, dict), slug
        assert headers["Authorization"] == "Bearer zt_test_key"


def test_cursor_and_cline_and_generic_have_distinct_shapes() -> None:
    base = "http://127.0.0.1:8700"
    cursor = _server(client_mcp_config(client_meta("cursor"), base, apikey="k"))
    cline = _server(client_mcp_config(client_meta("cline"), base, apikey="k"))
    generic = _server(client_mcp_config(client_meta("mcp-json"), base, apikey="k"))

    assert cursor["url"] == f"{base}/mcp"
    assert "type" not in cursor
    assert cline["type"] == "streamableHttp"
    assert generic["type"] == "http"


def test_listener_clients_report_supported() -> None:
    assert client_meta("claude-code").listener_supported is True
    assert client_meta("cursor").listener_supported is False


def test_client_payload_carries_config_and_placeholders() -> None:
    payload = client_payload(
        client_meta("cursor"),
        "http://127.0.0.1:8700",
        server_name="ashare-arena-小打板",
    )
    assert payload["slug"] == "cursor"
    assert payload["listener_supported"] is False
    headers = _server(payload["mcp_config"])["headers"]
    assert isinstance(headers, dict)
    assert headers["Authorization"] == "Bearer <apikey>"


def test_unknown_client_is_rejected() -> None:
    with pytest.raises(InvalidArgument) as excinfo:
        client_meta("unknown-client")
    assert excinfo.value.code == "agent.client.unknown"
