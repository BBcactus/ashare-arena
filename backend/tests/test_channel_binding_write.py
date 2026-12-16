"""渠道绑定写面（S3）：GET/POST/PATCH/DELETE /admin/agents/{id}/channels。

不连库：用例层用内存仓储 + 假 resolver，端点层用假 `session_scope`。钉住的口径：

1. **写前校验**：provider 未知 422、reply_mode/target_type 非法 422、target_id 空 422、
   provider 凭据没配 → 409（`channel.provider_unconfigured`）。
2. **多 IM 单选**：启用新绑定时先把该 agent 其它启用出站绑定休眠（开新关旧）；
   同一外部会话已启用绑定 → 409，不静默劫持。
3. **群方向按 provider 能力**：企微自建应用没有 room_inbound，群绑定只能 outbound。
4. **外部 id 掩码**：列表/详情只回 `external_id_masked`，审计 detail 不含外部 id。
5. **越权 404**：别的 agent 的 binding_id 一律 404，不确认存在性。
6. **权限**：读 `notification:notification:read`、写 `notification:notification:write`。
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.core.config import settings
from app.identity.api import admin_deps
from app.identity.domain.admin import AdminPrincipal, AdminRole, AdminStatus, AdminUser
from app.notification.api import channel_agent_routes
from app.notification.application import channel_bindings
from app.notification.application.channel_apps import ResolvedApp
from app.notification.domain.channels import (
    ChannelBinding,
    ChannelBindingConflict,
    ChannelProviderUnconfigured,
)
from app.shared.kernel.envelope import api_error
from app.shared.kernel.errors import DomainError, InvalidArgument, NotFound

AGENT_ID = UUID("6f1f9d0e-0000-4000-8000-000000000001")
OTHER_AGENT = UUID("6f1f9d0e-0000-4000-8000-000000000099")
OWNER_ID = UUID("6f1f9d0e-0000-4000-8000-000000000002")
ADMIN_ID = "6f1f9d0e-0000-4000-8000-0000000000aa"
NOW = datetime(2026, 12, 6, 2, 0, tzinfo=UTC)


def _principal(role_name: str, permissions: tuple[str, ...]) -> AdminPrincipal:
    user = AdminUser(
        id=ADMIN_ID,
        username=role_name,
        display_name=None,
        role=role_name,
        status=AdminStatus.ACTIVE,
        failed_attempts=0,
        locked_until=None,
        must_change_password=False,
        last_login_at=None,
        password_hash="x",
    )
    return AdminPrincipal(
        user=user,
        role=AdminRole(role_name, None, permissions),
        session_id="s-1",
        permissions=permissions,
    )


@asynccontextmanager
async def _fake_scope():
    yield object()


def _resolved(provider: str, *, configured: bool = True) -> ResolvedApp:
    return ResolvedApp(
        provider=provider,
        app_id="cli_a1b2c3d4e5f6g7h8",
        secret="supersecretvalue",
        verification_token="vtoken",
        enabled=True,
        source="env",
        missing=() if configured else ("app_id", "app_secret"),
    )


def _binding(
    *,
    row_id: int = 1,
    agent_id: UUID = AGENT_ID,
    channel: str = "feishu",
    external_type: str = "user",
    external_id: str = "ou_1234567890abcdef",
    enabled: bool = True,
    reply_mode: str = "mirror",
    direction: str = "both",
    external_name: str | None = "测试群",
) -> ChannelBinding:
    return ChannelBinding(
        id=row_id,
        owner_user_id=OWNER_ID,
        channel=channel,
        external_type=external_type,
        external_id=external_id,
        target_kind="agent",
        target_id=str(agent_id),
        direction=direction,
        enabled=enabled,
        reply_mode=reply_mode,
        notify=False,
        external_name=external_name,
        created_at=NOW,
        updated_at=NOW,
    )


class FakeRepo:
    """内存仓储：只实现 S3 用到的读写方法，记录调用参数。"""

    def __init__(
        self,
        *,
        owner: UUID | None = OWNER_ID,
        exists: bool = True,
        bindings: list[ChannelBinding] | None = None,
        active_external: ChannelBinding | None = None,
    ) -> None:
        self.owner = owner
        self.exists = exists
        self.rows = {row.id: row for row in bindings or []}
        self.active_external = active_external
        self.calls: list[dict[str, Any]] = []
        self._next_id = max(self.rows, default=0) + 1

    async def agent_owner(self, agent_id: UUID):
        self.calls.append({"agent_owner": agent_id})
        return self.owner

    async def agent_exists(self, agent_id: UUID):
        self.calls.append({"agent_exists": agent_id})
        return self.exists

    async def list_bindings(self, **kwargs):
        self.calls.append({"list_bindings": kwargs})
        return list(self.rows.values())

    async def list_identities(self, **kwargs):
        # S4：owner 端 GET 附带「我的身份状态」；S3 用例的假仓储没有身份行，回空。
        self.calls.append({"list_identities": kwargs})
        return []

    async def enabled_external_binding(self, **kwargs):
        self.calls.append({"enabled_external_binding": kwargs})
        return self.active_external

    async def deactivate_outbound(self, **kwargs):
        self.calls.append({"deactivate_outbound": kwargs})
        return 1

    async def create_binding(self, **kwargs):
        self.calls.append({"create_binding": kwargs})
        row = _binding(
            row_id=self._next_id,
            agent_id=UUID(kwargs["target_id"]),
            channel=kwargs["channel"],
            external_type=kwargs["external_type"],
            external_id=kwargs["external_id"],
            enabled=kwargs["enabled"],
            reply_mode=kwargs["reply_mode"],
            direction=kwargs["direction"],
            external_name=kwargs["external_name"],
        )
        self.rows[row.id] = row
        self._next_id += 1
        return row

    async def binding(self, binding_id: int):
        self.calls.append({"binding": binding_id})
        return self.rows.get(binding_id)

    async def update_binding(self, binding_id: int, **kwargs):
        self.calls.append({"update_binding": {"binding_id": binding_id, **kwargs}})
        row = self.rows.get(binding_id)
        if row is None:
            return None
        updated = _binding(
            row_id=row.id,
            agent_id=UUID(row.target_id),
            channel=row.channel,
            external_type=row.external_type,
            external_id=row.external_id,
            enabled=kwargs["enabled"],
            reply_mode=kwargs["reply_mode"],
            direction=row.direction,
            external_name=kwargs["external_name"],
        )
        self.rows[binding_id] = updated
        return updated


def _patch_repo(monkeypatch: pytest.MonkeyPatch, repo: FakeRepo) -> None:
    monkeypatch.setattr(
        channel_bindings, "SqlChannelRepository", lambda session: repo
    )


def _patch_resolve(monkeypatch: pytest.MonkeyPatch, *, configured=True) -> None:
    async def fake_resolve(session, provider, *, config=None):
        return _resolved(provider, configured=configured)

    monkeypatch.setattr(channel_bindings, "resolve", fake_resolve)


# ---------------- 用例层：写前校验 ----------------


async def test_create_rejects_unconfigured_provider_with_409(monkeypatch):
    repo = FakeRepo()
    _patch_repo(monkeypatch, repo)
    _patch_resolve(monkeypatch, configured=False)

    with pytest.raises(ChannelProviderUnconfigured) as excinfo:
        await channel_bindings.CreateBinding(object()).execute(
            AGENT_ID,
            provider="wecom",
            target_type="user",
            target_id="zhangsan",
        )

    assert excinfo.value.http_status == 409
    assert excinfo.value.code == "channel.provider_unconfigured"
    assert not any("create_binding" in call for call in repo.calls)


async def test_create_rejects_bad_reply_mode(monkeypatch):
    repo = FakeRepo()
    _patch_repo(monkeypatch, repo)
    _patch_resolve(monkeypatch)

    with pytest.raises(InvalidArgument) as excinfo:
        await channel_bindings.CreateBinding(object()).execute(
            AGENT_ID,
            provider="feishu",
            target_type="user",
            target_id="ou_123",
            reply_mode="loud",
        )

    assert excinfo.value.code == "channel.unknown_reply_mode"


async def test_create_rejects_unknown_target_type(monkeypatch):
    repo = FakeRepo()
    _patch_repo(monkeypatch, repo)
    _patch_resolve(monkeypatch)

    with pytest.raises(InvalidArgument) as excinfo:
        await channel_bindings.CreateBinding(object()).execute(
            AGENT_ID,
            provider="feishu",
            target_type="channel",
            target_id="ou_123",
        )

    assert excinfo.value.code == "channel.unknown_target_type"


async def test_create_rejects_blank_target_id(monkeypatch):
    repo = FakeRepo()
    _patch_repo(monkeypatch, repo)
    _patch_resolve(monkeypatch)

    with pytest.raises(InvalidArgument) as excinfo:
        await channel_bindings.CreateBinding(object()).execute(
            AGENT_ID,
            provider="feishu",
            target_type="user",
            target_id="   ",
        )

    assert excinfo.value.code == "channel.external_id_empty"


async def test_create_unknown_provider_is_422(monkeypatch):
    repo = FakeRepo()
    _patch_repo(monkeypatch, repo)

    with pytest.raises(InvalidArgument) as excinfo:
        await channel_bindings.CreateBinding(object()).execute(
            AGENT_ID,
            provider="slack",
            target_type="user",
            target_id="U123",
        )

    assert excinfo.value.code == "channel.unknown_provider"


async def test_create_missing_agent_is_404(monkeypatch):
    repo = FakeRepo(owner=None, exists=False)
    _patch_repo(monkeypatch, repo)
    _patch_resolve(monkeypatch)

    with pytest.raises(NotFound):
        await channel_bindings.CreateBinding(object()).execute(
            AGENT_ID, provider="feishu", target_type="user", target_id="ou_123"
        )


# ---------------- 用例层：创建语义 ----------------


async def test_create_group_maps_to_chat_and_sleeps_old_outbound(monkeypatch):
    repo = FakeRepo()
    _patch_repo(monkeypatch, repo)
    _patch_resolve(monkeypatch)

    binding, deactivated = await channel_bindings.CreateBinding(object()).execute(
        AGENT_ID,
        provider="feishu",
        target_type="group",
        target_id="oc_1234567890abcdef",
        reply_mode="mention_only",
        external_name="  研发群  ",
        actor_id=ADMIN_ID,
        actor="admin:operator",
    )

    assert binding.external_type == "chat"
    assert binding.direction == "both"
    assert binding.reply_mode == "mention_only"
    assert binding.external_name == "研发群"
    assert binding.target_id == str(AGENT_ID)
    assert deactivated == 1

    create_call = next(c for c in repo.calls if "create_binding" in c)["create_binding"]
    assert create_call["external_id"] == "oc_1234567890abcdef"
    assert create_call["external_type"] == "chat"
    assert create_call["owner_user_id"] == OWNER_ID
    assert create_call["created_by"] == "admin:operator"
    deactivate_call = next(
        c for c in repo.calls if "deactivate_outbound" in c
    )["deactivate_outbound"]
    assert deactivate_call == {"target_kind": "agent", "target_id": str(AGENT_ID)}


async def test_wecom_group_binding_is_outbound_only(monkeypatch):
    repo = FakeRepo()
    _patch_repo(monkeypatch, repo)
    _patch_resolve(monkeypatch)

    binding, _ = await channel_bindings.CreateBinding(object()).execute(
        AGENT_ID,
        provider="wecom",
        target_type="group",
        target_id="oc_wecom_group",
    )

    # 企微自建应用不覆盖群入站
    assert binding.direction == "outbound"


async def test_platform_agent_binding_falls_back_to_actor(monkeypatch):
    repo = FakeRepo(owner=None, exists=True)
    _patch_repo(monkeypatch, repo)
    _patch_resolve(monkeypatch)

    await channel_bindings.CreateBinding(object()).execute(
        AGENT_ID,
        provider="feishu",
        target_type="user",
        target_id="ou_123",
        actor_id=ADMIN_ID,
    )

    create_call = next(c for c in repo.calls if "create_binding" in c)["create_binding"]
    assert create_call["owner_user_id"] == UUID(ADMIN_ID)


async def test_create_conflicts_when_external_session_already_bound(monkeypatch):
    repo = FakeRepo(active_external=_binding(row_id=7, agent_id=OTHER_AGENT))
    _patch_repo(monkeypatch, repo)
    _patch_resolve(monkeypatch)

    with pytest.raises(ChannelBindingConflict) as excinfo:
        await channel_bindings.CreateBinding(object()).execute(
            AGENT_ID, provider="feishu", target_type="user", target_id="ou_1234567890abcdef"
        )

    assert excinfo.value.detail["existing_binding_id"] == 7
    assert not any("create_binding" in call for call in repo.calls)
    assert not any("deactivate_outbound" in call for call in repo.calls)


async def test_create_disabled_binding_skips_mutual_exclusion(monkeypatch):
    repo = FakeRepo()
    _patch_repo(monkeypatch, repo)
    _patch_resolve(monkeypatch)

    binding, deactivated = await channel_bindings.CreateBinding(object()).execute(
        AGENT_ID,
        provider="feishu",
        target_type="user",
        target_id="ou_123",
        enabled=False,
    )

    assert binding.enabled is False
    assert deactivated == 0
    assert not any("deactivate_outbound" in call for call in repo.calls)


# ---------------- 用例层：更新 / 解绑 ----------------


async def test_update_enabling_sleeps_other_outbound(monkeypatch):
    repo = FakeRepo(bindings=[_binding(row_id=1, enabled=False)])
    _patch_repo(monkeypatch, repo)
    _patch_resolve(monkeypatch)

    binding, deactivated = await channel_bindings.UpdateBinding(object()).execute(
        AGENT_ID, 1, enabled=True
    )

    assert binding.enabled is True
    assert deactivated == 1
    deactivate_call = next(
        c for c in repo.calls if "deactivate_outbound" in c
    )["deactivate_outbound"]
    assert deactivate_call["exclude_id"] == 1


async def test_update_enable_conflict_is_409(monkeypatch):
    repo = FakeRepo(bindings=[_binding(row_id=1, enabled=False)])
    repo.active_external = _binding(row_id=2, agent_id=OTHER_AGENT)
    _patch_repo(monkeypatch, repo)
    _patch_resolve(monkeypatch)

    with pytest.raises(ChannelBindingConflict) as excinfo:
        await channel_bindings.UpdateBinding(object()).execute(AGENT_ID, 1, enabled=True)

    assert excinfo.value.detail["existing_binding_id"] == 2


async def test_update_foreign_binding_is_404(monkeypatch):
    repo = FakeRepo(bindings=[_binding(row_id=1, agent_id=OTHER_AGENT)])
    _patch_repo(monkeypatch, repo)

    with pytest.raises(NotFound):
        await channel_bindings.UpdateBinding(object()).execute(
            AGENT_ID, 1, reply_mode="off"
        )


async def test_disable_is_soft_and_idempotent(monkeypatch):
    repo = FakeRepo(bindings=[_binding(row_id=1)])
    _patch_repo(monkeypatch, repo)

    binding = await channel_bindings.DisableBinding(object()).execute(AGENT_ID, 1)
    assert binding.enabled is False
    updates = [c for c in repo.calls if "update_binding" in c]
    assert len(updates) == 1
    assert updates[0]["update_binding"]["enabled"] is False

    again = await channel_bindings.DisableBinding(object()).execute(AGENT_ID, 1)
    assert again.enabled is False
    assert len([c for c in repo.calls if "update_binding" in c]) == 1


# ---------------- 用例层：列表掩码 ----------------


async def test_list_masks_external_id_and_reports_provider_state(monkeypatch):
    repo = FakeRepo(bindings=[_binding(row_id=1)])
    _patch_repo(monkeypatch, repo)
    _patch_resolve(monkeypatch)

    data = await channel_bindings.ListAgentBindings(object()).execute(AGENT_ID)

    item = data["bindings"][0]
    assert item["external_id_masked"] == "ou_1…cdef"
    assert "external_id" not in item
    assert item["target_type"] == "user"
    assert item["provider"] == "feishu"
    assert data["reply_modes"] == ["mirror", "mention_only", "off"]
    assert data["target_types"] == ["user", "group"]
    assert {p["provider"] for p in data["providers"]} == {"feishu", "wecom"}
    assert data["as_of"]
    dumped = json.dumps(data, ensure_ascii=False, default=str)
    assert "ou_1234567890abcdef" not in dumped


# ---------------- 端点层：响应 / 审计 / 权限 ----------------


class _FakeAuth:
    def __init__(self, principal: AdminPrincipal | None) -> None:
        self.principal = principal

    def __call__(self, repo):
        return self

    async def execute(self, token, *, policy=None, slide=None):
        return self.principal


def _patch_auth(monkeypatch: pytest.MonkeyPatch, principal: AdminPrincipal | None) -> None:
    class FakeRepo:
        def __init__(self, session) -> None:
            self.session = session

    monkeypatch.setattr(admin_deps, "SqlAdminRepository", FakeRepo)
    monkeypatch.setattr(admin_deps, "AuthenticateAdminSession", _FakeAuth(principal))


def _client(monkeypatch: pytest.MonkeyPatch, principal: AdminPrincipal | None) -> TestClient:
    _patch_auth(monkeypatch, principal)
    app = FastAPI()
    app.include_router(channel_agent_routes.router)

    @app.exception_handler(DomainError)
    async def _domain_error(request, exc: DomainError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content=api_error(exc))

    return TestClient(app)


HEADERS = {
    "cookie": f"{settings.admin_cookie_name}=tok",
    "x-admin-request": "1",
}


def test_viewer_cannot_read_or_write(monkeypatch):
    client = _client(monkeypatch, _principal("viewer", ()))
    base = f"/api/v1/admin/agents/{AGENT_ID}/channels"

    assert client.get(base, headers=HEADERS).status_code == 403
    response = client.post(
        f"{base}/bindings",
        headers=HEADERS,
        json={"provider": "feishu", "target_type": "user", "target_id": "ou_1"},
    )
    assert response.status_code == 403


def test_create_endpoint_masks_and_audits(monkeypatch):
    principal = _principal(
        "operator", ("notification:notification:read", "notification:notification:write")
    )
    client = _client(monkeypatch, principal)
    monkeypatch.setattr(channel_agent_routes, "session_scope", _fake_scope)
    audits: list[Any] = []

    class FakeCreate:
        def __init__(self, session) -> None:
            pass

        async def execute(self, agent_id, **kwargs):
            return (_binding(row_id=9, external_id="ou_1234567890abcdef"), 1)

    async def fake_audit(session, entry):
        audits.append(entry)

    monkeypatch.setattr(channel_agent_routes, "CreateBinding", FakeCreate)
    monkeypatch.setattr(channel_agent_routes, "audit_record", fake_audit)

    response = client.post(
        f"/api/v1/admin/agents/{AGENT_ID}/channels/bindings",
        headers=HEADERS,
        json={"provider": "feishu", "target_type": "user", "target_id": "ou_1234567890abcdef"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["data"]["binding"]["external_id_masked"] == "ou_1…cdef"
    assert body["data"]["deactivated_bindings"] == 1
    assert "ou_1234567890abcdef" not in json.dumps(body, ensure_ascii=False)
    assert response.headers["cache-control"] == "no-store"

    assert audits[0].action == "channel.bind"
    assert audits[0].subject_type == "channel_binding"
    assert audits[0].subject_id == "9"
    assert "external_id" not in audits[0].detail
    assert audits[0].detail["deactivated_bindings"] == 1


def test_update_endpoint_forwards_only_sent_fields(monkeypatch):
    principal = _principal(
        "operator", ("notification:notification:read", "notification:notification:write")
    )
    client = _client(monkeypatch, principal)
    monkeypatch.setattr(channel_agent_routes, "session_scope", _fake_scope)
    captured: dict[str, Any] = {}

    class FakeUpdate:
        def __init__(self, session) -> None:
            pass

        async def execute(self, agent_id, binding_id, **kwargs):
            captured.update(kwargs)
            return (_binding(row_id=binding_id, reply_mode="off"), 0)

    async def fake_audit(session, entry):
        return None

    monkeypatch.setattr(channel_agent_routes, "UpdateBinding", FakeUpdate)
    monkeypatch.setattr(channel_agent_routes, "audit_record", fake_audit)

    response = client.patch(
        f"/api/v1/admin/agents/{AGENT_ID}/channels/bindings/3",
        headers=HEADERS,
        json={"reply_mode": "off"},
    )

    assert response.status_code == 200
    assert captured["reply_mode"] == "off"
    assert captured["enabled"] is None
    assert captured["update_name"] is False


def test_delete_endpoint_soft_disables(monkeypatch):
    principal = _principal(
        "operator", ("notification:notification:read", "notification:notification:write")
    )
    client = _client(monkeypatch, principal)
    monkeypatch.setattr(channel_agent_routes, "session_scope", _fake_scope)
    audits: list[Any] = []

    class FakeDisable:
        def __init__(self, session) -> None:
            pass

        async def execute(self, agent_id, binding_id):
            return _binding(row_id=binding_id, enabled=False)

    async def fake_audit(session, entry):
        audits.append(entry)

    monkeypatch.setattr(channel_agent_routes, "DisableBinding", FakeDisable)
    monkeypatch.setattr(channel_agent_routes, "audit_record", fake_audit)

    response = client.delete(
        f"/api/v1/admin/agents/{AGENT_ID}/channels/bindings/5", headers=HEADERS
    )

    assert response.status_code == 200
    assert response.json()["data"]["binding"]["enabled"] is False
    assert audits[0].action == "channel.unbind"
    assert audits[0].detail["binding_id"] == 5
