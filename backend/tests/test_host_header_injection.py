"""Host 头注入防护（安全扫描 VULN-03）。

对外分发内容（install 文档 / 技能包 / listener 安装脚本与运行包 / connect / bootstrap）
里的地址绝不能由请求方通过 `Host` 或 `X-Forwarded-Host` 任意指定：

- 配了 `PUBLIC_BASE_URL` 就无条件用它，请求头一律忽略；
- 没配时只有命中 `PUBLIC_ALLOWED_HOSTS` 白名单的 Host 才能被采用；
- `TRUST_PROXY_HEADERS=true` 时读 `X-Forwarded-Proto/Host`，但 Host 同样必须命中白名单；
- 非 dev 环境未配置且未命中白名单：请求 400 fail closed（启动期也会拒绝，见 test_auth_config）；
- dev/test 只允许回落到本机 loopback / `testserver`，攻击者域名在任何环境都不反射。
"""

from __future__ import annotations

import io
import json
import zipfile
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from app.core.config import settings
from app.identity.api import user_routes
from app.identity.api.deps import require_agent, require_user
from app.main import app
from tests.identity_fixtures import agent_uuid, principal_uuid, user_uuid

DOMAIN = "https://ashare-arena.cn"
ALLOWED = "arena.example.com"
EVIL = "zzqx-evil.example.com"
EVIL_XFH = "evil.example.com"

# path -> (是否把 base URL 写进响应体)
TEXT_ENDPOINTS: dict[str, bool] = {
    "/api/v1/install.md": True,
    "/api/v1/install/claude-code.md": True,
    "/api/v1/skill.md": False,
    "/api/v1/skill/manifest": False,
    "/api/v1/listener/install.sh": True,
    "/api/v1/listener/install.ps1": True,
}

# zip 端点：解包后检查所有文本条目里有没有攻击者 host / 有没有期望的 base
ZIP_ENDPOINTS = ("/api/v1/skill.zip", "/api/v1/listener/package")


def _patch_setting(monkeypatch: pytest.MonkeyPatch, name: str, value) -> None:
    """改前基线还没有 `public_allowed_hosts` 字段；用 __dict__ 注入让红灯落在断言而不是 setattr 报错。"""
    if name in type(settings).model_fields:
        monkeypatch.setattr(settings, name, value)
    else:
        monkeypatch.setitem(settings.__dict__, name, value)


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "public_base_url", "")
    _patch_setting(monkeypatch, "public_allowed_hosts", "")
    monkeypatch.setattr(settings, "trust_proxy_headers", False)
    monkeypatch.setattr(settings, "app_env", "dev")


def _zip_text(blob: bytes) -> str:
    archive = zipfile.ZipFile(io.BytesIO(blob))
    chunks: list[str] = []
    for name in archive.namelist():
        chunks.append(name)
        chunks.append(archive.read(name).decode("utf-8", "ignore"))
    return "\n".join(chunks)


def _zip_surface_text(blob: bytes) -> str:
    """zip 里面向用户的分发物（README / 安装脚本）；源码注释里本来就会出现 169.254.169.254。"""
    archive = zipfile.ZipFile(io.BytesIO(blob))
    names = archive.namelist()
    picked = [
        name
        for name in names
        if name.endswith(("README.md", "install-listener.sh", "install-listener.ps1"))
    ]
    if not picked:
        picked = names
    return "\n".join(archive.read(name).decode("utf-8", "ignore") for name in picked)


def _assert_response(
    response,
    *,
    expected_base: str | None,
    is_zip: bool = False,
    requires_base: bool = True,
    forbidden: tuple[str, ...] = (),
) -> None:
    if expected_base is not None:
        assert response.status_code == 200, response.text[:300]
        if is_zip:
            assert response.headers["content-type"].startswith("application/zip")
            text = _zip_text(response.content)
            surface = _zip_surface_text(response.content)
        else:
            text = surface = response.text
        if requires_base:
            assert expected_base in text
    else:
        assert response.status_code == 400, response.text[:300]
        text = surface = response.text
    for marker in forbidden:
        assert marker not in surface.lower(), f"响应里出现了攻击者提供的 host: {marker}"


def _all_endpoints(client: TestClient, headers: dict[str, str]):
    for path, requires_base in TEXT_ENDPOINTS.items():
        response = client.get(path, headers=headers)
        yield path, False, requires_base, response
    for path in ZIP_ENDPOINTS:
        response = client.get(path, headers=headers)
        yield path, True, True, response


