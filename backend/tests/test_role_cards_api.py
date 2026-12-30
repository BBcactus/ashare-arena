"""角色模板与角色卡 REST API 单测：模板读取/实例化、角色卡读取与 owner 权限。

不连库：用 dependency_overrides 注入身份，monkeypatch 掉路由内的 session/repo；
`TestClient` 不进入 with 上下文，避免触发会连库的 app lifespan。
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import UUID

from starlette.testclient import TestClient

from app.agent.api import routes as agent_routes
from app.identity.api.deps import require_agent
from app.main import app
from app.strategy.api import routes as strategy_routes
from tests.test_strategy_roles import FakeMandateDefaults, FakeRoleRepository

AGENT_ID = UUID("00000000-0000-0000-0000-000000000011")
OTHER_AGENT_ID = UUID("00000000-0000-0000-0000-000000000012")
USER_ID = UUID("00000000-0000-0000-0000-0000000000aa")

CARD_MD = """# 角色卡

- 模式：self_created
- 声明风格：左侧低吸
- 关注域：情绪冰点与连板修复
- 验证方式：20 日滚动风险调整收益
- 当前主要假设：冰点后首板溢价回升
"""


class FakeMemoryFiles:
    def __init__(self, files: dict[str, str] | None = None) -> None:
        self.files = dict(files or {})

    async def get_memory_file(self, agent_id: UUID, path: str) -> Any | None:
        if agent_id != AGENT_ID:
            return None
        content = self.files.get(path)
        if content is None:
            return None
        return SimpleNamespace(content=content, path=path)


class FakeSession:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


class FakeScope:
    def __init__(self, session: FakeSession) -> None:
        self.session = session

    async def __aenter__(self) -> FakeSession:
        return self.session

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _identity(agent_id: UUID = AGENT_ID, role_name: str = "自创角色") -> Any:
    return SimpleNamespace(
        agent=SimpleNamespace(
            id=agent_id, role=role_name, owner_user_id=USER_ID, principal_id=1
        ),
        user_id=USER_ID,
        auth_user_id=USER_ID,
        api_key_id=None,
        principal=SimpleNamespace(id=1),
    )


def test_role_card_requires_own_agent(monkeypatch: Any) -> None:
    role_repo = FakeRoleRepository([])
    monkeypatch.setattr(
        agent_routes, "session_scope", lambda: FakeScope(FakeSession())
    )
    monkeypatch.setattr(
        agent_routes,
        "SqlAgentRepository",
        lambda _session: FakeMemoryFiles({"ROLE.md": CARD_MD}),
    )
    monkeypatch.setattr(agent_routes, "SqlRoleRepository", lambda _session: role_repo)
    app.dependency_overrides[require_agent] = lambda: _identity()
    try:
        client = TestClient(app)
        ok = client.get(f"/api/v1/agents/{AGENT_ID}/role-card")
        assert ok.status_code == 200, ok.text
        fact = ok.json()["data"]["fact"]
        assert fact["source"] == "workspace"
        assert fact["declared_style"] == "左侧低吸"
        assert fact["evaluation_status"] == "incubating"  # 无评估契约

        denied = client.get(f"/api/v1/agents/{OTHER_AGENT_ID}/role-card")
        assert denied.status_code == 404
        assert denied.json()["data"]["code"] == "agent.not_found"
    finally:
        app.dependency_overrides.pop(require_agent, None)


def test_role_templates_endpoints_list_and_detail() -> None:
    app.dependency_overrides[strategy_routes.current_viewer] = lambda: (
        strategy_routes.Actor(
            actor_type="user",
            actor_id=str(USER_ID),
            agent_id=None,
            user_id=USER_ID,
            is_admin=False,
        )
    )
    try:
        client = TestClient(app)
        listed = client.get("/api/v1/strategy/role-templates")
        assert listed.status_code == 200, listed.text
        data = listed.json()["data"]
        assert data["count"] == 3
        assert [item["key"] for item in data["items"]] == [
            "apprentice",
            "self_created",
            "hybrid",
        ]

        detail = client.get("/api/v1/strategy/role-templates/self_created")
        assert detail.status_code == 200, detail.text
        template = detail.json()["data"]
        assert template["key"] == "self_created"
        assert template["mode"] == "self_created"
        assert "ROLE.md" in template["seed_files"]
        assert template["evaluation_contract"]["style_similarity_enabled"] is False

        missing = client.get("/api/v1/strategy/role-templates/ghost")
        assert missing.status_code == 404
        assert missing.json()["data"]["code"] == "strategy.role_template.not_found"
    finally:
        app.dependency_overrides.pop(strategy_routes.current_viewer, None)


def test_instantiate_template_api_creates_role_with_template_key(monkeypatch: Any) -> None:
    repo = FakeRoleRepository()
    session = FakeSession()
    audits: list[tuple[str, str, dict[str, Any]]] = []

    async def fake_audit(_session: Any, entry: Any) -> None:
        audits.append(
            (entry.action, f"{entry.subject_type}:{entry.subject_id}", dict(entry.detail))
        )

    async def fake_get_session():
        yield session

    monkeypatch.setattr(strategy_routes, "SqlRoleRepository", lambda _session: repo)
    monkeypatch.setattr(
        strategy_routes, "SqlMandateDefaults", lambda _session: FakeMandateDefaults()
    )
    monkeypatch.setattr(strategy_routes, "audit_record", fake_audit)
    app.dependency_overrides[strategy_routes.get_session] = fake_get_session
    app.dependency_overrides[strategy_routes.current_actor] = (
        lambda: strategy_routes.Actor(
            actor_type="user",
            actor_id=str(USER_ID),
            agent_id=None,
            user_id=USER_ID,
            is_admin=False,
        )
    )
    try:
        client = TestClient(app)
        response = client.post(
            "/api/v1/strategy/role-templates/self_created/instantiate",
            json={
                "name": "API 自创角色",
                "role_card": {"declared_style": "左侧低吸"},
            },
        )
        assert response.status_code == 200, response.text
        role = response.json()["data"]["fact"]["role"]
        assert role["name"] == "API 自创角色"
        assert role["template_key"] == "self_created"
        assert role["source"] == "user"
        assert role["evaluation_status"] == "evaluable"
        assert session.commits == 1
        assert audits and audits[0][0] == "strategy.role_template.instantiate"
        assert audits[0][2]["template_key"] == "self_created"

        unknown = client.post(
            "/api/v1/strategy/role-templates/ghost/instantiate",
            json={"name": "幽灵"},
        )
        assert unknown.status_code == 404
        assert unknown.json()["data"]["code"] == "strategy.role_template.not_found"
    finally:
        app.dependency_overrides.pop(strategy_routes.current_actor, None)
        app.dependency_overrides.pop(strategy_routes.get_session, None)
