"""owner 端渠道绑定（S4）：GET/PATCH/DELETE /my/agents/{id}/channels。

与 admin 面共用同一套用例（`channel_bindings.py`），本片只钉住 owner 面的差异：

1. **归属 404**：agent 不是自己的 → 404 `agent.not_owned`；绑定不属于该 agent →
   404（用例层 `_load` 的口径，不确认存在性）。
2. **没有 POST**：owner 的建绑定入口是配对码（S5），按 `external_id` 直接建绑定
   只保留给管理员代配。
3. **只改三项**：`reply_mode` / `notify` / `enabled`；`external_id` 等未知字段 422。
4. **掩码**：列表/身份都只回 `*_masked`，响应带 `Cache-Control: no-store`。
5. **审计**：`actor_type=owner`、`actor_id=用户名`，detail 不含外部 id 明文。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.identity.api.deps import require_user
from app.identity.application.users import UserContext
from app.identity.domain.models import UserAccount
from app.notification.api import channel_agent_routes
from app.notification.application import channel_bindings
from app.notification.application.channel_apps import ResolvedApp
from app.notification.domain.channels import ChannelBinding, ChannelIdentity
from app.shared.kernel.envelope import api_error
from app.shared.kernel.errors import DomainError

AGENT_ID = UUID("6f1f9d0e-0000-4000-8000-000000000001")
OTHER_AGENT = UUID("6f1f9d0e-0000-4000-8000-000000000099")
OWNER_ID = UUID("6f1f9d0e-0000-4000-8000-000000000002")
OTHER_OWNER = UUID("6f1f9d0e-0000-4000-8000-000000000003")
NOW = datetime(2026, 12, 6, 2, 0, tzinfo=UTC)

BASE = f"/api/v1/my/agents/{AGENT_ID}/channels"


def _user(user_id: UUID = OWNER_ID) -> UserContext:
    return UserContext(
        user=UserAccount(
            id=user_id,
            principal_id=user_id,
            username="owner",
            display_name="Owner",
        ),
        principal_id=user_id,
    )


def _resolved(provider: str) -> ResolvedApp:
    return ResolvedApp(
        provider=provider,
        app_id="cli_a1b2c3d4e5f6g7h8",
        secret="supersecretvalue",
        verification_token="vtoken",
        enabled=True,
        source="database",
        missing=(),
    )


def _binding(
    *,
    row_id: int = 1,
    agent_id: UUID = AGENT_ID,
    external_id: str = "ou_1234567890abcdef",
    enabled: bool = True,
    reply_mode: str = "mirror",
    notify: bool = False,
) -> ChannelBinding:
    return ChannelBinding(
        id=row_id,
        owner_user_id=OWNER_ID,
        channel="feishu",
        external_type="user",
        external_id=external_id,
        target_kind="agent",
        target_id=str(agent_id),
        direction="both",
        enabled=enabled,
        reply_mode=reply_mode,
        notify=notify,
        external_name="测试群",
        created_at=NOW,
        updated_at=NOW,
    )


def _identity() -> ChannelIdentity:
    return ChannelIdentity(
        id=1,
        channel="feishu",
        external_user_id="ou_abcdef1234567890",
        user_id=OWNER_ID,
        trusted=True,
        display_name="Owner",
        created_at=NOW,
    )


class FakeRepo:
    """内存仓储：只实现 owner 面会走到的读写方法，记录调用参数。"""

    def __init__(
        self,
        *,
        owner: UUID | None = OWNER_ID,
        bindings: list[ChannelBinding] | None = None,
        identities: list[ChannelIdentity] | None = None,
    ) -> None:
        self.owner = owner
        self.rows = {row.id: row for row in bindings or []}
        self.identities = identities or []
        self.calls: list[tuple[str, Any]] = []

    async def agent_owner(self, agent_id: UUID):
        self.calls.append(("agent_owner", agent_id))
        return self.owner

    async def list_bindings(self, **kwargs):
        self.calls.append(("list_bindings", kwargs))
        return list(self.rows.values())

    async def list_identities(self, **kwargs):
        self.calls.append(("list_identities", kwargs))
        return self.identities

    async def binding(self, binding_id: int):
        self.calls.append(("binding", binding_id))
        return self.rows.get(binding_id)

    async def enabled_external_binding(self, **kwargs):
        self.calls.append(("enabled_external_binding", kwargs))

    async def deactivate_outbound(self, **kwargs):
        self.calls.append(("deactivate_outbound", kwargs))
        return 0

    async def update_binding(self, binding_id: int, **kwargs):
        self.calls.append(("update_binding", {"binding_id": binding_id, **kwargs}))
        row = self.rows.get(binding_id)
        if row is None:
            return None
        updated = _binding(
            row_id=row.id,
            agent_id=UUID(row.target_id),
            external_id=row.external_id,
            enabled=kwargs["enabled"],
            reply_mode=kwargs["reply_mode"],
            notify=kwargs.get("notify", row.notify),
        )
        self.rows[binding_id] = updated
        return updated


@asynccontextmanager
async def _fake_scope():
    yield object()


def _client(monkeypatch: pytest.MonkeyPatch, repo: FakeRepo, user: UserContext) -> TestClient:
    monkeypatch.setattr(channel_bindings, "SqlChannelRepository", lambda session: repo)
    monkeypatch.setattr(channel_agent_routes, "SqlChannelRepository", lambda session: repo)
    monkeypatch.setattr(channel_agent_routes, "session_scope", _fake_scope)

    async def fake_resolve(session, provider, *, config=None):
        return _resolved(provider)

    monkeypatch.setattr(channel_bindings, "resolve", fake_resolve)

    app = FastAPI()
    app.include_router(channel_agent_routes.owner_router)
    app.dependency_overrides[require_user] = lambda: user

    @app.exception_handler(DomainError)
    async def _domain_error(request, exc: DomainError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content=api_error(exc))

    return TestClient(app)


# ---------------- GET：掩码 / 身份 / 归属 ----------------


def test_get_masks_external_ids_and_returns_identities(monkeypatch):
    repo = FakeRepo(bindings=[_binding()], identities=[_identity()])
    client = _client(monkeypatch, repo, _user())

    response = client.get(BASE)

    assert response.status_code == 200
    body = response.json()["data"]
    item = body["bindings"][0]
    assert item["external_id_masked"] == "ou_1…cdef"
    assert "external_id" not in item
    assert body["identities"][0]["external_user_id_masked"] == "ou_a…7890"
    assert body["identities"][0]["trusted"] is True
    assert body["agent_id"] == str(AGENT_ID)
    assert response.headers["cache-control"] == "no-store"
    dumped = response.text
    assert "ou_1234567890abcdef" not in dumped


def test_get_foreign_agent_is_404(monkeypatch):
    repo = FakeRepo(owner=OTHER_OWNER)
    client = _client(monkeypatch, repo, _user())

    response = client.get(BASE)

    assert response.status_code == 404
    assert response.json()["data"]["code"] == "agent.not_owned"
    assert not any(call[0] == "list_bindings" for call in repo.calls)


def test_get_platform_agent_without_owner_is_404(monkeypatch):
    repo = FakeRepo(owner=None)
    client = _client(monkeypatch, repo, _user())

    assert client.get(BASE).status_code == 404


# ---------------- PATCH：只改三项 / 越权 ----------------


def test_patch_updates_reply_mode_and_notify_and_audits(monkeypatch):
    repo = FakeRepo(bindings=[_binding(row_id=3)])
    client = _client(monkeypatch, repo, _user())
    audits: list[Any] = []

    async def fake_audit(session, entry):
        audits.append(entry)

    monkeypatch.setattr(channel_agent_routes, "audit_record", fake_audit)

    response = client.patch(f"{BASE}/bindings/3", json={"reply_mode": "off", "notify": True})

    assert response.status_code == 200
    assert response.json()["data"]["binding"]["reply_mode"] == "off"
    assert response.json()["data"]["binding"]["notify"] is True

    update = next(c[1] for c in repo.calls if c[0] == "update_binding")
    assert update["reply_mode"] == "off"
    assert update["notify"] is True
    assert update["enabled"] is True  # 没传 = 保留旧值

    assert audits[0].actor_type == "owner"
    assert audits[0].actor_id == "owner"
    assert audits[0].action == "channel.binding.update"
    assert "external_id" not in audits[0].detail


def test_patch_rejects_external_id_field(monkeypatch):
    repo = FakeRepo(bindings=[_binding(row_id=3)])
    client = _client(monkeypatch, repo, _user())

    response = client.patch(f"{BASE}/bindings/3", json={"external_id": "oc_should_not_be_accepted"})

    assert response.status_code == 422


def test_patch_foreign_binding_is_404(monkeypatch):
    repo = FakeRepo(bindings=[_binding(row_id=5, agent_id=OTHER_AGENT)])
    client = _client(monkeypatch, repo, _user())

    response = client.patch(f"{BASE}/bindings/5", json={"reply_mode": "off"})

    assert response.status_code == 404
    assert not any(call[0] == "update_binding" for call in repo.calls)


# ---------------- DELETE：软解绑 / 审计 ----------------


def test_delete_soft_disables_and_audits(monkeypatch):
    repo = FakeRepo(bindings=[_binding(row_id=7)])
    client = _client(monkeypatch, repo, _user())
    audits: list[Any] = []

    async def fake_audit(session, entry):
        audits.append(entry)

    monkeypatch.setattr(channel_agent_routes, "audit_record", fake_audit)

    response = client.delete(f"{BASE}/bindings/7")

    assert response.status_code == 200
    assert response.json()["data"]["binding"]["enabled"] is False
    update = next(c[1] for c in repo.calls if c[0] == "update_binding")
    assert update["enabled"] is False
    assert audits[0].action == "channel.unbind"
    assert audits[0].detail["binding_id"] == 7


# ---------------- 没有 POST：owner 不能按 external_id 建绑定 ----------------


def test_owner_has_no_create_route(monkeypatch):
    repo = FakeRepo()
    client = _client(monkeypatch, repo, _user())

    response = client.post(
        f"{BASE}/bindings",
        json={"provider": "feishu", "target_type": "user", "target_id": "ou_1"},
    )

    # owner 面只挂了 GET "" / PATCH|DELETE "/bindings/{id}"，没有建绑定入口：
    # 路径不存在 → 404（405 只在同路径有其它方法时出现）。
    assert response.status_code == 404