def _connect_response(client: TestClient, headers: dict[str, str]):
    class _Session:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *exc):
            return False

    async def _owned(session, user, agent_id):
        from app.identity.domain.models import (
            Agent,
            AgentStatus,
            AutoLevel,
            Mandate,
        )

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

    original_session = user_routes.session_scope
    original_owned = user_routes._owned_agent
    user_routes.session_scope = lambda: _Session()
    user_routes._owned_agent = _owned
    app.dependency_overrides[require_user] = lambda: SimpleNamespace(user=SimpleNamespace(id=1))
    try:
        return client.get(f"/api/v1/my/agents/{agent_uuid(7)}/connect", headers=headers)
    finally:
        user_routes.session_scope = original_session
        user_routes._owned_agent = original_owned
        app.dependency_overrides.pop(require_user, None)


def _bootstrap_response(client: TestClient, headers: dict[str, str]):
    identity = SimpleNamespace(agent=SimpleNamespace(id=agent_uuid(7), name="a7"))
    app.dependency_overrides[require_agent] = lambda: identity
    try:
        return client.get("/api/v1/agent/bootstrap", headers=headers)
    finally:
        app.dependency_overrides.pop(require_agent, None)


# -- 1. PUBLIC_BASE_URL 最高优先级，请求头全部忽略 -------------------------------


@pytest.mark.parametrize("trust_proxy", [False, True])
@pytest.mark.parametrize(
    "headers",
    [
        {"Host": EVIL},
        {"Host": "localhost"},
        {"Host": "169.254.169.254"},
        {"Host": EVIL, "X-Forwarded-Host": EVIL_XFH, "X-Forwarded-Proto": "https"},
    ],
)
def test_public_base_url_ignores_request_host(
    monkeypatch: pytest.MonkeyPatch,
    trust_proxy: bool,
    headers: dict[str, str],
) -> None:
    monkeypatch.setattr(settings, "public_base_url", DOMAIN)
    monkeypatch.setattr(settings, "trust_proxy_headers", trust_proxy)
    client = TestClient(app)
    forbidden = (EVIL, EVIL_XFH, "169.254.169.254")

    for path, is_zip, requires_base, response in _all_endpoints(client, headers):
        _assert_response(
            response,
            expected_base=DOMAIN,
            is_zip=is_zip,
            requires_base=requires_base,
            forbidden=forbidden,
        )
        assert path

    connect = _connect_response(client, headers)
    assert connect.status_code == 200, connect.text
    body = connect.json()["data"]
    assert body["base_url"] == DOMAIN
    assert EVIL not in json.dumps(body, ensure_ascii=False)
    assert EVIL_XFH not in json.dumps(body, ensure_ascii=False)

    bootstrap = _bootstrap_response(client, headers)
    assert bootstrap.status_code == 200, bootstrap.text
    data = bootstrap.json()["data"]
    assert data["docs"]["install"].startswith(DOMAIN)
    assert EVIL not in json.dumps(data, ensure_ascii=False)
    assert EVIL_XFH not in json.dumps(data, ensure_ascii=False)


# -- 2. 白名单：命中的 Host 可用，未命中的一律 400 且不反射 ----------------------


