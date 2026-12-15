"""对外 base URL：`PUBLIC_BASE_URL` / 代理头 / 请求三档优先级。

给外部看的地址（install.md、MCP 模板、connect、skill.zip）必须都从这里取；
否则反代后拼出来的是 http + 内网端口，agent 在别的机器上直接连不上。
"""

from __future__ import annotations

import io
import json
import zipfile
from types import SimpleNamespace

import pytest
from fastapi import Request
from starlette.testclient import TestClient

from app.core.config import settings
from app.identity.api import user_routes
from app.identity.api.deps import require_user
from app.identity.application.onboarding import connect_info
from app.identity.domain.models import (
    Agent,
    AgentStatus,
    AutoLevel,
    Mandate,
)
from app.main import app
from app.shared.kernel.base_url import public_base
from tests.identity_fixtures import agent_uuid, principal_uuid, user_uuid

DOMAIN = "https://ashare-arena.cn"


def _request(headers: dict[str, str] | None = None, scheme: str = "http") -> Request:
    raw = [(key.lower().encode(), value.encode()) for key, value in (headers or {}).items()]
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": scheme,
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 1234),
            "headers": raw,
        }
    )


def _agent() -> Agent:
    return Agent(
        id=agent_uuid(7),
        principal_id=principal_uuid(107),
        name="a7",
        role="稳健打板手",
        mandate=Mandate(
            max_position_pct=0.2,  # type: ignore[arg-type]
            max_gross_pct=1.0,  # type: ignore[arg-type]
            max_daily_loss_pct=0.03,  # type: ignore[arg-type]
            max_trades_per_day=5,
        ),
        status=AgentStatus.ACTIVE,
        auto_level=AutoLevel.L2,
        autoexec_enabled=False,
        memory_namespace="agent.a7",
        owner_user_id=user_uuid(1),
    )


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "public_base_url", "")
    monkeypatch.setattr(settings, "public_allowed_hosts", "")
    monkeypatch.setattr(settings, "trust_proxy_headers", False)
    monkeypatch.setattr(settings, "app_env", "dev")


# -- 优先级 ---------------------------------------------------------------------


def test_public_base_url_wins_and_trailing_slash_is_trimmed(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "public_base_url", DOMAIN + "/")

    assert public_base(_request()) == DOMAIN


def test_falls_back_to_request_without_public_base():
    assert public_base(_request()) == "http://testserver"


def test_forwarded_headers_are_used_when_trusted(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    monkeypatch.setattr(settings, "public_allowed_hosts", "ashare-arena.cn")
    request = _request({"x-forwarded-proto": "https", "x-forwarded-host": "ashare-arena.cn"})

    assert public_base(request) == DOMAIN


def test_forwarded_headers_without_host_fall_back_to_request(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "trust_proxy_headers", True)

    assert public_base(_request({"x-forwarded-proto": "https"})) == "http://testserver"


# -- 端到端：所有对外文本都跟着域名走 ---------------------------------------------


def test_install_docs_use_the_public_domain(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "public_base_url", DOMAIN)
    client = TestClient(app)

    for path in ("/api/v1/install.md", "/api/v1/install/claude-code.md"):
        text = client.get(path).text
        assert "127.0.0.1" not in text
        assert "localhost" not in text
        assert DOMAIN in text


def test_connect_payload_uses_the_public_domain(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "public_base_url", DOMAIN)

    class _Session:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *exc):
            return False

    async def _owned(session, user, agent_id):
        return _agent()

    monkeypatch.setattr(user_routes, "session_scope", lambda: _Session())
    monkeypatch.setattr(user_routes, "_owned_agent", _owned)
    app.dependency_overrides[require_user] = lambda: SimpleNamespace(user=SimpleNamespace(id=1))
    try:
        response = TestClient(app).get(f"/api/v1/my/agents/{agent_uuid(7)}/connect")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["base_url"] == DOMAIN
    for url in data["urls"].values():
        if isinstance(url, str):
            assert url.startswith(DOMAIN)
    assert "127.0.0.1" not in json.dumps(data, ensure_ascii=False)
    server = next(iter(data["mcp_configs"]["claude"]["mcpServers"].values()))
    assert server["url"] == f"{DOMAIN}/mcp"


def test_skill_package_addresses_follow_the_public_domain(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "public_base_url", DOMAIN)
    client = TestClient(app)

    skill_md = client.get("/api/v1/skill.md")
    assert skill_md.status_code == 200
    assert "/api/v1/skill.zip" in skill_md.text

    archive = zipfile.ZipFile(io.BytesIO(client.get("/api/v1/skill.zip").content))
    for name in ("scripts/install-listener.ps1", "scripts/install-listener.sh"):
        script = archive.read(f"ashare-arena/{name}").decode("utf-8")
        assert DOMAIN in script
        assert "127.0.0.1" not in script


def test_allowed_hosts_whitelist_normalizes_and_matches(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "public_allowed_hosts", " Arena.Example.com , 10.0.0.5:8080 ")
    assert public_base(_request({"host": "arena.example.com"})) == "http://arena.example.com"
    # 默认端口剥离后仍匹配裸 host 白名单
    assert public_base(_request({"host": "arena.example.com:443"})) == "http://arena.example.com"
    assert public_base(_request({"host": "10.0.0.5:8080"})) == "http://10.0.0.5:8080"


def test_request_host_is_never_reflected_without_allowlist(monkeypatch: pytest.MonkeyPatch):
    from app.shared.kernel.errors import BadRequest

    for host in ("zzqx-evil.example.com", "169.254.169.254"):
        with pytest.raises(BadRequest) as excinfo:
            public_base(_request({"host": host}))
        assert host not in excinfo.value.message


def test_connect_info_keeps_the_given_base():
    """connect 的拼装层：base 给什么就用什么（不在这里二次推导地址）。"""
    info = connect_info(_agent(), DOMAIN + "/")

    assert info["base_url"] == DOMAIN
    assert info["urls"]["skill_zip"] == f"{DOMAIN}/api/v1/skill.zip"