@pytest.mark.parametrize("host", [EVIL, "localhost", "169.254.169.254"])
def test_disallowed_host_is_rejected(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_setting(monkeypatch, "public_allowed_hosts", ALLOWED)
    client = TestClient(app)
    for path, is_zip, requires_base, response in _all_endpoints(client, {"Host": host}):
        if path == "/api/v1/skill.md":
            # 不依赖 base 的纯文本文档：200 可以，但不能反射 Host
            assert response.status_code == 200
            assert host not in response.text.lower()
            continue
        _assert_response(
            response,
            expected_base=None,
            is_zip=is_zip,
            requires_base=requires_base,
            forbidden=(host,),
        )


def test_whitelisted_host_is_used_and_normalized(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_setting(monkeypatch, "public_allowed_hosts", " Arena.Example.COM ")
    client = TestClient(app)
    response = client.get("/api/v1/install.md", headers={"Host": ALLOWED})
    assert response.status_code == 200
    assert f"http://{ALLOWED}" in response.text
    assert EVIL not in response.text

    # 默认端口归一化去掉：443/80 都按裸 host 匹配
    for host in (f"{ALLOWED}:443", f"{ALLOWED}:80"):
        response = client.get("/api/v1/install.md", headers={"Host": host})
        assert response.status_code == 200, host
        assert f"http://{ALLOWED}" in response.text

    # 非默认端口不在白名单内（白名单只写了 host）
    response = client.get("/api/v1/install.md", headers={"Host": f"{ALLOWED}:8080"})
    assert response.status_code == 400
    assert "8080" not in response.text


def test_whitelist_with_port_requires_exact_port(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_setting(monkeypatch, "public_allowed_hosts", f"{ALLOWED}:8080")
    client = TestClient(app)
    ok = client.get("/api/v1/install.md", headers={"Host": f"{ALLOWED}:8080"})
    assert ok.status_code == 200
    assert f"http://{ALLOWED}:8080" in ok.text
    # 没带端口的 Host 不匹配带端口白名单
    rejected = client.get("/api/v1/install.md", headers={"Host": ALLOWED})
    assert rejected.status_code == 400


# -- 3. TRUST_PROXY_HEADERS 只采信白名单内的 X-Forwarded-Host -------------------


def test_forwarded_host_must_hit_whitelist_and_trust_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_setting(monkeypatch, "public_allowed_hosts", ALLOWED)
    # 可信代理 CIDR 默认只含回环；TestClient 默认对端是 "testclient"（不是 IP），
    # 会被当作直连客户端、不采信转发头，这里显式模拟本机反代对端。
    client = TestClient(app, client=("127.0.0.1", 50000))
    headers = {"Host": EVIL, "X-Forwarded-Host": EVIL_XFH, "X-Forwarded-Proto": "https"}

    # 关了代理头：不采信 XFH，Host 也不在白名单 → 400
    response = client.get("/api/v1/install.md", headers=headers)
    assert response.status_code == 400
    assert EVIL_XFH not in response.text

    # 开了代理头但 XFH 不在白名单 → 不采信，Host 也不在白名单 → 400
    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    response = client.get("/api/v1/install.md", headers=headers)
    assert response.status_code == 400
    assert EVIL_XFH not in response.text
    assert EVIL not in response.text

    # 开了代理头且 XFH 命中白名单 → 用 XFH，忽略请求 Host
    good = {
        "Host": EVIL,
        "X-Forwarded-Host": ALLOWED,
        "X-Forwarded-Proto": "https",
    }
    response = client.get("/api/v1/install.md", headers=good)
    assert response.status_code == 200
    assert f"https://{ALLOWED}" in response.text
    assert EVIL not in response.text

    # XFH 不白名单但请求 Host 白名单：忽略 XFH，用 Host（scheme 仍可采信代理 proto）
    fallback = {
        "Host": ALLOWED,
        "X-Forwarded-Host": EVIL_XFH,
        "X-Forwarded-Proto": "https",
    }
    response = client.get("/api/v1/install.md", headers=fallback)
    assert response.status_code == 200
    assert f"https://{ALLOWED}" in response.text
    assert EVIL_XFH not in response.text

    # 多段 XFH 只取最左一段；最左不白名单就不采信
    multi = {
        "Host": ALLOWED,
        "X-Forwarded-Host": f"{EVIL_XFH}, {ALLOWED}",
        "X-Forwarded-Proto": "https",
    }
    response = client.get("/api/v1/install.md", headers=multi)
    assert response.status_code == 200
    assert f"https://{ALLOWED}" in response.text
    assert EVIL_XFH not in response.text


# -- 4. dev 只回落到本机 loopback / testserver；非 dev 未配置 fail closed --------


def test_dev_fallback_only_accepts_local_hosts() -> None:
    client = TestClient(app)

    fallback = client.get("/api/v1/install.md")  # TestClient 默认 Host: testserver
    assert fallback.status_code == 200
    assert "http://testserver" in fallback.text

    local = client.get("/api/v1/install.md", headers={"Host": "localhost"})
    assert local.status_code == 200
    assert "http://localhost" in local.text

    # 局域网 IP 是本地开发的常见入口（手机/另一台机器访问），dev 下应放行
    lan = client.get("/api/v1/install.md", headers={"Host": "192.168.1.5:8700"})
    assert lan.status_code == 200, lan.text
    assert "192.168.1.5:8700" in lan.text

    for host in (EVIL, "169.254.169.254"):
        rejected = client.get("/api/v1/install.md", headers={"Host": host})
        assert rejected.status_code == 400, host
        assert host not in rejected.text


def test_invalid_public_base_url_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """dev 下也不能把非法配置反射出去；运行期兜底 400。"""
    for bad in ("https://arena.example.com/$(id)", "arena.example.com", "https://u:p@x"):
        monkeypatch.setattr(settings, "public_base_url", bad)
        response = TestClient(app).get("/api/v1/install.md")
        assert response.status_code == 400, bad
        assert "$(id)" not in response.text


def test_public_base_url_scheme_is_lowercased(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "public_base_url", "HTTPS://Arena.Example.com/")
    response = TestClient(app).get("/api/v1/install.md")
    assert response.status_code == 200
    assert "https://Arena.Example.com" in response.text
    assert "HTTPS://" not in response.text


def test_non_dev_without_configuration_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "app_env", "prod")
    client = TestClient(app)

    for path in ("/api/v1/install.md", "/api/v1/install/claude-code.md", "/api/v1/listener/install.sh"):
        response = client.get(path, headers={"Host": "testserver"})
        assert response.status_code == 400, path
        assert "testserver" not in response.text
        assert "PUBLIC_BASE_URL" in response.text


def test_non_dev_with_whitelist_allows_listed_host_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """allowlist-only 的 https 只能来自可信代理的 `X-Forwarded-Proto`（P2-1）。"""
    monkeypatch.setattr(settings, "app_env", "prod")
    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    monkeypatch.setattr(settings, "trusted_proxy_cidrs", "10.0.0.0/24")
    _patch_setting(monkeypatch, "public_allowed_hosts", ALLOWED)
    client = TestClient(app, client=("10.0.0.9", 5000))

    ok = client.get(
        "/api/v1/install.md",
        headers={"Host": ALLOWED, "X-Forwarded-Proto": "https"},
    )
    assert ok.status_code == 200
    assert f"https://{ALLOWED}" in ok.text

    # CDN/反代回源走 HTTP：对外地址会是 http，直接 400 public_base_insecure
    plain = client.get("/api/v1/install.md", headers={"Host": ALLOWED})
    assert plain.status_code == 400
    assert "public_base_insecure" in plain.text

    rejected = client.get(
        "/api/v1/install.md",
        headers={"Host": EVIL, "X-Forwarded-Proto": "https"},
    )
    assert rejected.status_code == 400
    assert EVIL not in rejected.text


# -- 5. 新端点 /api/v1/listener/package/manifest 也受同一套规则约束 ------------


def test_package_manifest_endpoint_uses_controlled_base(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "public_base_url", DOMAIN)
    client = TestClient(app)
    response = client.get("/api/v1/listener/package/manifest", headers={"Host": EVIL})
    assert response.status_code == 200
    assert EVIL not in response.text

    monkeypatch.setattr(settings, "public_base_url", "")
    _patch_setting(monkeypatch, "public_allowed_hosts", ALLOWED)
    rejected = client.get("/api/v1/listener/package/manifest", headers={"Host": EVIL})
    assert rejected.status_code == 400
    assert EVIL not in rejected.text
    ok = client.get("/api/v1/listener/package/manifest", headers={"Host": ALLOWED})
    assert ok.status_code == 200
    assert ok.headers["cache-control"] == "no-store"
    assert "Host" in ok.headers["vary"]
    package = client.get("/api/v1/listener/package", headers={"Host": ALLOWED})
    assert package.status_code == 200
    assert package.headers["cache-control"] == "no-store"
    assert "Host" in package.headers["vary"]

    # 接入文档 / 技能包也随 Host 变化，同样不能被代理跨 Host 缓存
    for path in ("/api/v1/install.md", "/api/v1/skill.zip", "/api/v1/skill/manifest"):
        response = client.get(path, headers={"Host": ALLOWED})
        assert response.status_code == 200, path
        assert response.headers["cache-control"] == "no-store", path
        assert "Host" in response.headers["vary"], path


# -- 6. 心跳落库的 endpoint 也走受控 base（不再直读 request.base_url） -----------


def test_heartbeat_endpoint_uses_controlled_base(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, str] = {}

    class _Result:
        def scalar_one_or_none(self):
            return None

    class _Session:
        async def execute(self, *args, **kwargs):
            # item 551 心跳会读 agent_model_selection；本用例只验受控 endpoint，空结果即可。
            return _Result()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class _RunHeartbeat:
        def __init__(self, session) -> None:
            self.session = session

        async def touch_runs(self, **kwargs):
            return 0

    async def _fake_heartbeat(repo, **kwargs):
        captured["endpoint"] = kwargs["endpoint"]
        return {}

    monkeypatch.setattr(user_routes, "session_scope", lambda: _Session())
    monkeypatch.setattr(user_routes, "SqlRunHeartbeat", _RunHeartbeat)
    monkeypatch.setattr(user_routes, "heartbeat", _fake_heartbeat)
    identity = SimpleNamespace(agent=SimpleNamespace(id=agent_uuid(7)))
    app.dependency_overrides[require_agent] = lambda: identity
    client = TestClient(app)
    try:
        monkeypatch.setattr(settings, "public_base_url", DOMAIN)
        ok = client.post(
            "/api/v1/agent/heartbeat", headers={"Host": EVIL}, json={"version": "x"}
        )
        assert ok.status_code == 200, ok.text
        assert captured["endpoint"] == DOMAIN

        monkeypatch.setattr(settings, "public_base_url", "")
        _patch_setting(monkeypatch, "public_allowed_hosts", ALLOWED)
        ok = client.post(
            "/api/v1/agent/heartbeat", headers={"Host": ALLOWED}, json={"version": "x"}
        )
        assert ok.status_code == 200, ok.text
        assert captured["endpoint"] == f"http://{ALLOWED}"

        captured.clear()
        rejected = client.post(
            "/api/v1/agent/heartbeat", headers={"Host": EVIL}, json={"version": "x"}
        )
        assert rejected.status_code == 400
        assert EVIL not in rejected.text
        assert "endpoint" not in captured
    finally:
        app.dependency_overrides.pop(require_agent, None)
